"""解析器註冊表與自動偵測。

新增一種紀錄格式：寫一個 :class:`~tokencost.adapters.base.Adapter` 子類別，加進下面的 ``ADAPTERS``。
順序就是偵測時分數相同的優先順序。
"""

from __future__ import annotations

from ..usage import FileResult
from ..zstd import ZstdError
from .api import ApiLogAdapter
from .base import Adapter, FoundLogs, Sample, read_sample, shows_tokens
from .claude import ClaudeCodeAdapter
from .codex import CodexAdapter
from .csv_logs import CsvAdapter
from .gemini import GeminiCliAdapter

AUTO = "auto"

ADAPTERS: tuple[Adapter, ...] = (
    ClaudeCodeAdapter(),
    CodexAdapter(),
    GeminiCliAdapter(),
    ApiLogAdapter(),
    CsvAdapter(),
)
_BY_NAME = {a.name: a for a in ADAPTERS}
NAMES = tuple(_BY_NAME)
LOCAL_TOOLS = tuple(a for a in ADAPTERS if a.is_local_tool)

__all__ = [
    "ADAPTERS",
    "AUTO",
    "LOCAL_TOOLS",
    "NAMES",
    "Adapter",
    "FoundLogs",
    "Sample",
    "detect",
    "get",
    "parse_job",
]


def get(name: str) -> Adapter:
    return _BY_NAME[name]


def detect(path: str) -> Adapter | None:
    """看檔案開頭判斷格式；認不出來時回傳 None。讀不到檔時丟出 OSError 或 ZstdError。"""
    return _best_match(read_sample(path))


def _best_match(sample: Sample) -> Adapter | None:
    best: Adapter | None = None
    best_score = 0.0
    for adapter in ADAPTERS:
        score = adapter.sniff(sample)
        if score > best_score:
            best, best_score = adapter, score
    return best


def parse_job(job: tuple[str, str]) -> FileResult:
    """平行處理用的進入點：``(解析器名稱或 auto, 路徑)`` → 解析結果。"""
    name, path = job
    try:
        try:
            adapter = detect(path) if name == AUTO else get(name)
        except (OSError, ZstdError) as e:
            return FileResult(path, AUTO, error=str(e))
        if adapter is None:
            return FileResult(path, AUTO, unrecognized=True)
        found = adapter.parse(path)
        if not (found.records or found.duplicates or found.bad_lines or found.error):
            # 一筆用量都沒讀到：格式變了，或指定錯格式（其實是別種紀錄），都不能當作 0
            sample = read_sample(path)
            found.unrecognized = (
                _best_match(sample) not in (None, adapter)
                or adapter.lacks_usage(sample)
                or (adapter.sniff(sample) < 1 and shows_tokens(path))
            )
        return found
    except Exception as e:  # 最後一道防線：任何意外都不能讓整次掃描中止
        return FileResult(path, name, error=f"{type(e).__name__}: {e}")
