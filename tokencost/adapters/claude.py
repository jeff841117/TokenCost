"""Claude Code：``~/.claude/projects/**/*.jsonl``。

- ``type: "assistant"`` 行的 ``message.usage`` 是一次 API 請求的用量
- 同一個回應常被寫成好幾行（每個 content block 一行、串流途中也會寫），
  續接或分叉的 session 也會把整段歷史複製到另一個檔案：以 ``message.id`` + ``requestId`` 跨檔去重，各欄取最大值
- 快取寫入依 ``cache_creation`` 分成 5 分鐘與 1 小時；舊紀錄只有總數時全部算 5 分鐘
- 推理（thinking）token 已含在 ``output_tokens``，紀錄沒有另外拆開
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
    loads_line,
    merge_max,
    parse_timestamp,
    text,
    token_count,
)
from ..zstd import OVERSIZED, open_lines
from .base import Adapter, FoundLogs, Sample, guard, stem, walk

SYNTHETIC_MODEL = "<synthetic>"  # Claude Code 自己產生、沒有實際呼叫 API 的訊息
CLAUDE_TYPES = frozenset(("user", "assistant", "summary", "system"))


def claude_project_fallback(path: str) -> str:
    """紀錄裡沒有 cwd 時，用 ``~/.claude/projects/<資料夾>`` 的資料夾名稱當專案。"""
    parts = os.path.normpath(path).split(os.sep)
    try:
        i = len(parts) - 1 - parts[::-1].index("projects")
        return parts[i + 1] if i + 2 < len(parts) else UNKNOWN_PROJECT
    except ValueError:
        return UNKNOWN_PROJECT


def claude_usage(obj: object, path: str, session_fallback: str) -> Usage | None:
    """一行 Claude Code 紀錄 → 用量。不是用量的行回傳 None；格式錯誤丟出例外。"""
    if not isinstance(obj, dict):
        raise TypeError("不是 JSON 物件")
    if obj.get("type") != "assistant":
        return None
    msg = obj.get("message")
    if not isinstance(msg, dict):
        return None
    usage = msg.get("usage")
    if not isinstance(usage, dict):
        return None
    model = msg.get("model") or UNKNOWN_MODEL
    if not isinstance(model, str):
        raise TypeError("model 不是字串")
    if model == SYNTHETIC_MODEL:
        return None
    inp = token_count(usage.get("input_tokens"))
    out = token_count(usage.get("output_tokens"))
    cr = token_count(usage.get("cache_read_input_tokens"))
    cc = usage.get("cache_creation")
    if isinstance(cc, dict) and ("ephemeral_5m_input_tokens" in cc or "ephemeral_1h_input_tokens" in cc):
        cw5 = token_count(cc.get("ephemeral_5m_input_tokens"))
        cw1h = token_count(cc.get("ephemeral_1h_input_tokens"))
    else:
        # 舊版紀錄只有總數，沒有拆 5 分鐘／1 小時，全部視為 5 分鐘快取
        cw5, cw1h = token_count(usage.get("cache_creation_input_tokens")), 0
    if not (inp or out or cr or cw5 or cw1h):
        return None
    ts = parse_timestamp(obj["timestamp"])
    project = obj.get("cwd")
    if not isinstance(project, str) or not project:
        project = claude_project_fallback(path)
    session = obj.get("sessionId")
    if not isinstance(session, str) or not session:
        session = session_fallback
    mid, rid = msg.get("id"), obj.get("requestId")
    key = f"{mid}|{rid}" if (mid or rid) else None
    return Usage(key, "claude", ts, text(project), text(model), text(session), inp, out, 0, cw5, cw1h, cr)


class ClaudeCodeAdapter(Adapter):
    name = "claude"
    label = "Claude Code"
    formats = "JSONL（~/.claude/projects）"
    home_env = "CLAUDE_CONFIG_DIR"
    home_name = ".claude"

    def find_logs(self, home: Path, can_read_zst: bool) -> FoundLogs:
        return FoundLogs(files=walk(home / "projects", (".jsonl",)))

    def sniff(self, sample: Sample) -> int:
        if sample.kind != "jsonl":
            return 0
        score = 0
        for r in sample.records:
            if "payload" in r or r.get("type") not in CLAUDE_TYPES:
                continue
            if "parentUuid" in r or "uuid" in r or "requestId" in r or isinstance(r.get("message"), dict):
                score += 1
        return score

    def parse(self, path: str) -> FileResult:
        res = FileResult(path, self.name)
        by_key: dict[str, Usage] = {}
        session = text(stem(path))
        try:
            with open_lines(path) as lines:
                for line in lines:
                    if line is OVERSIZED:
                        res.bad_lines += 1  # 單行太長，略過
                        continue
                    if b'"usage"' not in line or b'"assistant"' not in line:
                        continue
                    try:
                        obj: Any = loads_line(line)
                        rec = claude_usage(obj, path, session)
                    except PARSE_ERRORS:
                        res.bad_lines += 1
                        continue
                    if rec is None:
                        continue
                    if rec.key is None:
                        res.records.append(rec)
                        continue
                    prev = by_key.get(rec.key)
                    if prev is None:
                        by_key[rec.key] = rec
                    else:
                        res.duplicates += 1
                        by_key[rec.key] = merge_max(prev, rec)
        except Exception as e:  # 讀到一半失敗：已讀到的部分照算
            guard(res, e)
        res.records.extend(by_key.values())
        return res
