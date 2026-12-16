"""Codex：``~/.codex/sessions/**`` 與 ``~/.codex/archived_sessions/**`` 的 ``.jsonl`` 與 ``.jsonl.zst``。

- ``event_msg`` / ``token_count`` 的 ``info.last_token_usage`` 是一次請求的用量
- ``total_token_usage`` 和上一筆相同表示同一次請求重複送出，略過
- ``input_tokens`` 已包含快取讀取與快取寫入，這裡扣掉；``output_tokens`` 已包含推理 token
- 模型與專案取最近一次 ``session_meta`` / ``turn_context``；session 取 ``session_meta.payload.id``
- 同一份 session 可能同時有多個副本（``.jsonl`` 與 ``.jsonl.zst``，或同時出現在兩個資料夾），以檔名判斷只算一份
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from ..usage import (
    PARSE_ERRORS,
    UNKNOWN_MODEL,
    UNKNOWN_PROJECT,
    FileResult,
    Usage,
    clamp_reasoning,
    loads_line,
    parse_timestamp,
    text,
    token_count,
)
from ..zstd import OVERSIZED, open_lines
from .base import Adapter, FoundLogs, Sample, file_size, guard, stem, walk

CODEX_SUBDIRS = ("sessions", "archived_sessions")
CODEX_TYPES = frozenset(("session_meta", "turn_context", "event_msg", "response_item", "compacted"))


class CodexAdapter(Adapter):
    name = "codex"
    label = "Codex"
    formats = "JSONL、JSONL.zst（~/.codex/sessions）"
    home_env = "CODEX_HOME"
    home_name = ".codex"

    def find_logs(self, home: Path, can_read_zst: bool) -> FoundLogs:
        groups: dict[str, list[str]] = {}
        for sub in CODEX_SUBDIRS:
            for path in walk(home / sub, (".jsonl", ".jsonl.zst")):
                name = os.path.basename(path)
                key = name[: -len(".zst")] if name.endswith(".zst") else name
                groups.setdefault(key, []).append(path)
        found = FoundLogs()
        for key in sorted(groups):
            candidates = groups[key]
            readable = [p for p in candidates if can_read_zst or not p.endswith(".zst")]
            if not readable:
                found.skipped_zst.extend(candidates)
                continue
            # 未壓縮優先，其次檔案大（較完整）的優先；同分時取路徑排序較前者，讓結果穩定
            best = min(readable, key=lambda p: (p.endswith(".zst"), -file_size(p), p))
            found.files.append(best)
            found.shadowed.extend(p for p in candidates if p != best)
        return found

    def sniff(self, sample: Sample) -> int:
        if sample.kind != "jsonl":
            return 0
        return sum(1 for r in sample.records if "payload" in r and r.get("type") in CODEX_TYPES)

    def parse(self, path: str) -> FileResult:
        res = FileResult(path, self.name)
        project = UNKNOWN_PROJECT
        model = UNKNOWN_MODEL
        session = text(stem(path))
        prev_total: tuple[tuple[str, object], ...] | None = None
        try:
            with open_lines(path) as lines:
                for line in lines:
                    if line is OVERSIZED:
                        res.bad_lines += 1  # 單行太長，略過
                        continue
                    if b'"token_count"' not in line and b'"turn_context"' not in line and b'"session_meta"' not in line:
                        continue
                    try:
                        obj: Any = loads_line(line)
                        if not isinstance(obj, dict):
                            raise TypeError("不是 JSON 物件")
                        payload = obj.get("payload")
                        if not isinstance(payload, dict):
                            continue
                        kind = obj.get("type")
                        if kind in ("session_meta", "turn_context"):
                            cwd, name = payload.get("cwd"), payload.get("model")
                            if isinstance(cwd, str) and cwd:
                                project = text(cwd)
                            if isinstance(name, str) and name:
                                model = text(name)
                            sid = payload.get("id")
                            if kind == "session_meta" and isinstance(sid, str) and sid:
                                session = text(sid)
                            continue
                        if kind != "event_msg" or payload.get("type") != "token_count":
                            continue
                        info = payload.get("info")
                        if not isinstance(info, dict):
                            continue
                        total = info.get("total_token_usage")
                        if isinstance(total, dict):
                            signature = tuple(sorted(total.items()))
                            if signature == prev_total:
                                res.duplicates += 1  # 同一次請求的重複事件
                                continue
                            prev_total = signature
                        last = info.get("last_token_usage")
                        if not isinstance(last, dict):
                            continue
                        raw_input = token_count(last.get("input_tokens"))
                        cached = token_count(last.get("cached_input_tokens"))
                        cache_write = token_count(last.get("cache_write_input_tokens"))
                        out = token_count(last.get("output_tokens"))
                        reasoning = clamp_reasoning(token_count(last.get("reasoning_output_tokens")), out)
                        inp = max(raw_input - cached - cache_write, 0)
                        if not (inp or out or cached or cache_write):
                            continue
                        ts = parse_timestamp(obj["timestamp"])
                    except PARSE_ERRORS:
                        res.bad_lines += 1
                        continue
                    res.records.append(
                        Usage(None, self.name, ts, project, model, session, inp, out, reasoning, cache_write, 0, cached)
                    )
        except Exception as e:  # 讀到一半失敗：已讀到的部分照算
            guard(res, e)
        return res
