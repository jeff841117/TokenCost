"""找出要掃描的紀錄檔。

兩種來源：

1. **本機 AI 工具的預設資料夾**（沒有指定 ``--input`` 時）：Claude Code（``~/.claude``）、
   Codex（``~/.codex``）、Gemini CLI（``~/.gemini``）。每個解析器知道自己的紀錄放在哪裡、
   怎麼排除重複副本，格式已知，不需要偵測。
2. **``--input`` 指定的檔案或資料夾**：資料夾會遞迴找 ``.jsonl``、``.json``、``.csv``
   （以及它們的 ``.zst`` 壓縮檔）；每個檔案的格式由解析器自動偵測，或用 ``--adapter`` 指定。
   同一個資料夾裡同名的 ``x.jsonl`` 與 ``x.jsonl.zst`` 只讀未壓縮的那份。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from .adapters import AUTO, get
from .adapters.base import file_size, walk

INPUT_SUFFIXES = (".jsonl", ".json", ".csv", ".jsonl.zst", ".json.zst", ".csv.zst")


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
    return result


def discover_inputs(paths: list[Path], adapter: str = AUTO, can_read_zst: bool = True) -> Discovery:
    """展開 ``--input``：檔案照收（任何副檔名），資料夾遞迴找支援的副檔名。"""
    candidates: list[str] = []
    seen: set[str] = set()
    for p in paths:
        found = walk(p, INPUT_SUFFIXES) if p.is_dir() else [str(p)]
        for path in found:
            real = os.path.normcase(os.path.abspath(path))
            if real not in seen:
                seen.add(real)
                candidates.append(path)

    plain = {os.path.normcase(os.path.abspath(c)) for c in candidates if not c.lower().endswith(".zst")}
    result = Discovery()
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
