"""Codex：``~/.codex/sessions/**`` 與 ``~/.codex/archived_sessions/**`` 的 ``.jsonl`` 與 ``.jsonl.zst``。

一次請求的用量有兩種寫法，新版的檔案兩種都有：

- ``token_usage_record``（新版）：每次請求一筆，有 ``response_id``。壓縮脈絡的請求只出現在這裡
- ``event_msg`` / ``token_count``（新舊版都有）：``info.last_token_usage`` 是一次請求的用量；
  ``total_token_usage`` 和上一筆相同表示同一次請求重複送出，略過

同一個檔案裡，``token_usage_record`` 已經算過的用量會從 ``token_count`` 抵銷（數字完全相同的一對一抵銷），
剩下的 ``token_count``（舊版寫的那一段）照算。

- ``input_tokens`` 已包含快取讀取與快取寫入，這裡扣掉；``output_tokens`` 已包含推理 token
- 模型與專案取最近一次 ``session_meta`` / ``turn_context``；session 取檔案裡第一個 ``session_meta`` 的 ``id``
  （分叉的檔案後面還會有來源 session 的 ``session_meta``）
- 分叉的 session（``forked_from_id``）會複製來源的歷史，時間改成分叉當下：用「來源 session＋累計數字」
  當識別碼，彙整時跨檔去重
- 子代理（``parent_thread_id``）的檔案開頭可能有一筆來源 session 的累計快照：累計數字比單次用量大，
  而且沒有對應的 ``token_usage_record``。那不是子代理自己的請求，不算
- 同一份 session 可能同時有多個副本（``.jsonl`` 與 ``.jsonl.zst``，或同時出現在兩個資料夾），以檔名判斷只算一份
- 紀錄沒有寫是不是用 Fast 模式，一律以標準方案計價
"""

from __future__ import annotations

import hashlib
import os
from collections import Counter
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
from ..zstd import OVERSIZED, is_zst, open_lines
from .base import Adapter, FoundLogs, Sample, file_size, guard, stem, walk

CODEX_SUBDIRS = ("sessions", "archived_sessions")
CODEX_TYPES = frozenset(
    ("session_meta", "turn_context", "event_msg", "response_item", "compacted", "token_usage_record")
)
TOOL_RESULTS = frozenset(("function_call_output", "custom_tool_call_output"))
REPLY_STARTED = frozenset(("reasoning", "function_call", "custom_tool_call"))
TURN_DONE = frozenset(("task_complete", "turn_complete"))
Counts = tuple[int, int, int, int, int]  # 輸入、輸出、推理、快取寫入、快取讀取


def codex_counts(block: dict[str, Any]) -> Counts:
    raw_input = token_count(block.get("input_tokens"))
    cached = token_count(block.get("cached_input_tokens"))
    cache_write = token_count(block.get("cache_write_input_tokens"))
    out = token_count(block.get("output_tokens"))
    reasoning = clamp_reasoning(token_count(block.get("reasoning_output_tokens")), out)
    return max(raw_input - cached - cache_write, 0), out, reasoning, cache_write, cached


def event_key(session: str, total: dict[str, Any], counts: Counts, seen: Counter[str]) -> str:
    """舊版事件的識別碼：session ＋ 累計數字與這次用量的摘要 ＋ 在檔案裡第幾次出現。

    同一個 session 的累計數字只會增加，所以分叉時複製過去的那一段（時間會被改寫）算出來的識別碼相同。
    """
    raw = repr((sorted(total.items()), counts)).encode("utf-8", "surrogatepass")
    digest = hashlib.blake2b(raw, digest_size=9).hexdigest()
    seen[digest] += 1
    return f"{event_prefix(session)}{digest}#{seen[digest]}"


def event_prefix(session: str) -> str:
    return f"codex-event|{session}|"


def _text_field(payload: dict[str, Any], name: str) -> str | None:
    value = payload.get(name)
    return value if isinstance(value, str) and value else None


class CodexAdapter(Adapter):
    name = "codex"
    label = "Codex"
    formats = "JSONL、JSONL.zst（~/.codex/sessions）"
    home_env = "CODEX_HOME"
    home_name = ".codex"

    def find_logs(self, home: Path, can_read_zst: bool) -> FoundLogs:
        found = FoundLogs()
        groups: dict[str, list[str]] = {}
        for sub in CODEX_SUBDIRS:
            for path in walk(home / sub, (".jsonl", ".jsonl.zst"), found.unreadable):
                name = os.path.basename(path)
                key = name[: -len(".zst")] if is_zst(name) else name
                groups.setdefault(key, []).append(path)
        for key in sorted(groups):
            candidates = groups[key]
            readable = [p for p in candidates if can_read_zst or not is_zst(p)]
            if not readable:
                found.skipped_zst.extend(candidates)
                continue
            # 未壓縮優先，其次檔案大（較完整）的優先；同分時取路徑排序較前者，讓結果穩定
            best = min(readable, key=lambda p: (is_zst(p), -file_size(p), p))
            found.files.append(best)
            found.shadowed.extend(p for p in candidates if p != best)
        return found

    def sniff(self, sample: Sample) -> int:
        if sample.kind != "jsonl":
            return 0
        return sum(1 for r in sample.records if "payload" in r and r.get("type") in CODEX_TYPES)

    def lacks_usage(self, sample: Sample) -> bool:
        # Codex 要等一次回覆結束、它呼叫的工具也全部跑完才寫用量，所以確定有一次回覆跑完才算：
        # 有最後的回覆內容，或工具有結果之後又開始了下一次回覆（只有結果時，可能還有別的工具在跑）
        finished = tool_done = False
        for record in sample.records:
            payload = record.get("payload")
            if not isinstance(payload, dict):
                continue
            kind = payload.get("type")
            usage = None
            if record.get("type") == "token_usage_record":
                usage = payload.get("usage")
            elif kind == "token_count" and isinstance(info := payload.get("info"), dict):
                usage = info.get("last_token_usage")
            if isinstance(usage, dict) and usage.keys() & {"input_tokens", "output_tokens"}:
                return False  # 用量讀得到，只是 0
            finished |= tool_done and kind in REPLY_STARTED
            finished |= kind in TURN_DONE and bool(payload.get("last_agent_message"))
            tool_done = kind in TOOL_RESULTS or (tool_done and kind != "turn_aborted")
        return finished

    def parse(self, path: str) -> FileResult:
        res = FileResult(path, self.name)
        project = UNKNOWN_PROJECT
        model = UNKNOWN_MODEL
        session = text(stem(path))
        subagent = False
        snapshot: Usage | None = None  # 子代理開頭的第一筆事件，累計數字比單次用量大
        prev_total: tuple[tuple[str, object], ...] | None = None
        events: list[tuple[Counts, Usage]] = []  # token_count 事件，讀完整個檔案才知道哪些已經算過
        requests: dict[str, Usage] = {}  # response_id → token_usage_record
        recorded: Counter[Counts] = Counter()
        seen: Counter[str] = Counter()
        try:
            with open_lines(path) as lines:
                for line in lines:
                    if line is OVERSIZED:
                        res.bad_lines += 1  # 單行太長，略過
                        continue
                    if (
                        b'"token_count"' not in line
                        and b'"token_usage_record"' not in line
                        and b'"turn_context"' not in line
                        and b'"session_meta"' not in line
                    ):
                        continue
                    try:
                        obj: Any = loads_line(line)
                        if not isinstance(obj, dict):
                            raise TypeError("不是 JSON 物件")
                        payload = obj.get("payload")
                        if not isinstance(payload, dict):
                            continue
                        kind = obj.get("type")
                        if kind == "session_meta":
                            sid = _text_field(payload, "id")
                            if res.session_id is None:
                                res.session_id = sid
                                res.parent_id = _text_field(payload, "forked_from_id")
                                session = text(sid) if sid else session
                                subagent = _text_field(payload, "parent_thread_id") is not None
                            elif sid != res.session_id:
                                continue  # 來源 session 的 session_meta
                        if kind in ("session_meta", "turn_context"):
                            project = text(_text_field(payload, "cwd") or project)
                            model = text(_text_field(payload, "model") or model)
                            continue
                        if kind == "token_usage_record":
                            usage = payload.get("usage")
                            if not isinstance(usage, dict):
                                continue
                            counts = codex_counts(usage)
                            if not any(counts):
                                continue
                            rec = self._usage(
                                obj, counts, project, text(_text_field(payload, "model") or model), session
                            )
                            rid = _text_field(payload, "response_id")
                            if rid is None:
                                res.records.append(rec)
                            elif rid in requests:
                                res.duplicates += 1
                                continue
                            else:
                                requests[rid] = rec._replace(key=f"codex|{rid}")
                            recorded[counts] += 1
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
                        counts = codex_counts(last)
                        if not any(counts):
                            continue
                        rec = self._usage(obj, counts, project, model, session)
                        if isinstance(total, dict):
                            rec = rec._replace(key=event_key(session, total, counts, seen))
                            if subagent and not events and codex_counts(total) != counts:
                                snapshot = rec
                        events.append((counts, rec))
                    except PARSE_ERRORS:
                        res.bad_lines += 1
        except Exception as e:  # 讀到一半失敗：已讀到的部分照算
            guard(res, e)
        res.records.extend(requests.values())
        for counts, rec in events:
            if recorded[counts] > 0:
                recorded[counts] -= 1  # 同一次請求，token_usage_record 已經算過
            elif rec is snapshot:
                res.duplicates += 1  # 來源 session 的累計快照
            else:
                res.records.append(rec)
        return res

    def _usage(self, obj: dict[str, Any], counts: Counts, project: str, model: str, session: str) -> Usage:
        inp, out, reasoning, cache_write, cached = counts
        ts = parse_timestamp(obj["timestamp"])
        return Usage(None, self.name, ts, project, model, session, inp, out, reasoning, cache_write, 0, cached)
