"""Claude Code：``~/.claude/projects/**/*.jsonl``。

- ``type: "assistant"`` 行的 ``message.usage`` 是一次 API 請求的用量
- 同一個回應常被寫成好幾行（每個 content block 一行、串流途中也會寫），
  續接或分叉的 session 也會把整段歷史複製到另一個檔案：以 ``message.id`` + ``requestId`` 跨檔去重，各欄取最大值
- 快取寫入依 ``cache_creation`` 分成 5 分鐘與 1 小時；舊紀錄只有總數時全部算 5 分鐘
- 推理（thinking）token 已含在 ``output_tokens``；新版紀錄另外記在 ``output_tokens_details.thinking_tokens``
- Fast、Batch、指定美國區等計價方案，以及伺服器自動壓縮、顧問模型、改由其他模型回答時的額外用量，
  規則見 :mod:`~tokencost.adapters.anthropic_usage`
- 對話壓縮（``compact_boundary``）那次請求，Claude Code 沒有留下用量，只能計次數並提醒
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
)
from ..zstd import OVERSIZED, open_lines
from .anthropic_usage import anthropic_parts
from .base import Adapter, FoundLogs, Sample, guard, stem, walk

SYNTHETIC_MODEL = "<synthetic>"  # Claude Code 自己產生、沒有實際呼叫 API 的訊息
CLAUDE_TYPES = frozenset(("user", "assistant", "summary", "system"))
# 標題、摘要、檔案快照、排隊中的輸入這類沒有用量的行，種類很多而且常常新增：不逐一列名，看它們共同的欄位
CLAUDE_IDS = ("sessionId", "leafUuid", "messageId", "uuid")
JOURNAL = "journal.jsonl"  # 工作流程的進度，不是對話紀錄


def claude_project_fallback(path: str) -> str:
    """紀錄裡沒有 cwd 時，用 ``~/.claude/projects/<資料夾>`` 的資料夾名稱當專案。"""
    parts = os.path.normpath(path).split(os.sep)
    try:
        i = len(parts) - 1 - parts[::-1].index("projects")
        return parts[i + 1] if i + 2 < len(parts) else UNKNOWN_PROJECT
    except ValueError:
        return UNKNOWN_PROJECT


def claude_usage(obj: object, path: str, session_fallback: str) -> list[Usage]:
    """一行 Claude Code 紀錄 → 用量（通常一筆）。不是用量的行回傳空清單；格式錯誤丟出例外。"""
    if not isinstance(obj, dict):
        raise TypeError("不是 JSON 物件")
    if obj.get("type") != "assistant":
        return []
    msg = obj.get("message")
    if not isinstance(msg, dict):
        return []
    usage = msg.get("usage")
    if not isinstance(usage, dict):
        return []
    model = msg.get("model") or UNKNOWN_MODEL
    if not isinstance(model, str):
        raise TypeError("model 不是字串")
    if model == SYNTHETIC_MODEL:
        return []
    parts = anthropic_parts(msg, usage)
    if not parts:
        return []
    ts = parse_timestamp(obj["timestamp"])
    project = obj.get("cwd")
    if not isinstance(project, str) or not project:
        project = claude_project_fallback(path)
    session = obj.get("sessionId")
    if not isinstance(session, str) or not session:
        session = session_fallback
    mid, rid = msg.get("id"), obj.get("requestId")
    key = f"{mid}|{rid}" if (mid or rid) else None
    project, model, session = text(project), text(model), text(session)
    return [
        Usage(
            key if key is None or not p.suffix else key + p.suffix,
            "claude",
            ts,
            project,
            text(p.model) if p.model else model,
            session,
            *p.tokens,
            p.tier,
        )
        for p in parts
    ]


def compaction_id(obj: object) -> str | None:
    """對話壓縮事件的識別碼；不是壓縮事件時回傳 None。"""
    if not isinstance(obj, dict) or obj.get("type") != "system" or obj.get("subtype") != "compact_boundary":
        return None
    uid = obj.get("uuid")
    return uid if isinstance(uid, str) and uid else None


def _is_side_line(r: dict[str, Any]) -> bool:
    """像是 Claude Code 寫的、沒有用量的行。模型回覆不算：回覆讀不到用量表示格式變了。"""
    kind = r.get("type")
    if not isinstance(kind, str) or kind == "assistant" or "payload" in r or "projectHash" in r:
        return False
    return any(isinstance(r.get(key), str) for key in CLAUDE_IDS)


class ClaudeCodeAdapter(Adapter):
    name = "claude"
    label = "Claude Code"
    formats = "JSONL（~/.claude/projects）"
    home_env = "CLAUDE_CONFIG_DIR"
    home_name = ".claude"

    def find_logs(self, home: Path, can_read_zst: bool) -> FoundLogs:
        found = FoundLogs()
        logs = walk(home / "projects", (".jsonl",), found.unreadable)
        found.files = [p for p in logs if os.path.basename(p) != JOURNAL]
        return found

    def sniff(self, sample: Sample) -> float:
        if sample.kind != "jsonl":
            return 0
        score = 0
        for r in sample.records:
            if "payload" in r or r.get("type") not in CLAUDE_TYPES:
                continue
            if "parentUuid" in r or "uuid" in r or "requestId" in r or isinstance(r.get("message"), dict):
                score += 1
        if not score and sample.records and all(map(_is_side_line, sample.records)):
            return 0.5  # 還沒有對話，只有標題、摘要之類的行；看得到用量的其他格式優先
        return score

    def lacks_usage(self, sample: Sample) -> bool:
        for r in sample.records:
            message = r.get("message")
            if not isinstance(message, dict):
                message = {}
            if message.get("model") == SYNTHETIC_MODEL:
                continue
            usage = message.get("usage")
            readable = isinstance(usage, dict) and bool(usage.keys() & {"input_tokens", "output_tokens"})
            if readable != (r.get("type") == "assistant"):
                return True  # 模型回覆沒有用量，或有用量的行不叫 assistant：欄位改名了
        return False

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
                        if b'"compact_boundary"' in line:
                            self._note_compaction(res, line)
                        continue
                    try:
                        obj: Any = loads_line(line)
                        found = claude_usage(obj, path, session)
                    except PARSE_ERRORS:
                        res.bad_lines += 1
                        continue
                    for rec in found:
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

    @staticmethod
    def _note_compaction(res: FileResult, line: bytes) -> None:
        try:
            uid = compaction_id(loads_line(line))
        except PARSE_ERRORS:
            return  # 不是用量，壞了也不影響金額
        if uid is not None:
            res.unmetered.append(uid)
