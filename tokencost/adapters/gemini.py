"""Gemini CLI：``~/.gemini/tmp/<專案>/chats/`` 底下的對話紀錄。

格式依 gemini-cli 原始碼（``packages/core/src/services/chatRecordingService.ts``）：

- 新版：``session-*.jsonl``，一行一筆紀錄，逐行追加：
  第一行是 metadata（``sessionId``、``projectHash``、``startTime``…），之後是訊息
  （``id``、``timestamp``、``type``、``model``、``tokens``），另有 ``{"$set": …}``、
  ``{"$patch": {"updates": …}}``、``{"$rewindTo": id}`` 這類修改紀錄
- 舊版：``session-*.json``，整個檔案是一個物件，訊息在 ``messages`` 陣列裡

``tokens`` 欄位來自 Gemini API 的 usageMetadata：
``input``（promptTokenCount，已包含快取）、``cached``（cachedContentTokenCount）、
``output``（candidatesTokenCount，不含推理）、``thoughts``（推理）、``tool``（toolUsePromptTokenCount）。
換算：輸入 = input + tool − cached；快取讀取 = cached；輸出 = output + thoughts；推理 = thoughts。

``$rewindTo`` 撤回的訊息當時已經呼叫過 API、已經計費，所以照樣計算。
"""

from __future__ import annotations

import os
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from ..usage import (
    PARSE_ERRORS,
    UNKNOWN_MODEL,
    UNKNOWN_PROJECT,
    FileResult,
    Usage,
    loads_line,
    parse_timestamp,
    text,
    token_count,
)
from ..zstd import OVERSIZED, open_lines
from .base import Adapter, FoundLogs, Sample, guard, load_whole_json, stem, walk

MODEL_TYPES = frozenset(("gemini", "model"))
EDIT_KEYS = ("$set", "$patch", "$rewindTo")


def gemini_project(path: str, meta: dict[str, Any]) -> str:
    """專案名稱：``tmp/<資料夾>/chats`` 的資料夾名稱；子代理有 directories 時用第一個資料夾。"""
    dirs = meta.get("directories")
    if isinstance(dirs, list) and dirs and isinstance(dirs[0], str) and dirs[0]:
        return dirs[0]
    parts = os.path.normpath(path).split(os.sep)
    if "chats" in parts:
        i = len(parts) - 1 - parts[::-1].index("chats")
        if i >= 1:
            return parts[i - 1]
    project_hash = meta.get("projectHash")
    if isinstance(project_hash, str) and project_hash:
        return project_hash[:12]
    return UNKNOWN_PROJECT


def gemini_usage(msg: dict[str, Any], project: str, session: str) -> Usage | None:
    """一筆 Gemini CLI 訊息 → 用量。不是模型回覆、或沒有 token 時回傳 None；格式錯誤丟出例外。"""
    if msg.get("type") not in MODEL_TYPES:
        return None
    tokens = msg.get("tokens")
    if not isinstance(tokens, dict):
        return None
    prompt = token_count(tokens.get("input"))
    cached = token_count(tokens.get("cached"))
    tool = token_count(tokens.get("tool"))
    thoughts = token_count(tokens.get("thoughts"))
    out = token_count(tokens.get("output")) + thoughts
    inp = max(prompt + tool - cached, 0)
    if not (inp or out or cached):
        return None
    model = msg.get("model") or UNKNOWN_MODEL
    if not isinstance(model, str):
        raise TypeError("model 不是字串")
    ts = parse_timestamp(msg["timestamp"])
    mid = msg.get("id")
    key = f"gemini|{session}|{mid}" if mid else None
    return Usage(key, "gemini", ts, text(project), text(model), text(session), inp, out, thoughts, 0, 0, cached)


def _has_counts(value: object) -> bool:
    return isinstance(value, dict) and bool(value.keys() & {"input", "output"})


def _misplaced_usage(msg: dict[str, Any]) -> bool:
    """有用量、但不在讀得到的地方：格式變了。

    還沒收到用量就先記下的工具呼叫本來就沒有 ``tokens`` 欄位，還沒跑完或被中斷的回覆是 null，都不算。
    """
    tokens = msg.get("tokens")
    if msg.get("type") not in MODEL_TYPES:
        return _has_counts(tokens)
    if isinstance(tokens, dict):
        return not _has_counts(tokens)
    return "tokens" not in msg and any(map(_has_counts, msg.values()))


def _as_list(value: object) -> list[Any]:
    return value if isinstance(value, list) else []


def _patched_messages(patch: object) -> Iterable[dict[str, Any]]:
    """``$patch.updates`` 可能是訊息陣列，或「訊息 id → 要更新的欄位」。"""
    if not isinstance(patch, dict):
        return []
    updates = patch.get("updates")
    if isinstance(updates, list):
        return [u for u in updates if isinstance(u, dict)]
    if isinstance(updates, dict):
        return [{"id": k, **v} for k, v in updates.items() if isinstance(v, dict)]
    return []


class GeminiCliAdapter(Adapter):
    name = "gemini"
    label = "Gemini CLI"
    formats = "JSONL、JSON（~/.gemini/tmp/*/chats）"
    home_name = ".gemini"

    def find_logs(self, home: Path, can_read_zst: bool) -> FoundLogs:
        found = FoundLogs()
        found.files = [
            p
            for p in walk(home / "tmp", (".jsonl", ".json"), found.unreadable)
            if f"{os.sep}chats{os.sep}" in p and ".unreadable-" not in os.path.basename(p)
        ]
        return found

    def sniff(self, sample: Sample) -> int:
        if sample.kind == "json":
            head = sample.head
            return 5 if '"projectHash"' in head and '"messages"' in head else 0
        if sample.kind != "jsonl":
            return 0
        score = 0
        for r in sample.records:
            if "projectHash" in r and "sessionId" in r:
                score += 5
            elif (r.get("type") in MODEL_TYPES and "tokens" in r) or any(k in r for k in EDIT_KEYS):
                score += 1
        return score

    def lacks_usage(self, sample: Sample) -> bool:
        doc = sample.document() if sample.kind == "json" else None
        messages = _as_list(doc.get("messages")) if isinstance(doc, dict) else sample.records
        return any(isinstance(msg, dict) and _misplaced_usage(msg) for msg in messages)

    def parse(self, path: str) -> FileResult:
        res = FileResult(path, self.name)
        meta: dict[str, Any] = {}
        messages: dict[str, dict[str, Any]] = {}
        anonymous: list[dict[str, Any]] = []

        def remember(msg: dict[str, Any]) -> None:
            mid = msg.get("id")
            if isinstance(mid, str) and mid:
                messages[mid] = {**messages.get(mid, {}), **msg}
            else:
                anonymous.append(msg)

        try:
            if path.lower().removesuffix(".zst").endswith(".json"):
                doc = load_whole_json(path)
                if doc is None:  # 空檔案：剛建立，還沒有內容
                    return res
                if not isinstance(doc, dict):
                    raise ValueError("Gemini CLI 的 .json 紀錄應該是一個物件")
                meta = doc
                for msg in _as_list(doc.get("messages")):
                    if isinstance(msg, dict):
                        remember(msg)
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
                            if not isinstance(obj, dict):
                                raise TypeError("不是 JSON 物件")
                        except PARSE_ERRORS:
                            res.bad_lines += 1
                            continue
                        if "sessionId" in obj and "projectHash" in obj:
                            meta.update(obj)
                        elif "$set" in obj:
                            changes = obj["$set"]
                            if isinstance(changes, dict):
                                meta.update({k: v for k, v in changes.items() if k != "messages"})
                                for msg in _as_list(changes.get("messages")):
                                    if isinstance(msg, dict):
                                        remember(msg)
                        elif "$patch" in obj:
                            for msg in _patched_messages(obj["$patch"]):
                                remember(msg)
                        elif "$rewindTo" in obj:
                            continue  # 撤回的訊息仍已計費，照算
                        elif "type" in obj:
                            remember(obj)
        except ValueError as e:  # 舊版 .json 整個壞掉
            res.error = f"無法解析的 JSON：{e}"
        except Exception as e:  # 讀到一半失敗：已讀到的部分照算
            guard(res, e)

        session = meta.get("sessionId")
        if not isinstance(session, str) or not session:
            session = stem(path)
        project = gemini_project(path, meta)
        for msg in [*messages.values(), *anonymous]:
            try:
                rec = gemini_usage(msg, project, session)
            except PARSE_ERRORS:
                res.bad_lines += 1
                continue
            if rec is not None:
                res.records.append(rec)
        return res
