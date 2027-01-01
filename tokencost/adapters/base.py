"""解析器（Adapter）的共同介面與自動偵測用的取樣工具。

每一種紀錄格式寫成一個 Adapter：

- ``sniff(sample)``：看檔案開頭判斷是不是自己的格式，回傳分數（0 表示不是）
- ``parse(path)``：逐行串流解析整個檔案，回傳正規化後的用量（:class:`~tokencost.usage.FileResult`）
- 本機 AI 工具（Claude Code、Codex、Gemini CLI）另外知道紀錄放在哪裡：``default_home()`` 與 ``find_logs()``

新增一種格式只要寫一個 Adapter 子類別並加進 ``tokencost.adapters.ADAPTERS``。
"""

from __future__ import annotations

import contextlib
import json
import os
import re
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, ClassVar

from ..usage import PARSE_ERRORS, FileResult, loads_line
from ..zstd import MAX_LINE_BYTES, OVERSIZED, ZstdError, is_zst, open_blocks, open_lines, read_whole

SNIFF_BYTES = 256 * 1024
SNIFF_LINES = 40
SNIFF_MIN_LINES = 5  # 開頭幾行很長時（例如貼了截圖），至少看到這麼多行
# 整份讀進來解析的 JSON 檔（Gemini 舊格式、API 回應陣列）最大多少，壓縮檔看解壓後的大小：
# 超過就回報錯誤，不冒險吃光記憶體
MAX_WHOLE_JSON_BYTES = 256 * 1024 * 1024
# 像用量的非 0 數字，不管放在哪一層、外層叫什麼名字
USAGE_NUMBER = re.compile(
    rb'"(?:input|output|prompt|completion)_?tokens"\s*:\s*[1-9]|"tokens"\s*:\s*\{[^{}]*:\s*[1-9]', re.IGNORECASE
)


@dataclass
class Sample:
    """自動偵測用的檔案開頭。"""

    path: str
    kind: str  # "jsonl"、"json" 或 "csv"（依副檔名，.zst 先去掉）
    head: str  # 開頭最多 SNIFF_BYTES 的文字
    records: list[dict[str, Any]] = field(default_factory=list)  # 開頭幾行能解析的 JSON 物件
    complete: bool = False  # head 是否已經是整個檔案

    def document(self) -> Any:
        """整份 JSON 檔解析後的內容；檔案太大（只取樣到開頭）或壞掉時回傳 None。"""
        try:
            return json.loads(self.head) if self.complete else None
        except PARSE_ERRORS:
            return None


@dataclass
class FoundLogs:
    files: list[str] = field(default_factory=list)
    skipped_zst: list[str] = field(default_factory=list)  # 沒有解壓方式而略過的 .zst
    shadowed: list[str] = field(default_factory=list)  # 同一份紀錄的其他副本（沒有重複計算）
    unreadable: list[tuple[str, str]] = field(default_factory=list)  # 列不出內容的資料夾與原因


def file_kind(path: str) -> str:
    name = path.lower()
    if name.endswith(".zst"):
        name = name[:-4]
    if name.endswith(".csv"):
        return "csv"
    if name.endswith(".json"):
        return "json"
    return "jsonl"


def _read_head(path: str) -> tuple[bytes, bool]:
    if not is_zst(path):
        with open(path, "rb") as fh:
            data = fh.read(SNIFF_BYTES + 1)
        return data[:SNIFF_BYTES], len(data) <= SNIFF_BYTES
    parts: list[bytes] = []
    size = 0
    complete = True
    try:
        with open_blocks(path) as blocks:
            for block in blocks:
                parts.append(block)
                size += len(block)
                if size >= SNIFF_BYTES:
                    complete = False
                    break
    except ZstdError:
        if not parts:
            raise
        complete = False  # 提早停止讀取或檔案後段壞掉：取樣到的部分仍可用來判斷
    return b"".join(parts)[:SNIFF_BYTES], complete


def read_sample(path: str) -> Sample:
    """讀檔案開頭做為偵測依據。讀不到時丟出 OSError 或 ZstdError。"""
    raw, complete = _read_head(path)
    head = raw.decode("utf-8-sig", "replace")
    sample = Sample(path, file_kind(path), head, complete=complete)
    if sample.kind == "jsonl":
        lines = raw.split(b"\n")
        sample.records = _objects(lines if complete else lines[:-1], SNIFF_LINES)  # 最後一行可能被截斷
        if not complete and len(sample.records) < SNIFF_MIN_LINES:
            # 取樣的範圍裡沒有幾行完整的（例如第一則訊息貼了截圖）：改成逐行讀，看到足夠的行為止
            with contextlib.suppress(ZstdError), open_lines(path) as stream:
                sample.records = _objects(_up_to(stream, MAX_LINE_BYTES), SNIFF_MIN_LINES)
    return sample


def _objects(lines: Iterable[bytes], limit: int) -> list[dict[str, Any]]:
    """前 limit 個解析得出來的 JSON 物件。"""
    found: list[dict[str, Any]] = []
    for line in lines:
        if line is OVERSIZED or not line.strip():
            continue
        try:
            obj = loads_line(line)
        except PARSE_ERRORS:
            continue
        if isinstance(obj, dict):
            found.append(obj)
            if len(found) >= limit:
                break
    return found


def _up_to(lines: Iterable[bytes], size: int) -> Iterator[bytes]:
    """一行一行交出去，累計超過 size 位元組就停。"""
    for line in lines:
        yield line
        size -= len(line)
        if size <= 0:
            return


def shows_tokens(path: str) -> bool:
    """檔案裡有沒有像用量的非 0 數字。

    一筆用量都讀不到、又看不出是哪種紀錄時，用來分辨「真的沒有用量」和「格式變了」。
    Claude Code 的花費小計（``cost-state``）不是單次請求的用量，不算。
    """
    with open_lines(path) as lines:
        return any(USAGE_NUMBER.search(line) is not None and b'"cost-state"' not in line for line in lines)


def load_whole_json(path: str) -> Any:
    """整份讀進記憶體再解析的 JSON 檔（``.zst`` 會自動解壓）。

    檔案本身或解壓後超過 :data:`MAX_WHOLE_JSON_BYTES` 時丟出 OSError（記為該檔案的錯誤）。
    空檔案（剛建立、還沒寫入）回傳 None。
    """
    if file_size(path) > MAX_WHOLE_JSON_BYTES:
        raise OSError(f"檔案超過 {MAX_WHOLE_JSON_BYTES // 2**20} MB，不整份解析")
    data = read_whole(path, MAX_WHOLE_JSON_BYTES)
    return json.loads(data.decode("utf-8-sig")) if data else None


def on_list_error(unreadable: list[tuple[str, str]]) -> Callable[[OSError], None]:
    """給 ``os.walk`` 的 onerror：列不出內容的資料夾記進 unreadable，否則裡面的紀錄會無聲無息地少算。

    資料夾不存在（沒有用過這個工具，或剛被刪掉）不算。Windows 沒有開啟長路徑支援時，
    太長的路徑也會被說成不存在，要另外分辨。
    """

    def record(error: OSError) -> None:
        path = str(error.filename)
        too_long = os.name == "nt" and len(os.path.abspath(path)) > 247
        if isinstance(error, (FileNotFoundError, NotADirectoryError)) and not too_long:
            return
        why = "路徑太長，請開啟 Windows 的長路徑支援 LongPathsEnabled" if too_long else error.strerror or str(error)
        unreadable.append((path, f"列不出內容：{why.rstrip('。.')}"))

    return record


def walk(root: Path, suffixes: tuple[str, ...], unreadable: list[tuple[str, str]]) -> list[str]:
    """遞迴列出副檔名符合的檔案（排序後回傳，結果穩定）。資料夾不存在時回傳空清單。"""
    found = []
    for dirpath, dirnames, filenames in os.walk(root, onerror=on_list_error(unreadable)):
        dirnames.sort()
        for name in sorted(filenames):
            if name.lower().endswith(suffixes):
                found.append(os.path.join(dirpath, name))
    return found


def file_size(path: str) -> int:
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def is_empty(path: str) -> bool:
    """確定是空檔案。讀不到大小時（路徑太長、剛被搬走）不能當作空的。"""
    try:
        return os.path.getsize(path) == 0
    except OSError:
        return False


def file_mtime(path: str) -> float | None:
    try:
        return os.path.getmtime(path)
    except OSError:
        return None


def stem(path: str) -> str:
    """檔名去掉副檔名（含 .zst），當作 session 名稱的備案。"""
    name = os.path.basename(path)
    if name.lower().endswith(".zst"):
        name = name[:-4]
    return os.path.splitext(name)[0]


class Adapter(ABC):
    name: ClassVar[str]  # 來源名稱，出現在報表的「來源」欄與 --source、--adapter
    label: ClassVar[str]  # 顯示名稱
    formats: ClassVar[str]  # 說明用：支援的檔案格式
    home_env: ClassVar[str | None] = None  # 本機工具：指定資料夾的環境變數
    home_name: ClassVar[str | None] = None  # 本機工具：家目錄底下的預設資料夾

    def lacks_usage(self, sample: Sample) -> bool:
        """檔案開頭有沒有「該有用量、卻找不到」的模型回覆：格式變了，不能當作 0。

        用量讀得到但是 0、不收費的拒答、還沒跑完或被中斷的回覆，都不算。
        """
        return False

    @property
    def is_local_tool(self) -> bool:
        return self.home_name is not None

    def default_home(self) -> Path | None:
        if self.home_name is None:
            return None
        env = os.environ.get(self.home_env, "").strip() if self.home_env else ""
        return Path(env).expanduser() if env else Path.home() / self.home_name

    def find_logs(self, home: Path, can_read_zst: bool) -> FoundLogs:
        """在本機工具的資料夾裡找紀錄檔。只有本機工具需要實作。"""
        return FoundLogs()

    @abstractmethod
    def sniff(self, sample: Sample) -> float:
        """這個檔案像不像自己的格式：回傳分數，0 表示不是，不到 1 表示只有間接的線索。"""

    @abstractmethod
    def parse(self, path: str) -> FileResult:
        """串流解析整個檔案。單行壞掉只計入 bad_lines；讀檔失敗寫進 error，已讀到的部分照算。"""


def guard(res: FileResult, exc: BaseException) -> None:
    """把讀檔時的例外記到結果裡（任何意外都不能讓整次掃描中止）。"""
    if isinstance(exc, (OSError, ZstdError)):
        res.error = str(exc)
    else:
        res.error = f"{type(exc).__name__}: {exc}"
