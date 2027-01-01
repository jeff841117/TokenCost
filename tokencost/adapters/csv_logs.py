"""CSV 用量表：每一列是一次請求（例如 API 後台匯出的用量明細、自己記的用量表）。

第一列是欄位名稱，不分大小寫、空白與底線可以混用。認得的欄位（任一個別名即可）：

==============  ================================================================
欄位            別名
==============  ================================================================
時間（必填）    timestamp、time、datetime、date、created_at、usage_date
模型（必填）    model、model_name、model_id
輸入            input_tokens、input、uncached_input_tokens、prompt_tokens（含快取，會扣掉快取讀取）
輸出            output_tokens、output、completion_tokens
推理            reasoning_tokens、thinking_tokens（是輸出的一部分）
快取讀取        cache_read_tokens、cache_read_input_tokens、cached_tokens、cached_input_tokens
快取寫入        cache_write_tokens、cache_creation_input_tokens、cache_write_5m_tokens
快取寫入 1 小時  cache_write_1h_tokens
專案            project、workspace、cwd
session         session_id、session、conversation_id
計價方案        service_tier、tier、speed（例如 batch、flex、fast、fast+us；空白或 standard 是牌價）
==============  ================================================================

只有日期、沒有時間（例如 ``2026-12-01``）時，當作那一天的中午（UTC）計，換時區時才不會跑到前一天。

不是 UTF-8 的列（例如 Excel 存成 Big5）只影響那一列：用得到的欄位解不開時算壞行，其他列照算。
"""

from __future__ import annotations

import csv
import os
import re
from collections.abc import Iterable, Iterator

from ..usage import (
    PARSE_ERRORS,
    UNKNOWN_PROJECT,
    FileResult,
    Usage,
    clamp_reasoning,
    parse_timestamp,
    text,
    tier_name,
    token_count,
)
from ..zstd import OVERSIZED, open_lines
from .base import Adapter, Sample, guard, stem

COLUMNS: dict[str, tuple[str, ...]] = {
    "time": ("timestamp", "time", "datetime", "date", "createdat", "usagedate"),
    "model": ("model", "modelname", "modelid"),
    "input": ("inputtokens", "input", "uncachedinputtokens"),
    "prompt": ("prompttokens",),
    "output": ("outputtokens", "output", "completiontokens"),
    "reasoning": ("reasoningtokens", "thinkingtokens"),
    "cache_read": ("cachereadtokens", "cachereadinputtokens", "cachedtokens", "cachedinputtokens"),
    "cache_write_5m": ("cachewritetokens", "cachecreationinputtokens", "cachewrite5mtokens"),
    "cache_write_1h": ("cachewrite1htokens",),
    "project": ("project", "workspace", "cwd"),
    "session": ("sessionid", "session", "conversationid"),
    "tier": ("servicetier", "tier", "speed"),
}
TOKEN_COLUMNS = ("input", "prompt", "output", "cache_read", "cache_write_5m")
UNDECODABLE = re.compile("[\udc80-\udcff]")  # surrogateescape 留下的、解不開的位元組
DATE_ONLY = re.compile(r"\d{4}-\d{2}-\d{2}")


def _norm(name: str) -> str:
    return re.sub(r"[\s_\-]+", "", name.strip().lower())


def map_columns(header: list[str]) -> dict[str, int]:
    """欄位名稱 → 位置。同一種欄位有多個別名時取第一個出現的。"""
    names = [_norm(h) for h in header]
    mapping: dict[str, int] = {}
    for field, aliases in COLUMNS.items():
        for alias in aliases:
            if alias in names:
                mapping[field] = names.index(alias)
                break
    return mapping


def _usable(mapping: dict[str, int]) -> bool:
    return "time" in mapping and "model" in mapping and any(c in mapping for c in TOKEN_COLUMNS)


def _when(value: str) -> float:
    value = value.strip()
    if DATE_ONLY.fullmatch(value):
        value += "T12:00:00+00:00"
    return parse_timestamp(value)


def csv_usage(row: list[str], cols: dict[str, int], project: str, session: str) -> Usage | None:
    def cell(field: str) -> str:
        i = cols.get(field)
        value = row[i].strip() if i is not None and i < len(row) else ""
        if UNDECODABLE.search(value):
            raise ValueError("不是 UTF-8 編碼的文字")
        return value

    def tokens(field: str) -> int:
        value = cell(field)
        return token_count(value) if value else 0

    cr = tokens("cache_read")
    inp = tokens("input") if "input" in cols else max(tokens("prompt") - cr, 0)
    out = tokens("output")
    cw5, cw1h = tokens("cache_write_5m"), tokens("cache_write_1h")
    if not (inp or out or cr or cw5 or cw1h):
        return None
    model = cell("model")
    if not model:
        raise ValueError("缺少模型名稱")
    return Usage(
        None,
        "csv",
        _when(cell("time")),
        text(cell("project") or project),
        text(model),
        text(cell("session") or session),
        inp,
        out,
        clamp_reasoning(tokens("reasoning"), out),
        cw5,
        cw1h,
        cr,
        tier_name(cell("tier")),
    )


class CsvAdapter(Adapter):
    name = "csv"
    label = "CSV 用量表"
    formats = "CSV（第一列為欄位名稱）"

    def sniff(self, sample: Sample) -> int:
        if sample.kind != "csv":
            return 0
        first = sample.head.splitlines()[:1]
        if not first:
            return 0
        header = next(csv.reader(first), [])
        return 3 if _usable(map_columns(header)) else 0

    def parse(self, path: str) -> FileResult:
        res = FileResult(path, self.name)
        project = os.path.basename(os.path.dirname(os.path.abspath(path))) or UNKNOWN_PROJECT
        session = stem(path)

        def decoded(lines: Iterable[bytes]) -> Iterator[str]:
            for line in lines:
                if line is OVERSIZED:
                    res.bad_lines += 1  # 單行太長，略過
                else:
                    yield line.decode("utf-8-sig", "surrogateescape")

        try:
            with open_lines(path) as lines:
                rows: Iterator[list[str]] = csv.reader(decoded(lines))
                header = next(rows, None)
                cols = map_columns(header or [])
                if not _usable(cols):
                    res.error = "CSV 缺少必要欄位（時間、模型，以及至少一個 token 欄位）"
                    return res
                while True:
                    try:
                        row = next(rows)
                    except StopIteration:
                        break
                    except csv.Error:
                        res.bad_lines += 1  # 例如含有 NUL 字元、欄位過長
                        continue
                    if not any(c.strip() for c in row):
                        continue
                    try:
                        rec = csv_usage(row, cols, project, session)
                    except PARSE_ERRORS:
                        res.bad_lines += 1
                        continue
                    if rec is not None:
                        res.records.append(rec)
        except Exception as e:  # 讀到一半失敗（含 CSV 格式錯誤）：已讀到的部分照算
            guard(res, e)
        return res
