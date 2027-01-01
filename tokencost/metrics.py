"""比較與監控共用的指標：每筆請求的金額、實際工作時間、燃燒率、高消耗分佈、累積費用曲線。"""

from __future__ import annotations

import math
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from itertools import pairwise

from .rates import RateTable
from .report import Filters, Totals, build_report, iter_filtered
from .usage import Usage

DEFAULT_IDLE_GAP = 300.0  # 兩筆請求相隔超過 5 分鐘就當作停下來了，不算進實際工作時間
# 單筆請求金額的分組上限（以顯示幣別計）：最後一組是「以上」
COST_BUCKETS = (0.01, 0.1, 1.0, 10.0)


def request_cost(rates: RateTable, u: Usage) -> float | None:
    """單筆請求的金額（費率表幣別）；沒有費率時回傳 None。"""
    priced, _ = rates.price(
        u.model, u.input, u.output, u.reasoning, u.cache_write_5m, u.cache_write_1h, u.cache_read, u.ts, u.tier
    )
    return None if priced is None else sum(priced[:6])


def active_seconds(timestamps: Iterable[float], idle_gap: float = DEFAULT_IDLE_GAP) -> float:
    """實際工作時間：依時間排序後，把相鄰請求的間隔加總，超過 idle_gap 的停頓不算。

    多個 session 同時進行時，時間點合在一起算，同一段時間不會重複計算。
    """
    ordered = sorted(timestamps)
    return sum(b - a for a, b in pairwise(ordered) if b - a <= idle_gap)


def percentile(sorted_values: Sequence[float], q: float) -> float:
    """線性內插的百分位數（q 介於 0 與 1）。空序列回傳 0。"""
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return sorted_values[0]
    pos = (len(sorted_values) - 1) * q
    lo, hi = math.floor(pos), math.ceil(pos)
    return sorted_values[lo] + (sorted_values[hi] - sorted_values[lo]) * (pos - lo)


@dataclass
class Distribution:
    """單筆請求金額的分佈（有費率的請求）。"""

    count: int = 0
    p50: float = 0.0
    p90: float = 0.0
    p99: float = 0.0
    max: float = 0.0
    top10_share: float | None = None  # 最貴的 10% 請求佔總金額的比例
    buckets: list[tuple[str, int, float]] = field(default_factory=list)  # (範圍, 請求數, 金額)


def distribution(costs: Sequence[float], bucket_labels: Sequence[str] | None = None) -> Distribution:
    values = sorted(costs)
    labels = list(bucket_labels or default_bucket_labels())
    counts = [0] * (len(COST_BUCKETS) + 1)
    sums = [0.0] * (len(COST_BUCKETS) + 1)
    for v in values:
        i = next((k for k, edge in enumerate(COST_BUCKETS) if v < edge), len(COST_BUCKETS))
        counts[i] += 1
        sums[i] += v
    total = sum(values)
    top_n = max(1, math.ceil(len(values) * 0.1)) if values else 0
    return Distribution(
        count=len(values),
        p50=percentile(values, 0.5),
        p90=percentile(values, 0.9),
        p99=percentile(values, 0.99),
        max=values[-1] if values else 0.0,
        top10_share=(sum(values[-top_n:]) / total) if total > 0 else None,
        buckets=list(zip(labels, counts, sums, strict=True)),
    )


def default_bucket_labels(symbol: str = "") -> list[str]:
    edges = [f"{symbol}{e:g}" for e in COST_BUCKETS]
    return [f"< {edges[0]}", *(f"{a}–{b}" for a, b in pairwise(edges)), f"≥ {edges[-1]}"]


@dataclass
class Summary:
    """一份資料集（一個資料夾、一組紀錄）的整體指標。"""

    label: str
    totals: Totals
    sessions: int
    first_ts: float | None
    last_ts: float | None
    active_seconds: float
    distribution: Distribution
    by_model: list[tuple[str, Totals]]
    top_sessions: list[tuple[str, str, Totals]]  # (session, 專案, 小計)，依金額排序
    unpriced_models: dict[str, int]
    unknown_tiers: dict[tuple[str, str], int]
    curve: list[tuple[float, float]]  # (從第一筆請求起經過的分鐘數, 累積金額)

    @property
    def span_seconds(self) -> float:
        if self.first_ts is None or self.last_ts is None:
            return 0.0
        return self.last_ts - self.first_ts

    @property
    def cost_per_minute(self) -> float | None:
        """平均每分鐘燃燒率：總金額 ÷ 實際工作分鐘數。"""
        minutes = self.active_seconds / 60
        return self.totals.cost_total / minutes if minutes > 0 else None

    @property
    def cost_per_request(self) -> float | None:
        return self.totals.cost_total / self.totals.requests if self.totals.requests else None


def summarize(
    usages: Iterable[Usage],
    rates: RateTable,
    *,
    label: str,
    filters: Filters | None = None,
    utc_offset: timedelta = timedelta(hours=8),
    currency_factor: float = 1.0,
    idle_gap: float = DEFAULT_IDLE_GAP,
    bucket_symbol: str = "",
    top_sessions: int = 5,
) -> Summary:
    data = [u for u, _ in iter_filtered(usages, filters, utc_offset)]
    report = build_report(data, rates, ("model",), sort="cost", currency_factor=currency_factor)
    timed: list[tuple[float, float]] = []
    costs: list[float] = []
    for u in data:
        c = request_cost(rates, u)
        value = 0.0 if c is None else c * currency_factor
        timed.append((u.ts, value))
        if c is not None:
            costs.append(value)
    timed.sort()
    curve: list[tuple[float, float]] = []
    running = 0.0
    start = timed[0][0] if timed else 0.0
    for ts, value in timed:
        running += value
        curve.append(((ts - start) / 60, running))
    return Summary(
        label=label,
        totals=report.total,
        sessions=len(report.sessions),
        first_ts=report.first_ts,
        last_ts=report.last_ts,
        active_seconds=active_seconds((ts for ts, _ in timed), idle_gap),
        distribution=distribution(costs, default_bucket_labels(bucket_symbol)),
        by_model=[(k[0], t) for k, t in report.rows],
        top_sessions=[(s.session, s.project, s.totals) for s in report.sessions[:top_sessions]],
        unpriced_models=dict(report.unpriced_models),
        unknown_tiers=dict(report.unknown_tiers),
        curve=curve,
    )


def sample_curve(curve: Sequence[tuple[float, float]], xs: Sequence[float]) -> list[float]:
    """累積曲線在指定時間點的值（階梯函數：取該時間點以前最後一筆的累積金額）。"""
    out: list[float] = []
    i = 0
    value = 0.0
    for x in xs:
        while i < len(curve) and curve[i][0] <= x:
            value = curve[i][1]
            i += 1
        out.append(value)
    return out
