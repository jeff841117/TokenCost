"""彙總：套費率、篩選、時區切日、分組、排序、幣別換算、快取指標、session 統計。"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field, fields
from datetime import date, timedelta
from typing import cast

from .rates import Priced, RateTable
from .usage import STANDARD, Usage

DIMENSIONS = ("date", "month", "project", "model", "source", "session", "tier")
DEFAULT_GROUP_BY = ("date", "project", "model")
SORT_KEYS = ("key", "cost", "tokens", "requests")
TOKEN_FIELDS = ("input", "output", "reasoning", "cache_write_5m", "cache_write_1h", "cache_read")
COST_FIELDS = (
    "cost_input",
    "cost_output",
    "cost_reasoning",
    "cost_cache_write_5m",
    "cost_cache_write_1h",
    "cost_cache_read",
)
MONEY_FIELDS = (*COST_FIELDS, "cache_savings")
_EPOCH = date(1970, 1, 1)
_DAY = 86_400
# Usage 裡各分組欄位的位置；date、month 另外算
_FIELD_INDEX = {
    "project": Usage._fields.index("project"),
    "model": Usage._fields.index("model"),
    "source": Usage._fields.index("source"),
    "session": Usage._fields.index("session"),
    "tier": Usage._fields.index("tier"),
}


@dataclass
class Totals:
    requests: int = 0
    long_context_requests: int = 0
    unpriced_requests: int = 0
    input: int = 0
    output: int = 0  # 含推理
    reasoning: int = 0
    cache_write_5m: int = 0
    cache_write_1h: int = 0
    cache_read: int = 0
    cost_input: float = 0.0
    cost_output: float = 0.0  # 不含推理
    cost_reasoning: float = 0.0
    cost_cache_write_5m: float = 0.0
    cost_cache_write_1h: float = 0.0
    cost_cache_read: float = 0.0
    cache_savings: float = 0.0  # 因快取省下的金額（有費率的請求才算）

    @property
    def cost_total(self) -> float:
        return (
            self.cost_input
            + self.cost_output
            + self.cost_reasoning
            + self.cost_cache_write_5m
            + self.cost_cache_write_1h
            + self.cost_cache_read
        )

    @property
    def cache_write(self) -> int:
        return self.cache_write_5m + self.cache_write_1h

    @property
    def prompt_tokens(self) -> int:
        """送進模型的全部輸入：輸入 + 快取寫入 + 快取讀取。"""
        return self.input + self.cache_write_5m + self.cache_write_1h + self.cache_read

    @property
    def tokens_total(self) -> int:
        return self.prompt_tokens + self.output

    @property
    def cache_hit_rate(self) -> float | None:
        """快取命中率：快取讀取 ÷ 全部輸入。沒有輸入時為 None。"""
        prompt = self.prompt_tokens
        return self.cache_read / prompt if prompt else None

    @property
    def cost_without_cache(self) -> float:
        """如果完全不用快取（快取讀寫都當一般輸入計價）要花的錢。"""
        return self.cost_total + self.cache_savings

    @property
    def savings_rate(self) -> float | None:
        """快取節省率：省下的金額 ÷ 不用快取時的金額。"""
        base = self.cost_without_cache
        return self.cache_savings / base if base > 0 else None

    @property
    def fully_unpriced(self) -> bool:
        return self.requests > 0 and self.unpriced_requests == self.requests

    def add(self, u: Usage, priced: Priced | None, is_long: bool) -> None:
        self.requests += 1
        self.input += u.input
        self.output += u.output
        self.reasoning += u.reasoning
        self.cache_write_5m += u.cache_write_5m
        self.cache_write_1h += u.cache_write_1h
        self.cache_read += u.cache_read
        if is_long:
            self.long_context_requests += 1
        if priced is None:
            self.unpriced_requests += 1
        else:
            self.cost_input += priced[0]
            self.cost_output += priced[1]
            self.cost_reasoning += priced[2]
            self.cost_cache_write_5m += priced[3]
            self.cost_cache_write_1h += priced[4]
            self.cost_cache_read += priced[5]
            self.cache_savings += priced[6]

    def merge(self, other: Totals) -> None:
        """把另一個小計加進來（例如把排名後面的項目合併成「其他」）。"""
        for name in TOTALS_FIELDS:
            setattr(self, name, getattr(self, name) + getattr(other, name))

    def scale(self, factor: float) -> None:
        """金額乘上匯率（換幣別）。"""
        if factor != 1:
            for name in MONEY_FIELDS:
                setattr(self, name, getattr(self, name) * factor)


@dataclass
class SessionStats:
    source: str
    session: str
    project: str
    first_ts: float
    last_ts: float
    models: dict[str, int] = field(default_factory=dict)  # 模型 → 請求數
    totals: Totals = field(default_factory=Totals)

    @property
    def duration_seconds(self) -> float:
        return self.last_ts - self.first_ts

    @property
    def main_model(self) -> str:
        return max(self.models.items(), key=lambda kv: (kv[1], kv[0]))[0] if self.models else ""


@dataclass(frozen=True)
class Filters:
    since: date | None = None  # 含當天
    until: date | None = None  # 含當天
    project: str | None = None  # 路徑包含這段文字（不分大小寫）
    model: str | None = None  # 模型名稱包含這段文字（不分大小寫）
    source: str | None = None  # 只算這個來源（解析器名稱）


@dataclass
class Report:
    group_by: tuple[str, ...]
    rows: list[tuple[tuple[str, ...], Totals]] = field(default_factory=list)
    total: Totals = field(default_factory=Totals)
    omitted_rows: int = 0  # 被 --limit 截掉的列數（總計仍包含它們）
    unpriced_models: dict[str, int] = field(default_factory=dict)
    # (模型, 方案) → 請求數：費率表沒有寫這個方案的倍率，以牌價計
    unknown_tiers: dict[tuple[str, str], int] = field(default_factory=dict)
    sessions: list[SessionStats] = field(default_factory=list)  # 依金額由高到低
    first_ts: float | None = None
    last_ts: float | None = None


class LocalDates:
    """UTC epoch 秒 → 指定時差的當地日期字串。同一天只算一次。"""

    def __init__(self, utc_offset: timedelta) -> None:
        self.offset = utc_offset.total_seconds()
        self._cache: dict[int, str] = {}

    def __call__(self, ts: float) -> str:
        day = int((ts + self.offset) // _DAY)
        s = self._cache.get(day)
        if s is None:
            s = self._cache[day] = (_EPOCH + timedelta(days=day)).isoformat()
        return s


def iter_filtered(
    usages: Iterable[Usage], filters: Filters | None, utc_offset: timedelta
) -> Iterator[tuple[Usage, str]]:
    """套用篩選條件，逐筆回傳（用量, 當地日期）。報表、比較、稽核、監控共用同一套規則。"""
    f = filters or Filters()
    since = f.since.isoformat() if f.since else None
    until = f.until.isoformat() if f.until else None
    project_q = f.project.lower() if f.project else None
    model_q = f.model.lower() if f.model else None
    source_q = f.source
    local_date = LocalDates(utc_offset)
    for u in usages:
        day = local_date(u.ts)
        if (since and day < since) or (until and day > until):
            continue
        if project_q and project_q not in u.project.lower():
            continue
        if model_q and model_q not in u.model.lower():
            continue
        if source_q and u.source != source_q:
            continue
        yield u, day


def _sort_rows(rows: list[tuple[tuple[str, ...], Totals]], sort: str) -> None:
    if sort == "cost":
        rows.sort(key=lambda r: (-r[1].cost_total, r[0]))
    elif sort == "tokens":
        rows.sort(key=lambda r: (-r[1].tokens_total, r[0]))
    elif sort == "requests":
        rows.sort(key=lambda r: (-r[1].requests, r[0]))
    else:
        rows.sort(key=lambda r: r[0])


def build_report(
    usages: Iterable[Usage],
    rates: RateTable,
    group_by: tuple[str, ...] = DEFAULT_GROUP_BY,
    *,
    filters: Filters | None = None,
    utc_offset: timedelta = timedelta(hours=8),
    sort: str = "key",
    limit: int | None = None,
    currency_factor: float = 1.0,
) -> Report:
    bad = [d for d in group_by if d not in DIMENSIONS]
    if bad or not group_by:
        raise ValueError(f"不支援的分組欄位：{bad}")
    if sort not in SORT_KEYS:
        raise ValueError(f"不支援的排序方式：{sort}")
    # 每個分組欄位怎麼取值：-1 日期、-2 月份，其餘是 Usage 裡的位置
    index = [-1 if d == "date" else -2 if d == "month" else _FIELD_INDEX[d] for d in group_by]
    price = rates.price

    report = Report(group_by=tuple(group_by))
    groups: dict[tuple[str, ...], Totals] = {}
    sessions: dict[tuple[str, str], SessionStats] = {}
    total = report.total
    unpriced = report.unpriced_models
    first_ts: float | None = None
    last_ts: float | None = None
    for u, day in iter_filtered(usages, filters, utc_offset):
        key = cast(tuple[str, ...], tuple([day if i == -1 else day[:7] if i == -2 else u[i] for i in index]))
        row = groups.get(key)
        if row is None:
            row = groups[key] = Totals()
        priced, is_long = price(
            u.model, u.input, u.output, u.reasoning, u.cache_write_5m, u.cache_write_1h, u.cache_read, u.ts, u.tier
        )
        row.add(u, priced, is_long)
        total.add(u, priced, is_long)
        if priced is None:
            unpriced[u.model] = unpriced.get(u.model, 0) + 1
        elif u.tier != STANDARD:
            for part in rates.unknown_tiers(u.model, u.tier, u.ts):
                report.unknown_tiers[u.model, part] = report.unknown_tiers.get((u.model, part), 0) + 1

        skey = (u.source, u.session)
        stats = sessions.get(skey)
        if stats is None:
            stats = sessions[skey] = SessionStats(u.source, u.session, u.project, u.ts, u.ts)
        elif u.ts < stats.first_ts:
            stats.first_ts = u.ts
        elif u.ts > stats.last_ts:
            stats.last_ts = u.ts
        stats.models[u.model] = stats.models.get(u.model, 0) + 1
        stats.totals.add(u, priced, is_long)
        if first_ts is None or u.ts < first_ts:
            first_ts = u.ts
        if last_ts is None or u.ts > last_ts:
            last_ts = u.ts

    rows = list(groups.items())
    _sort_rows(rows, sort)
    if limit is not None and len(rows) > limit:
        report.omitted_rows = len(rows) - limit
        rows = rows[:limit]
    report.rows = rows
    report.sessions = sorted(sessions.values(), key=lambda s: (-s.totals.cost_total, -s.totals.tokens_total, s.session))
    report.first_ts, report.last_ts = first_ts, last_ts
    if currency_factor != 1:
        for _, t in groups.items():
            t.scale(currency_factor)
        total.scale(currency_factor)
        for s in sessions.values():
            s.totals.scale(currency_factor)
    return report


TOTALS_FIELDS = tuple(f.name for f in fields(Totals))
