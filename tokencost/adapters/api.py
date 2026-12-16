"""API 回應紀錄：代理工具、閘道（LiteLLM 之類）或自己的程式記下來的 API 回應，JSONL 或 JSON。

每一行（或 JSON 陣列的每個元素）是一次請求，含模型名稱與用量。認得這幾種用量格式：

=====================  ==============================================================
供應商                 用量欄位
=====================  ==============================================================
Anthropic Messages     ``usage.input_tokens``、``cache_read_input_tokens``、``cache_creation_input_tokens``
OpenAI Chat            ``usage.prompt_tokens``（含快取）、``prompt_tokens_details.cached_tokens``、
                       ``completion_tokens_details.reasoning_tokens``
OpenAI Responses       ``usage.input_tokens``（含快取）、``input_tokens_details.cached_tokens``、
                       ``output_tokens_details.reasoning_tokens``
DeepSeek               ``usage.prompt_cache_hit_tokens``、``prompt_cache_miss_tokens``、``completion_tokens``
Gemini                 ``usageMetadata.promptTokenCount``（含快取）、``cachedContentTokenCount``、
                       ``candidatesTokenCount``、``thoughtsTokenCount``、``toolUsePromptTokenCount``
=====================  ==============================================================

回應可以直接是那一行，也可以包在 ``response``／``data``／``body``／``result`` 欄位裡（外層放時間、專案等資訊）。

- 時間：``timestamp``、``created_at``、``time``、``date``（ISO 8601）或 ``created``（epoch 秒），外層優先
- 專案：外層或回應的 ``project``，沒有時用紀錄檔所在的資料夾名稱
- session：``session_id``、``sessionId``、``conversation_id``，沒有時用檔名
- 去重：回應的 ``id``（同一個回應被記了兩次只算一次）
"""

from __future__ import annotations

import json
import os
from typing import Any

from ..usage import (
    PARSE_ERRORS,
    UNKNOWN_MODEL,
    FileResult,
    Usage,
    clamp_reasoning,
    loads_line,
    parse_timestamp,
    text,
    token_count,
)
from ..zstd import OVERSIZED, open_lines
from .base import Adapter, Sample, check_whole_file_size, guard, stem

WRAPPER_KEYS = ("response", "data", "body", "result")
TIME_KEYS = ("timestamp", "created_at", "time", "date", "created")
SESSION_KEYS = ("session_id", "sessionId", "conversation_id", "conversationId")
TokenTuple = tuple[int, int, int, int, int, int]  # 輸入、輸出、推理、寫 5m、寫 1h、讀


def _usage_block(obj: dict[str, Any]) -> dict[str, Any] | None:
    for key in ("usage", "usageMetadata", "usage_metadata"):
        block = obj.get(key)
        if isinstance(block, dict):
            return block
    return None


def find_response(obj: object) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """找出含用量的回應物件：(外層, 回應)。找不到回傳 None。"""
    if not isinstance(obj, dict):
        return None
    if _usage_block(obj) is not None:
        return obj, obj
    for key in WRAPPER_KEYS:
        inner = obj.get(key)
        if isinstance(inner, dict) and _usage_block(inner) is not None:
            return obj, inner
    return None


def _detail(block: dict[str, Any], key: str, field: str) -> int:
    details = block.get(key)
    return token_count(details.get(field)) if isinstance(details, dict) else 0


def normalize_usage(block: dict[str, Any]) -> TokenTuple:
    """各家的用量欄位 → (輸入, 輸出, 推理, 快取寫入 5m, 快取寫入 1h, 快取讀取)。"""
    if "promptTokenCount" in block or "candidatesTokenCount" in block:  # Gemini
        cached = token_count(block.get("cachedContentTokenCount"))
        prompt = token_count(block.get("promptTokenCount")) + token_count(block.get("toolUsePromptTokenCount"))
        thoughts = token_count(block.get("thoughtsTokenCount"))
        out = token_count(block.get("candidatesTokenCount")) + thoughts
        return max(prompt - cached, 0), out, thoughts, 0, 0, cached
    if "prompt_cache_hit_tokens" in block or "prompt_cache_miss_tokens" in block:  # DeepSeek
        hit = token_count(block.get("prompt_cache_hit_tokens"))
        if "prompt_cache_miss_tokens" in block:
            miss = token_count(block.get("prompt_cache_miss_tokens"))
        else:
            miss = max(token_count(block.get("prompt_tokens")) - hit, 0)
        out = token_count(block.get("completion_tokens"))
        reasoning = clamp_reasoning(_detail(block, "completion_tokens_details", "reasoning_tokens"), out)
        return miss, out, reasoning, 0, 0, hit
    if "prompt_tokens" in block or "completion_tokens" in block:  # OpenAI Chat Completions
        cached = _detail(block, "prompt_tokens_details", "cached_tokens")
        out = token_count(block.get("completion_tokens"))
        reasoning = clamp_reasoning(_detail(block, "completion_tokens_details", "reasoning_tokens"), out)
        return max(token_count(block.get("prompt_tokens")) - cached, 0), out, reasoning, 0, 0, cached
    if "input_tokens" in block or "output_tokens" in block:
        out = token_count(block.get("output_tokens"))
        if "cache_read_input_tokens" in block or "cache_creation_input_tokens" in block:  # Anthropic
            cc = block.get("cache_creation")
            if isinstance(cc, dict) and ("ephemeral_5m_input_tokens" in cc or "ephemeral_1h_input_tokens" in cc):
                cw5 = token_count(cc.get("ephemeral_5m_input_tokens"))
                cw1h = token_count(cc.get("ephemeral_1h_input_tokens"))
            else:
                cw5, cw1h = token_count(block.get("cache_creation_input_tokens")), 0
            cr = token_count(block.get("cache_read_input_tokens"))
            return token_count(block.get("input_tokens")), out, 0, cw5, cw1h, cr
        # OpenAI Responses：input_tokens 已包含快取
        cached = _detail(block, "input_tokens_details", "cached_tokens")
        reasoning = clamp_reasoning(_detail(block, "output_tokens_details", "reasoning_tokens"), out)
        return max(token_count(block.get("input_tokens")) - cached, 0), out, reasoning, 0, 0, cached
    raise ValueError("認不得的用量格式")


def _first(objs: tuple[dict[str, Any], ...], keys: tuple[str, ...]) -> object:
    for obj in objs:
        for key in keys:
            value = obj.get(key)
            if value is not None and value != "":
                return value
    return None


def api_usage(obj: object, path: str, project_fallback: str, session_fallback: str) -> Usage | None:
    """一筆 API 回應紀錄 → 用量。不含用量的紀錄回傳 None；格式錯誤丟出例外。"""
    found = find_response(obj)
    if found is None:
        return None
    outer, response = found
    block = _usage_block(response)
    assert block is not None
    inp, out, reasoning, cw5, cw1h, cr = normalize_usage(block)
    if not (inp or out or cw5 or cw1h or cr):
        return None
    scopes = (outer, response)
    model = _first(scopes, ("model", "modelVersion", "model_version")) or UNKNOWN_MODEL
    if not isinstance(model, str):
        raise TypeError("model 不是字串")
    when = _first(scopes, TIME_KEYS)
    if when is None:
        raise KeyError("沒有時間欄位")
    ts = parse_timestamp(when)
    project = _first(scopes, ("project", "workspace", "cwd"))
    session = _first(scopes, SESSION_KEYS)
    rid = response.get("id") or response.get("responseId") or outer.get("id")
    return Usage(
        f"api|{rid}" if isinstance(rid, str) and rid else None,
        "api",
        ts,
        text(project if isinstance(project, str) else project_fallback),
        text(model),
        text(session if isinstance(session, str) else session_fallback),
        inp,
        out,
        reasoning,
        cw5,
        cw1h,
        cr,
    )


def json_items(doc: object) -> list[object]:
    """整份 JSON → 一筆筆回應：陣列、單一回應，或放在 data／items／records／responses 陣列裡。"""
    if isinstance(doc, list):
        return doc
    if not isinstance(doc, dict):
        return []
    if find_response(doc) is not None:
        return [doc]
    for key in ("data", "items", "records", "responses"):
        value = doc.get(key)
        if isinstance(value, list):
            return value
    return []


class ApiLogAdapter(Adapter):
    name = "api"
    label = "API 回應紀錄"
    formats = "JSONL、JSON（Anthropic／OpenAI／DeepSeek／Gemini 回應）"

    def sniff(self, sample: Sample) -> int:
        if sample.kind == "jsonl":
            return sum(1 for r in sample.records if find_response(r) is not None)
        if sample.kind == "json":
            head = sample.head
            if any(k in head for k in ('"usage"', '"usageMetadata"', '"usage_metadata"')) and ('"model' in head):
                return 2
        return 0

    def parse(self, path: str) -> FileResult:
        res = FileResult(path, self.name)
        project = os.path.basename(os.path.dirname(os.path.abspath(path))) or stem(path)
        session = stem(path)
        seen: set[str] = set()

        def add(obj: object) -> None:
            try:
                rec = api_usage(obj, path, project, session)
            except PARSE_ERRORS:
                res.bad_lines += 1
                return
            if rec is None:
                return
            if rec.key is not None:
                if rec.key in seen:
                    res.duplicates += 1
                    return
                seen.add(rec.key)
            res.records.append(rec)

        try:
            if path.lower().removesuffix(".zst").endswith(".json"):
                check_whole_file_size(path)
                with open_lines(path) as lines:
                    doc = json.loads(b"".join(lines).decode("utf-8-sig"))
                for item in json_items(doc):
                    add(item)
            else:
                with open_lines(path) as lines:
                    for line in lines:
                        if line is OVERSIZED:
                            res.bad_lines += 1  # 單行太長，略過
                            continue
                        if not line.strip():
                            continue
                        try:
                            obj = loads_line(line)
                        except ValueError:
                            res.bad_lines += 1
                            continue
                        add(obj)
        except ValueError as e:  # 整個 .json 壞掉
            res.error = f"無法解析的 JSON：{e}"
        except Exception as e:  # 讀到一半失敗：已讀到的部分照算
            guard(res, e)
        return res
