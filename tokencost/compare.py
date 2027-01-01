"""兩份資料集的橫向比較：終端機表格、Markdown、JSON。（HTML 在 html_compare.py）

用途：同一個任務交給兩個 AI 工具（或兩種設定）各做一次，比較花費、Token、快取效益與燃燒速度。
差額一律是「B − A」，變化百分比是「(B − A) ÷ A」。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .formatters import CURRENCY_SYMBOLS, compact, display_width, duration, format_percent, money, printable
from .metrics import Summary
from .report import Totals

# 指標的種類決定怎麼顯示與怎麼算差異
MONEY, COUNT, TOKENS, RATIO, SECONDS = "money", "count", "tokens", "ratio", "seconds"


@dataclass(frozen=True)
class MetricRow:
    key: str
    label: str
    kind: str
    a: float | None
    b: float | None

    @property
    def diff(self) -> float | None:
        if self.a is None or self.b is None:
            return None
        return self.b - self.a

    @property
    def change(self) -> float | None:
        """(B − A) ÷ A；比例類指標不算（看差幾個百分點），A 為 0 時無法計算。"""
        if self.kind == RATIO or self.a in (None, 0) or self.b is None:
            return None
        assert self.a is not None
        return (self.b - self.a) / abs(self.a)


ROUNDING_NOISE = 1e-9  # 小於這個數字的金額與比例是浮點數相加的誤差，不是真的有值


def _clean(kind: str, value: float | None) -> float | None:
    """把浮點誤差歸零：一加一減剩下的 -7e-19 元當成分母，變化百分比會變成二十位數。"""
    noise = kind in (MONEY, RATIO) and value is not None and abs(value) < ROUNDING_NOISE
    return 0.0 if noise else value


def metric_rows(a: Summary, b: Summary) -> list[MetricRow]:
    def both(label: str, key: str, kind: str, get: Any) -> MetricRow:
        return MetricRow(key, label, kind, _clean(kind, get(a)), _clean(kind, get(b)))

    def t(s: Summary) -> Totals:
        return s.totals

    return [
        both("總費用", "cost_total", MONEY, lambda s: t(s).cost_total),
        both("請求數", "requests", COUNT, lambda s: t(s).requests),
        both("Session 數", "sessions", COUNT, lambda s: s.sessions),
        both("總 Token", "tokens_total", TOKENS, lambda s: t(s).tokens_total),
        both("　輸入", "input_tokens", TOKENS, lambda s: t(s).input),
        both("　輸出", "output_tokens", TOKENS, lambda s: t(s).output),
        both("　快取寫入", "cache_write_tokens", TOKENS, lambda s: t(s).cache_write),
        both("　快取讀取", "cache_read_tokens", TOKENS, lambda s: t(s).cache_read),
        both("快取命中率", "cache_hit_rate", RATIO, lambda s: t(s).cache_hit_rate),
        both("快取節省率", "savings_rate", RATIO, lambda s: t(s).savings_rate),
        both("因快取省下", "cache_savings", MONEY, lambda s: t(s).cache_savings),
        both("實際工作時間", "active_seconds", SECONDS, lambda s: s.active_seconds),
        both("從頭到尾經過", "span_seconds", SECONDS, lambda s: s.span_seconds),
        both("每分鐘燃燒率", "cost_per_minute", MONEY, lambda s: s.cost_per_minute),
        both("每次請求平均", "cost_per_request", MONEY, lambda s: s.cost_per_request),
        both("單筆金額 P50", "p50", MONEY, lambda s: s.distribution.p50),
        both("單筆金額 P90", "p90", MONEY, lambda s: s.distribution.p90),
        both("單筆金額 P99", "p99", MONEY, lambda s: s.distribution.p99),
        both("單筆最高", "max", MONEY, lambda s: s.distribution.max),
        both("前 10% 請求佔費用", "top10_share", RATIO, lambda s: s.distribution.top10_share),
        both("長上下文請求", "long_context_requests", COUNT, lambda s: t(s).long_context_requests),
        both("未定價請求", "unpriced_requests", COUNT, lambda s: t(s).unpriced_requests),
    ]


# ---------------------------------------------------------------- 數值格式


def format_value(kind: str, value: float | None, currency: str) -> str:
    if value is None:
        return "—"
    if kind == MONEY:
        return money(value, currency)
    if kind == RATIO:
        return format_percent(value)
    if kind == SECONDS:
        return duration(value)
    if kind == TOKENS:
        return compact(value)
    return f"{value:,.0f}"


def format_diff(row: MetricRow, currency: str) -> str:
    d = row.diff
    if d is None:
        return "—"
    sign = "+" if d > 0 else "-" if d < 0 else "±"
    if row.kind == RATIO:
        return f"{sign}{abs(d) * 100:.1f} pp"
    if row.kind == MONEY:
        # 不到 1 分錢的差異顯示成「<$0.01」，不要顯示成誤導的「$0.00」
        return sign + ("<" + money(0.01, currency) if 0 < abs(d) < 0.005 else money(abs(d), currency))
    if row.kind == SECONDS:
        return sign + duration(abs(d))
    if row.kind == TOKENS:
        return sign + compact(abs(d))
    return f"{sign}{abs(d):,.0f}"


def format_change(row: MetricRow) -> str:
    c = row.change
    if c is None:
        return "—"
    return f"{'+' if c > 0 else ''}{c * 100:.1f}%"


def headline(a: Summary, b: Summary, currency: str) -> str:
    """一句話結論：B 比 A 貴或便宜多少。"""
    ca, cb = a.totals.cost_total, b.totals.cost_total
    if ca == cb:
        return f"{b.label} 與 {a.label} 的總費用相同（{money(ca, currency)}）。"
    cheaper, pricier = (b, a) if cb < ca else (a, b)
    gap = abs(cb - ca)
    base = max(ca, cb)
    pct = f"，少 {gap / base * 100:.1f}%" if base > 0 else ""
    return (
        f"{cheaper.label} 比 {pricier.label} 便宜 {money(gap, currency)}{pct}"
        f"（{money(cheaper.totals.cost_total, currency)} 對 {money(pricier.totals.cost_total, currency)}）。"
    )


# ---------------------------------------------------------------- 表格


def _grid(header: list[str], rows: list[list[str]], left: set[int]) -> list[str]:
    widths = [max(display_width(r[i]) for r in [header, *rows]) for i in range(len(header))]

    def fmt(r: list[str]) -> str:
        r = [printable(c) for c in r]
        cells = [
            c + " " * (w - display_width(c)) if i in left else " " * (w - display_width(c)) + c
            for i, (c, w) in enumerate(zip(r, widths, strict=True))
        ]
        return "  ".join(cells).rstrip()

    return [fmt(header), "  ".join("-" * w for w in widths), *(fmt(r) for r in rows)]


def model_rows(a: Summary, b: Summary, limit: int = 10) -> list[tuple[str, Totals | None, Totals | None]]:
    """兩邊的模型合在一起，依兩邊總金額排序。"""
    ma, mb = dict(a.by_model), dict(b.by_model)
    names = sorted(
        set(ma) | set(mb), key=lambda m: -((ma[m].cost_total if m in ma else 0) + (mb[m].cost_total if m in mb else 0))
    )
    return [(m, ma.get(m), mb.get(m)) for m in names[:limit]]


def _cost(t: Totals | None, currency: str) -> str:
    if t is None:
        return "—"
    return "未定價" if t.fully_unpriced else money(t.cost_total, currency) + ("*" if t.unpriced_requests else "")


def render_compare_table(a: Summary, b: Summary, currency: str) -> str:
    rows = metric_rows(a, b)
    header = ["指標", f"A：{a.label}", f"B：{b.label}", "差額（B−A）", "變化"]
    body = [
        [
            r.label,
            format_value(r.kind, r.a, currency),
            format_value(r.kind, r.b, currency),
            format_diff(r, currency),
            format_change(r),
        ]
        for r in rows
    ]
    out = [headline(a, b, currency), "", *_grid(header, body, left={0})]

    models = model_rows(a, b)
    if models:
        out += ["", "依模型的費用："]
        out += _grid(
            ["模型", "A", "B"],
            [[m, _cost(ta, currency), _cost(tb, currency)] for m, ta, tb in models],
            left={0},
        )
    out += ["", "單筆請求金額分佈（有費率的請求）："]
    out += _grid(
        ["範圍", "A 請求數", "A 金額", "B 請求數", "B 金額"],
        [
            [label, f"{na:,}", money(sa, currency), f"{nb:,}", money(sb, currency)]
            for (label, na, sa), (_, nb, sb) in zip(a.distribution.buckets, b.distribution.buckets, strict=True)
        ],
        left={0},
    )
    return "\n".join(out)


# ---------------------------------------------------------------- Markdown


def _md_escape(s: str) -> str:
    return printable(s.replace("\n", " ")).replace("\\", "\\\\").replace("|", "\\|")


def md_table(header: list[str], rows: list[list[str]], right: set[int]) -> list[str]:
    align = ["---:" if i in right else "---" for i in range(len(header))]
    return [
        "| " + " | ".join(_md_escape(h) for h in header) + " |",
        "| " + " | ".join(align) + " |",
        *("| " + " | ".join(_md_escape(c) for c in r) + " |" for r in rows),
    ]


def render_compare_markdown(a: Summary, b: Summary, currency: str, note: str = "") -> str:
    rows = metric_rows(a, b)
    out = [f"## TokenCost 比較：{_md_escape(a.label)} vs {_md_escape(b.label)}", "", headline(a, b, currency), ""]
    out += md_table(
        ["指標", f"A：{a.label}", f"B：{b.label}", "差額（B−A）", "變化"],
        [
            [
                r.label.strip("　"),
                format_value(r.kind, r.a, currency),
                format_value(r.kind, r.b, currency),
                format_diff(r, currency),
                format_change(r),
            ]
            for r in rows
        ],
        right={1, 2, 3, 4},
    )
    models = model_rows(a, b)
    if models:
        out += ["", "### 依模型的費用", ""]
        out += md_table(
            ["模型", "A", "B"], [[m, _cost(ta, currency), _cost(tb, currency)] for m, ta, tb in models], {1, 2}
        )
    out += ["", "### 單筆請求金額分佈", ""]
    out += md_table(
        ["範圍", "A 請求數", "A 金額", "B 請求數", "B 金額"],
        [
            [label, f"{na:,}", money(sa, currency), f"{nb:,}", money(sb, currency)]
            for (label, na, sa), (_, nb, sb) in zip(a.distribution.buckets, b.distribution.buckets, strict=True)
        ],
        right={1, 2, 3, 4},
    )
    for side, s in (("A", a), ("B", b)):
        if s.top_sessions:
            out += ["", f"### {side} 最花錢的 Session（{_md_escape(s.label)}）", ""]
            out += md_table(
                ["Session", "專案", "請求", "費用"],
                [[sid, proj, f"{t.requests:,}", _cost(t, currency)] for sid, proj, t in s.top_sessions],
                right={2, 3},
            )
    if note:
        out += ["", f"> {note}"]
    return "\n".join(out) + "\n"


# ---------------------------------------------------------------- JSON


def summary_dict(s: Summary) -> dict[str, Any]:
    from .formatters import totals_dict, unknown_tiers_list

    d = s.distribution
    return {
        "label": s.label,
        "totals": totals_dict(s.totals),
        "sessions": s.sessions,
        "first_ts": s.first_ts,
        "last_ts": s.last_ts,
        "active_seconds": round(s.active_seconds, 3),
        "span_seconds": round(s.span_seconds, 3),
        "cost_per_minute": None if s.cost_per_minute is None else round(s.cost_per_minute, 6),
        "cost_per_request": None if s.cost_per_request is None else round(s.cost_per_request, 6),
        "distribution": {
            "priced_requests": d.count,
            "p50": round(d.p50, 6),
            "p90": round(d.p90, 6),
            "p99": round(d.p99, 6),
            "max": round(d.max, 6),
            "top10_share": None if d.top10_share is None else round(d.top10_share, 6),
            "buckets": [{"range": r, "requests": n, "cost": round(c, 6)} for r, n, c in d.buckets],
        },
        "by_model": [{"model": m, **totals_dict(t)} for m, t in s.by_model],
        "top_sessions": [{"session": sid, "project": p, **totals_dict(t)} for sid, p, t in s.top_sessions],
        "unpriced_models": dict(sorted(s.unpriced_models.items())),
        "unknown_tiers": unknown_tiers_list(s.unknown_tiers),
    }


def compare_dict(a: Summary, b: Summary, meta: dict[str, Any]) -> dict[str, Any]:
    currency = str(meta.get("currency", "USD"))
    return {
        **meta,
        "headline": headline(a, b, currency),
        "a": summary_dict(a),
        "b": summary_dict(b),
        "metrics": [
            {
                "key": r.key,
                "label": r.label.strip("　"),
                "kind": r.kind,
                "a": r.a,
                "b": r.b,
                "diff": r.diff,
                "change": None if r.change is None else round(r.change, 6),
            }
            for r in metric_rows(a, b)
        ],
    }


def currency_symbol(currency: str) -> str:
    return CURRENCY_SYMBOLS.get(currency, "")
