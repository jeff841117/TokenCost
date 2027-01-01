"""輸出格式：終端機表格、JSON、CSV。（HTML 報表在 html_report.py）"""

from __future__ import annotations

import csv
import json
import ntpath
import posixpath
import re
import unicodedata
from collections import Counter
from datetime import UTC, datetime
from typing import IO, Any

from .report import COST_FIELDS, TOKEN_FIELDS, Report, SessionStats, Totals

DIM_LABELS = {
    "date": "日期",
    "month": "月份",
    "project": "專案",
    "model": "模型",
    "source": "來源",
    "session": "Session",
    "tier": "方案",
}
UNPRICED_LABEL = "未定價"
MAX_CELL_WIDTH = 48
# 終端機控制字元（含 ESC）：紀錄裡的名稱不可信任，直接印出來可以清畫面、改標題或偽造內容
CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")
# 試算表會把這些字元開頭的儲存格當成公式執行
FORMULA_START = ("=", "+", "-", "@", "\t", "\r", "\n")
TOP_SESSIONS = 10

# CSV / JSON 共用的欄位名稱（英文，方便其他程式讀取）
DATA_FIELDS = (
    "requests",
    "long_context_requests",
    "unpriced_requests",
    *(f"{k}_tokens" for k in TOKEN_FIELDS),
    *COST_FIELDS,
    "cost_total",
    "cache_hit_rate",
    "cache_savings",
    "cost_without_cache",
)


# ---------------------------------------------------------------- 數字格式


def display_width(s: str) -> int:
    """終端機顯示寬度：全形（中日韓）字元佔 2 格。"""
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in s)


def printable(s: str) -> str:
    """把控制字元換成「�」，名稱裡夾帶的終端機指令才不會生效。"""
    return CONTROL.sub("\ufffd", s)


def format_percent(value: float | None) -> str:
    if value is None:
        return "—"
    return f"{round(value * 100, 1) + 0.0:.1f}%"  # + 0.0：四捨五入後是 0 的負數不顯示負號


def format_money(value: float) -> str:
    return f"{value:,.2f}"


def format_cost(t: Totals) -> str:
    if t.fully_unpriced:
        return UNPRICED_LABEL
    s = format_money(t.cost_total)
    # 有一部分請求沒有費率：金額只含有費率的部分，加 * 提醒
    return s + "*" if t.unpriced_requests else s


def format_savings(t: Totals) -> str:
    return "—" if t.fully_unpriced else format_money(t.cache_savings)


CURRENCY_SYMBOLS = {"USD": "$", "TWD": "NT$"}


def money(value: float, currency: str, digits: int = 2) -> str:
    symbol = CURRENCY_SYMBOLS.get(currency)
    amount = f"{abs(value):,.{digits}f}"
    sign = "-" if round(value, digits) < 0 else ""
    return f"{sign}{symbol}{amount}" if symbol else f"{sign}{amount} {currency}"


def compact(n: float) -> str:
    """1,234 → 1.2K；12,345,678 → 12.3M。"""
    for size, unit in ((1e12, "T"), (1e9, "B"), (1e6, "M"), (1e3, "K")):
        if abs(n) >= size:
            return f"{n / size:.1f}{unit}"
    return f"{n:,.0f}"


def duration(seconds: float) -> str:
    minutes = int(seconds // 60)
    if minutes < 1:
        return f"{seconds:.0f} 秒"
    hours, minutes = divmod(minutes, 60)
    if hours >= 48:
        days, hours = divmod(hours, 24)
        return f"{days} 天" if hours == 0 else f"{days} 天 {hours} 小時"
    if not hours:
        return f"{minutes} 分鐘"
    return f"{hours} 小時" if minutes == 0 else f"{hours} 小時 {minutes} 分"


# ---------------------------------------------------------------- 表格


def _pad(s: str, width: int, right: bool) -> str:
    fill = " " * max(width - display_width(s), 0)
    return fill + s if right else s + fill


def truncate_left(s: str, max_width: int) -> str:
    """太長時保留尾端（路徑最後幾層最有辨識度），前面以「…」代替。"""
    s = printable(s)
    if display_width(s) <= max_width:
        return s
    out = ""
    for ch in reversed(s):
        if display_width(out) + display_width(ch) > max_width - 1:
            break
        out = ch + out
    return "…" + out


def basename(path: str) -> str:
    # 同時處理 Windows（\）與 POSIX（/）路徑，紀錄可能來自不同系統
    name = ntpath.basename(path.rstrip("\\/")) if "\\" in path else posixpath.basename(path.rstrip("/"))
    return name or path


def project_labels(projects: list[str]) -> dict[str, str]:
    """專案在表格裡顯示資料夾名稱；資料夾名稱撞名時改顯示完整路徑。"""
    names = Counter(basename(p) for p in set(projects))
    return {p: (basename(p) if names[basename(p)] == 1 else p) for p in projects}


def num_headers(currency: str) -> list[str]:
    return ["請求數", "長上下文", "輸入", "輸出", "快取寫入", "快取讀取", "命中率", f"費用({currency})", "快取省下"]


def _numbers(t: Totals) -> list[str]:
    return [
        f"{t.requests:,}",
        f"{t.long_context_requests:,}",
        f"{t.input:,}",
        f"{t.output:,}",
        f"{t.cache_write:,}",
        f"{t.cache_read:,}",
        format_percent(t.cache_hit_rate),
        format_cost(t),
        format_savings(t),
    ]


def render_table(report: Report, currency: str = "USD") -> str:
    dims = report.group_by
    if not report.rows:
        return "（指定範圍內沒有任何用量）"
    labels: dict[str, str] = {}
    if "project" in dims:
        i = dims.index("project")
        labels = project_labels([key[i] for key, _ in report.rows])

    header = [DIM_LABELS[d] for d in dims] + num_headers(currency)
    body = []
    for key, totals in report.rows:
        cells = [labels.get(v, v) if d == "project" else v for d, v in zip(dims, key, strict=True)]
        body.append([truncate_left(c, MAX_CELL_WIDTH) for c in cells] + _numbers(totals))
    footer = ["合計"] + [""] * (len(dims) - 1) + _numbers(report.total)

    widths = [max(display_width(r[i]) for r in [header, footer, *body]) for i in range(len(header))]
    right = [False] * len(dims) + [True] * (len(header) - len(dims))
    sep = "  "
    rule = sep.join("-" * w for w in widths)

    def fmt(row: list[str]) -> str:
        return sep.join(_pad(c, w, r) for c, w, r in zip(row, widths, right, strict=True)).rstrip()

    lines = [fmt(header), rule, *(fmt(r) for r in body), rule, fmt(footer)]
    if report.omitted_rows:
        lines.append(f"（另有 {report.omitted_rows:,} 列沒有顯示，合計已包含；用 --limit 調整）")
    return "\n".join(lines)


# ---------------------------------------------------------------- JSON / CSV


def totals_dict(t: Totals) -> dict[str, Any]:
    data: dict[str, Any] = {
        "requests": t.requests,
        "long_context_requests": t.long_context_requests,
        "unpriced_requests": t.unpriced_requests,
    }
    for k in TOKEN_FIELDS:
        data[f"{k}_tokens"] = getattr(t, k)
    for k in COST_FIELDS:
        data[k] = round(getattr(t, k), 6)
    data["cost_total"] = round(t.cost_total, 6)
    rate = t.cache_hit_rate
    data["cache_hit_rate"] = None if rate is None else round(rate, 6)
    data["cache_savings"] = round(t.cache_savings, 6) + 0.0  # + 0.0：把 -0.0 變成 0.0
    data["cost_without_cache"] = round(t.cost_without_cache, 6)
    return data


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).isoformat(timespec="seconds")


def session_dict(s: SessionStats) -> dict[str, Any]:
    return {
        "source": s.source,
        "session": s.session,
        "project": s.project,
        "models": dict(sorted(s.models.items(), key=lambda kv: (-kv[1], kv[0]))),
        "first_at": _iso(s.first_ts),
        "last_at": _iso(s.last_ts),
        "duration_seconds": round(s.duration_seconds, 3),
        **totals_dict(s.totals),
    }


def unknown_tiers_list(tiers: dict[tuple[str, str], int]) -> list[dict[str, Any]]:
    """費率表沒有倍率、以牌價計的方案。"""
    return [{"model": model, "tier": tier, "requests": n} for (model, tier), n in sorted(tiers.items())]


def report_dict(report: Report, meta: dict[str, Any], top_sessions: int = TOP_SESSIONS) -> dict[str, Any]:
    rows = []
    for key, totals in report.rows:
        row: dict[str, Any] = dict(zip(report.group_by, key, strict=True))
        row.update(totals_dict(totals))
        rows.append(row)
    return {
        **meta,
        "group_by": list(report.group_by),
        "rows": rows,
        "omitted_rows": report.omitted_rows,
        "total": totals_dict(report.total),
        "savings_rate": None if report.total.savings_rate is None else round(report.total.savings_rate, 6),
        "unpriced_models": dict(sorted(report.unpriced_models.items())),
        "unknown_tiers": unknown_tiers_list(report.unknown_tiers),
        "top_sessions": [session_dict(s) for s in report.sessions[:top_sessions]],
    }


def render_json(report: Report, meta: dict[str, Any]) -> str:
    return json.dumps(report_dict(report, meta), ensure_ascii=False, indent=2)


def _csv_value(d: dict[str, Any], key: str) -> object:
    value = d[key]
    if value is None:
        return ""
    if key.startswith("cost_") or key in ("cache_savings", "cache_hit_rate"):
        return f"{value:.6f}"
    return value


def csv_text(value: str) -> str:
    """文字欄位以公式字元開頭時前面加單引號，Excel 才不會把紀錄裡的名稱當公式執行。"""
    return f"'{value}" if value.startswith(FORMULA_START) else value


def write_csv(report: Report, fh: IO[str], lineterminator: str = "\r\n") -> None:
    """寫出 CSV：每列一個分組，不含合計列（方便直接加總或匯入其他工具）。"""
    w = csv.writer(fh, lineterminator=lineterminator)
    w.writerow([*report.group_by, *DATA_FIELDS])
    for key, totals in report.rows:
        d = totals_dict(totals)
        w.writerow([*map(csv_text, key), *(_csv_value(d, k) for k in DATA_FIELDS)])
