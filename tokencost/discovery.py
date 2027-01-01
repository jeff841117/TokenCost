"""找出要掃描的紀錄檔。

兩種來源：

1. **本機 AI 工具的預設資料夾**（沒有指定 ``--input`` 時）：Claude Code（``~/.claude``）、
   Codex（``~/.codex``）、Gemini CLI（``~/.gemini``）。每個解析器知道自己的紀錄放在哪裡、
   怎麼排除重複副本，格式已知，不需要偵測。
2. **``--input`` 指定的檔案或資料夾**：資料夾會遞迴找 ``.jsonl``、``.json``、``.csv``
   （以及它們的 ``.zst`` 壓縮檔）；每個檔案的格式由解析器自動偵測，或用 ``--adapter`` 指定。
   同一個資料夾裡同名的 ``x.jsonl`` 與 ``x.jsonl.zst`` 只讀未壓縮的那份。
   本機工具放在紀錄旁邊的設定、登入資料、清單與附屬檔不是用量紀錄，會略過（見 :func:`_expand`）。
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from .adapters import AUTO, get
from .adapters.base import file_size, on_list_error, walk
from .adapters.claude import JOURNAL
from .adapters.codex import CODEX_SUBDIRS

INPUT_SUFFIXES = (".jsonl", ".json", ".csv", ".jsonl.zst", ".json.zst", ".csv.zst")
# 各工具的資料夾裡，用量紀錄只放在這幾個子資料夾；其他是設定、登入資料、輸入歷史
LOG_DIRS = {".claude": ("projects",), ".codex": CODEX_SUBDIRS, ".gemini": ("tmp",)}
# Claude Code 的 session 編號：紀錄檔的檔名，也是放子代理紀錄與附屬檔的資料夾名稱
SESSION_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE)
SESSION_PARTS = frozenset(("subagents", "tool-results"))
SESSION_INDEX = "sessions-index.json"  # Claude Code 的 session 清單


@dataclass(frozen=True)
class LogFile:
    adapter: str  # 解析器名稱，或 auto（自動偵測）
    path: str
    size: int


@dataclass
class Discovery:
    files: list[LogFile] = field(default_factory=list)
    # 沒有 zstd 解壓方式而略過的 .zst
    skipped_zst: list[str] = field(default_factory=list)
    # 同一份紀錄的其他副本（沒有重複計算）
    shadowed: list[str] = field(default_factory=list)
    # 列不出內容的資料夾與原因：裡面的紀錄沒有算進去
    unreadable: list[tuple[str, str]] = field(default_factory=list)
    # 指定的資料夾裡，一個紀錄檔都沒有的
    without_logs: list[str] = field(default_factory=list)

    def count(self, adapter: str) -> int:
        return sum(1 for f in self.files if f.adapter == adapter)


def discover_local(homes: dict[str, Path], can_read_zst: bool) -> Discovery:
    """在本機工具的資料夾裡找紀錄檔。``homes``：解析器名稱 → 資料夾。資料夾不存在時當作沒有紀錄。"""
    result = Discovery()
    for name, home in homes.items():
        found = get(name).find_logs(home, can_read_zst)
        result.files.extend(LogFile(name, p, file_size(p)) for p in found.files)
        result.skipped_zst.extend(found.skipped_zst)
        result.shadowed.extend(found.shadowed)
        result.unreadable.extend(found.unreadable)
    return result


def _is_claude_session(folder: Path, dirnames: list[str]) -> bool:
    """Claude Code 的 ``<session>/`` 資料夾：旁邊有同名的紀錄檔，或裡面有它固定的子資料夾。"""
    if folder.name == "subagents":  # 直接指定這個子資料夾
        return SESSION_ID.fullmatch(folder.parent.name) is not None
    if SESSION_ID.fullmatch(folder.name) is None:
        return False
    return not SESSION_PARTS.isdisjoint(dirnames) or os.path.isfile(f"{folder}.jsonl")


def _expand(root: Path, unreadable: list[tuple[str, str]]) -> list[str]:
    """資料夾底下可能是用量紀錄的檔案。

    本機工具會在紀錄旁邊放別的檔案，當成紀錄來讀只會「認不出格式」，讓上限檢查每次都無法判定：

    - ``.claude``、``.codex``、``.gemini`` 裡，只看放紀錄的子資料夾（:data:`LOG_DIRS`）
    - Claude Code 的 ``<session>/`` 裡，只有 ``.jsonl`` 是紀錄；其他是子代理的說明、工具輸出、標題
    """
    found: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root, onerror=on_list_error(unreadable)):
        dirnames.sort()
        folder = Path(os.path.abspath(dirpath))
        if _is_claude_session(folder, dirnames):
            logs = walk(Path(dirpath), (".jsonl", ".jsonl.zst"), unreadable)
            found += [p for p in logs if os.path.basename(p) != JOURNAL]
            dirnames.clear()
            continue
        only = LOG_DIRS.get(folder.name)
        if folder.parent.name == "tmp" and folder.parent.parent.name == ".gemini":
            only = ("chats",)
        if only is not None:
            dirnames[:] = [d for d in dirnames if d in only]
            continue
        names = [n for n in sorted(filenames) if n.lower().endswith(INPUT_SUFFIXES) and n != SESSION_INDEX]
        found += [os.path.join(dirpath, n) for n in names]
    return found


def discover_inputs(paths: list[Path], adapter: str = AUTO, can_read_zst: bool = True) -> Discovery:
    """展開 ``--input``：檔案照收（任何副檔名），資料夾遞迴找支援的副檔名。"""
    result = Discovery()
    candidates: list[str] = []
    seen: set[str] = set()
    for p in paths:
        found = _expand(p, result.unreadable) if p.is_dir() else [str(p)]
        if not found:
            result.without_logs.append(str(p))
        for path in found:
            real = os.path.normcase(os.path.abspath(path))
            if real not in seen:
                seen.add(real)
                candidates.append(path)

    plain = {os.path.normcase(os.path.abspath(c)) for c in candidates if not c.lower().endswith(".zst")}
    for path in candidates:
        if path.lower().endswith(".zst"):
            if os.path.normcase(os.path.abspath(path[:-4])) in plain:
                result.shadowed.append(path)  # 同一份紀錄已經有未壓縮的版本
                continue
            if not can_read_zst:
                result.skipped_zst.append(path)
                continue
        result.files.append(LogFile(adapter, path, file_size(path)))
    return result
