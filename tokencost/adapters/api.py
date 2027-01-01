"""API 回應紀錄：代理工具、閘道（LiteLLM 之類）或自己的程式記下來的 API 回應，JSONL 或 JSON。

每一行（或 JSON 陣列的每個元素）是一次請求，含模型名稱與用量。認得這幾種用量格式：

=====================  ==============================================================
供應商                 用量欄位
=====================  ==============================================================
Anthropic Messages     ``usage.input_tokens``、``cache_read_input_tokens``、``cache_creation_input_tokens``
OpenAI Chat            ``usage.prompt_tokens``（含快取）、``prompt_tokens_details.cached_tokens``、
                       ``completion_tokens_details.reasoning_tokens``
OpenAI Responses       ``usage.input_tokens``（含快取讀寫）、``input_tokens_details.cached_tokens``、
                       ``cache_write_tokens``、``output_tokens_details.reasoning_tokens``
DeepSeek               ``usage.prompt_cache_hit_tokens``、``prompt_cache_miss_tokens``、``completion_tokens``
Gemini                 ``usageMetadata.promptTokenCount``（含快取）、``cachedContentTokenCount``、
                       ``candidatesTokenCount``、``thoughtsTokenCount``、``toolUsePromptTokenCount``
=====================  ==============================================================

回應可以直接是那一行，也可以包在 ``response``／``data``／``body``／``result``／``message`` 欄位裡（最多三層，
外層放時間、專案等資訊）。批次 API 下載的結果檔可以直接讀：

- OpenAI ``{"custom_id", "response": {"status_code", "body": {…}}}``
- Anthropic ``{"custom_id", "result": {"type": "succeeded", "message": {…}}}``
- Gemini ``{"key", "response": {…}}``

Anthropic 與 Gemini 的批次結果沒有時間，改用檔案的修改時間，並在提醒中說明筆數。

- 計價方案：``service_tier``（回應或用量區塊），Anthropic 另看 ``speed`` 與 ``inference_geo``；批次結果一律是 batch
- 時間：``timestamp``、``created_at``、``time``、``date``（ISO 8601）或 ``created``（epoch 秒），外層優先
- 專案：外層或回應的 ``project``，沒有時用紀錄檔所在的資料夾名稱
- session：``session_id``、``sessionId``、``conversation_id``，沒有時用檔名
- 去重：回應的 ``id``（同一個回應被記了兩次只算一次）
"""

from __future__ import annotations

import os
from typing import Any, NamedTuple

from ..usage import (
    PARSE_ERRORS,
    STANDARD,
    UNKNOWN_MODEL,
    FileResult,
    Usage,
    clamp_reasoning,
    loads_line,
    parse_timestamp,
    text,
    tier_name,
    token_count,
)
from ..zstd import OVERSIZED, open_lines
from .anthropic_usage import anthropic_parts, anthropic_tokens
from .base import Adapter, Sample, file_mtime, guard, load_whole_json, stem

WRAPPER_KEYS = ("response", "data", "body", "result", "message")
LIST_KEYS = ("data", "items", "records", "responses")
MAX_WRAPPER_DEPTH = 3
TIME_KEYS = ("timestamp", "created_at", "time", "date", "created")
SESSION_KEYS = ("session_id", "sessionId", "conversation_id", "conversationId")
TokenTuple = tuple[int, int, int, int, int, int]  # 輸入、輸出、推理、寫 5m、寫 1h、讀


def _usage_block(obj: dict[str, Any]) -> dict[str, Any] | None:
    for key in ("usage", "usageMetadata", "usage_metadata"):
        block = obj.get(key)
        if isinstance(block, dict):
            return block
    return None


class Found(NamedTuple):
    scopes: tuple[dict[str, Any], ...]  # 由外到內的每一層；最後一層是含用量的回應
    batch: bool  # 批次 API 的結果

    @property
    def response(self) -> dict[str, Any]:
        return self.scopes[-1]


def find_response(obj: object) -> Found | None:
    """找出含用量的回應物件。找不到回傳 None。"""
    if not isinstance(obj, dict):
        return None
    scopes = _search(obj, 0)
    if scopes is None:
        return None
    return Found(scopes, _is_batch_result(scopes))


def _search(obj: dict[str, Any], depth: int) -> tuple[dict[str, Any], ...] | None:
    if _usage_block(obj) is not None:
        return (obj,)
    if depth >= MAX_WRAPPER_DEPTH:
        return None
    for key in WRAPPER_KEYS:
        inner = obj.get(key)
        if isinstance(inner, dict):
            rest = _search(inner, depth + 1)
            if rest is not None:
                return (obj, *rest)
    return None


def _is_batch_result(scopes: tuple[dict[str, Any], ...]) -> bool:
    outer = scopes[0]
    if len(scopes) < 2:
        return False
    if "custom_id" in outer:  # OpenAI 與 Anthropic
        return True
    return "key" in outer and outer.keys() <= {"key", "response", "status"}  # Gemini


def _detail(block: dict[str, Any], key: str, field: str) -> int:
    details = block.get(key)
    return token_count(details.get(field)) if isinstance(details, dict) else 0


def _cache_writes(block: dict[str, Any], key: str) -> tuple[int, int]:
    """OpenAI 的快取寫入：（30 分鐘, 12 小時）。沒有分開記時全部算 30 分鐘。"""
    details = block.get(key)
    if not isinstance(details, dict):
        return 0, 0
    total = token_count(details.get("cache_write_tokens"))
    split = details.get("cache_write_tokens_details")
    long = min(token_count(split.get("ttl_12h_tokens")), total) if isinstance(split, dict) else 0
    return total - long, long


def is_anthropic(block: dict[str, Any]) -> bool:
    return "cache_read_input_tokens" in block or "cache_creation_input_tokens" in block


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
        cw5, cw1h = _cache_writes(block, "prompt_tokens_details")
        out = token_count(block.get("completion_tokens"))
        reasoning = clamp_reasoning(_detail(block, "completion_tokens_details", "reasoning_tokens"), out)
        inp = max(token_count(block.get("prompt_tokens")) - cached - cw5 - cw1h, 0)
        return inp, out, reasoning, cw5, cw1h, cached
    if "input_tokens" in block or "output_tokens" in block:
        if is_anthropic(block):
            return anthropic_tokens(block)
        # OpenAI Responses：input_tokens 已包含快取讀取與快取寫入
        out = token_count(block.get("output_tokens"))
        cached = _detail(block, "input_tokens_details", "cached_tokens")
        cw5, cw1h = _cache_writes(block, "input_tokens_details")
        reasoning = clamp_reasoning(_detail(block, "output_tokens_details", "reasoning_tokens"), out)
        inp = max(token_count(block.get("input_tokens")) - cached - cw5 - cw1h, 0)
        return inp, out, reasoning, cw5, cw1h, cached
    raise ValueError("認不得的用量格式")


def _first(scopes: tuple[dict[str, Any], ...], keys: tuple[str, ...]) -> object:
    for obj in scopes:
        for key in keys:
            value = obj.get(key)
            if value is not None and value != "":
                return value
    return None


def _tier(found: Found, block: dict[str, Any]) -> str:
    """OpenAI 與 Gemini 的計價方案：回應寫的 service_tier 是實際採用的方案。"""
    reported = _first((block, *reversed(found.scopes)), ("service_tier", "serviceTier"))
    tier = tier_name(reported)
    return "batch" if found.batch and tier == STANDARD else tier


def api_usage(obj: object, project_fallback: str, session_fallback: str, undated_ts: float | None) -> list[Usage]:
    """一筆 API 回應紀錄 → 用量（通常一筆）。不含用量的紀錄回傳空清單；格式錯誤丟出例外。

    undated_ts：批次結果沒有時間時改用的時間；None 表示不替代。
    """
    found = find_response(obj)
    if found is None:
        return []
    scopes, response = found.scopes, found.response
    block = _usage_block(response)
    assert block is not None
    parts: list[tuple[str, str | None, TokenTuple, str]]
    if is_anthropic(block):
        parts = [
            (p.suffix, p.model, p.tokens, tier_name(p.tier, "batch") if found.batch else p.tier)
            for p in anthropic_parts(response, block)
        ]
    else:
        parts = [("", None, normalize_usage(block), _tier(found, block))]
    parts = [p for p in parts if any(p[2])]
    if not parts:
        return []
    model = _first(scopes, ("model", "modelVersion", "model_version")) or UNKNOWN_MODEL
    if not isinstance(model, str):
        raise TypeError("model 不是字串")
    when = _first(scopes, TIME_KEYS)
    if when is None and found.batch:
        when = undated_ts
    if when is None:
        raise KeyError("沒有時間欄位")
    ts = parse_timestamp(when)
    project = _first(scopes, ("project", "workspace", "cwd"))
    session = _first(scopes, SESSION_KEYS)
    rid = response.get("id") or response.get("responseId") or scopes[0].get("id")
    key = f"api|{rid}" if isinstance(rid, str) and rid else None
    return [
        Usage(
            key + suffix if key else None,
            "api",
            ts,
            text(project if isinstance(project, str) else project_fallback),
            text(part_model or model),
            text(session if isinstance(session, str) else session_fallback),
            *tokens,
            tier,
        )
        for suffix, part_model, tokens, tier in parts
    ]


def _has_time(obj: object) -> bool:
    found = find_response(obj)
    return found is None or _first(found.scopes, TIME_KEYS) is not None


def json_items(doc: object) -> list[object]:
    """整份 JSON → 一筆筆回應：陣列、單一回應，或放在 data／items／records／responses 陣列裡。"""
    if isinstance(doc, list):
        return doc
    if not isinstance(doc, dict):
        return []
    if find_response(doc) is not None:
        return [doc]
    for key in LIST_KEYS:
        value = doc.get(key)
        if isinstance(value, list):
            return value
    return []


def _unknown_shape(doc: object) -> bool:
    """有內容、但不是看得懂的結構。空的清單（例如 ``{"object": "list", "data": []}``）是真的沒有紀錄，不算。"""
    return bool(doc) and not (isinstance(doc, dict) and any(doc.get(key) == [] for key in LIST_KEYS))


def _failed(obj: object, depth: int = 0) -> bool:
    """失敗、取消或過期的請求：本來就沒有用量。"""
    if not isinstance(obj, dict):
        return False
    if obj.get("error") or obj.get("type") in ("errored", "canceled", "expired"):
        return True
    return depth < MAX_WRAPPER_DEPTH and any(_failed(obj.get(key), depth + 1) for key in WRAPPER_KEYS)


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

    def lacks_usage(self, sample: Sample) -> bool:
        if sample.kind != "json":
            if not sample.records:
                return bool(sample.head.strip())  # 有內容，卻沒有一行是 JSON 物件
            items: list[Any] = list(sample.records)
        elif not sample.complete:
            return True  # 檔案不小，卻一筆都讀不到
        else:
            doc = sample.document()
            items = json_items(doc) or ([doc] if _unknown_shape(doc) else [])
        return any(find_response(r) is None and not _failed(r) for r in items)

    def parse(self, path: str) -> FileResult:
        res = FileResult(path, self.name)
        project = os.path.basename(os.path.dirname(os.path.abspath(path))) or stem(path)
        session = stem(path)
        seen: set[str] = set()
        modified = file_mtime(path)

        def add(obj: object) -> None:
            try:
                found = api_usage(obj, project, session, modified)
            except PARSE_ERRORS:
                res.bad_lines += 1
                return
            for rec in found:
                if rec.key is not None:
                    if rec.key in seen:
                        res.duplicates += 1
                        continue
                    seen.add(rec.key)
                res.records.append(rec)
                if rec.ts == modified and not _has_time(obj):
                    res.undated += 1

        try:
            if path.lower().removesuffix(".zst").endswith(".json"):
                for item in json_items(load_whole_json(path)):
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
                        except PARSE_ERRORS:
                            res.bad_lines += 1
                            continue
                        add(obj)
        except ValueError as e:  # 整個 .json 壞掉
            res.error = f"無法解析的 JSON：{e}"
        except Exception as e:  # 讀到一半失敗：已讀到的部分照算
            guard(res, e)
        return res
