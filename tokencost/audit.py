"""Token 浪費與異常診斷：找出常見的額度殺手，估算浪費的金額並給出建議。

三類問題（都在同一個 session 裡、依時間順序判斷）：

1. **快取失效**（cache_break）：上一回合已經快取了大量內容，這一回合的快取讀取卻掉到預期的一半以下
   （或歸零），而送出的內容並沒有變短——等於整段脈絡重新以一般輸入（或快取寫入）計價。
   內容變短（例如壓縮、清除對話）造成的下降不算。
   浪費 ＝ 這次請求的實際金額 − 假設那些 token 都命中快取時的金額。
2. **Context 膨脹**（context_bloat）：單次請求的輸入（含快取）超過門檻（預設 10 萬）。
   浪費 ＝ 實際金額 − 把輸入壓在門檻以內時的金額（含長上下文加價）。依 session 彙總成一件。
3. **疑似死循環**（loop）：
   - 連續好幾次請求的輸出 token 數完全相同（預設 3 次以上、輸出至少 20 token：模型一再給出同樣的回覆，
     例如重試同一個失敗的指令）；或
   - 短時間內大量請求（預設 60 秒內 15 次以上）而平均輸出很少（預設 150 token 以下）。
   相鄰的可疑請求合併成一段；浪費 ＝ 這一段除了第一次以外所有請求的金額（上限估計）。

同一次請求被不同規則抓到時，合計的浪費只算一次，而且不超過那次請求本身的金額。
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone
from itertools import pairwise
from typing import Any

from .compare import md_table
from .formatters import basename, compact, display_width, duration, money, printable, truncate_left, unknown_tiers_list
from .metrics import request_cost
from .rates import RateTable
from .report import Filters, iter_filtered
from .usage import STANDARD, Usage

OPENAI_MODEL = re.compile(r"(?:(?:openrouter/)?openai/|azure/)?(?:gpt|chatgpt|codex|o\d)")
CACHE_BREAK, CONTEXT_BLOAT, LOOP = "cache_break", "context_bloat", "loop"
KINDS = (CACHE_BREAK, CONTEXT_BLOAT, LOOP)
KIND_LABELS = {CACHE_BREAK: "快取失效", CONTEXT_BLOAT: "Context 膨脹", LOOP: "疑似死循環"}
ADVICE = {
    CACHE_BREAK: [
        "閒置超過快取有效時間（通常 5 分鐘）就會整段重算：要長時間停頓的工作，改用較長的快取有效時間（例如 1 小時），"
        "或回來時先壓縮對話。",
        "不要在對話中途修改系統提示、工具清單或前面的內容；前面任何一處變動，後面的快取都會失效。",
        "切換模型也會讓快取從頭來過；盡量在同一個 session 固定使用一個模型。",
    ],
    CONTEXT_BLOAT: [
        "脈絡過長時用壓縮（例如 /compact）或開新的 session，只帶需要的摘要過去。",
        "避免把整個檔案、冗長的指令輸出或紀錄留在對話裡；只貼需要的片段。",
        "大量閱讀或搜尋交給子代理，只把結論帶回主對話。",
        "超過長上下文門檻的請求會整筆加價；把單次輸入控制在門檻以內最划算。",
    ],
    LOOP: [
        "檢查是否在重複同一個失敗的指令或測試：同樣的輸入得到同樣的輸出，再試也不會不同。",
        "為代理設定最大回合數或預算上限，卡住時讓它停下來回報，而不是一直重試。",
        "短時間大量低產出的請求，通常是在反覆讀檔或搜尋；給更明確的指示或先提供需要的資訊。",
    ],
}


@dataclass(frozen=True)
class AuditConfig:
    context_threshold: int = 100_000  # Context 膨脹：單次輸入（含快取）超過多少 token
    cache_min_tokens: int = 20_000  # 快取失效：上一回合的快取至少要有多少才判斷
    cache_drop_ratio: float = 0.5  # 快取失效：快取讀取低於預期的多少比例
    # 死循環的預設值以實際使用紀錄校準（請求間隔中位數約 10 秒、輸出中位數約 420 token）：
    # 一般的工具呼叫本來就密集而且輸出很短，門檻太鬆會把正常工作當成死循環
    loop_window: float = 60.0  # 死循環：多少秒內
    loop_min_requests: int = 15  # 死循環：至少幾次請求（平均每 4 秒一次以上）
    loop_max_output: int = 150  # 死循環：平均輸出不超過多少 token 才算「低產出」
    repeat_min: int = 3  # 死循環：輸出完全相同的請求連續幾次
    repeat_min_output: int = 20  # 死循環：輸出至少多少 token 才比較（太短的輸出本來就容易一樣）


@dataclass
class Finding:
    kind: str
    source: str
    session: str
    project: str
    model: str
    start_ts: float
    end_ts: float
    requests: int
    cost: float  # 涉及請求的金額（顯示幣別）
    waste: float  # 估算浪費（顯示幣別）
    detail: str
    data: dict[str, Any] = field(default_factory=dict)


@dataclass
class AuditResult:
    config: AuditConfig
    requests: int = 0
    sessions: int = 0
    cost_total: float = 0.0
    unpriced_requests: int = 0
    unpriced_models: dict[str, int] = field(default_factory=dict)
    unknown_tiers: dict[tuple[str, str], int] = field(default_factory=dict)
    first_ts: float | None = None
    last_ts: float | None = None
    findings: list[Finding] = field(default_factory=list)
    waste_total: float = 0.0  # 同一次請求只算一次

    def of(self, kind: str) -> list[Finding]:
        return [f for f in self.findings if f.kind == kind]

    def kind_summary(self) -> list[tuple[str, int, int, float]]:
        """(類型, 件數, 涉及請求數, 估算浪費)"""
        out = []
        for kind in KINDS:
            items = self.of(kind)
            out.append((kind, len(items), sum(f.requests for f in items), sum(f.waste for f in items)))
        return out


# ---------------------------------------------------------------- 估算用的反事實請求


def _shift_to_cache_read(u: Usage, n: int) -> Usage:
    """假設其中 n 個 token 命中了快取：先從快取寫入扣，再從一般輸入扣，加到快取讀取。"""
    cw5 = min(u.cache_write_5m, n)
    cw1h = min(u.cache_write_1h, n - cw5)
    inp = min(u.input, n - cw5 - cw1h)
    return u._replace(
        cache_write_5m=u.cache_write_5m - cw5,
        cache_write_1h=u.cache_write_1h - cw1h,
        input=u.input - inp,
        cache_read=u.cache_read + cw5 + cw1h + inp,
    )


def _cap_input(u: Usage, limit: int) -> Usage:
    """假設單次輸入壓在 limit 以內：輸入、快取寫入、快取讀取等比例縮小，輸出不變。"""
    total = u.total_input
    if total <= limit:
        return u
    f = limit / total
    return u._replace(
        input=int(u.input * f),
        cache_write_5m=int(u.cache_write_5m * f),
        cache_write_1h=int(u.cache_write_1h * f),
        cache_read=int(u.cache_read * f),
    )


# ---------------------------------------------------------------- 偵測


class _Pricer:
    def __init__(self, rates: RateTable, factor: float) -> None:
        self.rates, self.factor = rates, factor

    def cost(self, u: Usage) -> float | None:
        c = request_cost(self.rates, u)
        return None if c is None else c * self.factor

    def waste(self, actual: Usage, better: Usage) -> float:
        a, b = self.cost(actual), self.cost(better)
        return max(a - b, 0.0) if a is not None and b is not None else 0.0


def _cache_breaks(items: list[Usage], cfg: AuditConfig, pricer: _Pricer) -> list[tuple[int, Finding]]:
    found = []
    # 顧問模型、自動壓縮這類附帶用量和主要的回應同時發生、沒有命中快取，拿來和前一回合比會誤報
    turns = [(i, u) for i, u in enumerate(items) if not u.is_extra]
    for (_, prev), (i, cur) in pairwise(turns):
        expected = prev.cache_read + prev.cache_write_5m + prev.cache_write_1h
        if expected < cfg.cache_min_tokens or cur.cache_read > expected * cfg.cache_drop_ratio:
            continue
        if cur.total_input < expected * 0.7:
            continue  # 內容變短（壓縮、清除）造成的下降，不是快取問題
        recovered = min(cur.input + cur.cache_write_5m + cur.cache_write_1h, expected - cur.cache_read)
        if recovered <= 0:
            continue
        gap = cur.ts - prev.ts
        # OpenAI 的快取約保留 30 分鐘或 12 小時；Claude 是 5 分鐘或 1 小時
        openai = prev.source == "codex" or OPENAI_MODEL.match(prev.model) is not None
        ttl = (43200 if openai else 3600) if prev.cache_write_1h > 0 else (1800 if openai else 300)
        if gap > ttl:
            reason = f"閒置 {duration(gap)}，超過快取有效時間 {duration(ttl)}"
        else:
            reason = "快取被重建（前面的內容、系統提示、工具或模型有變動）"
        cost = pricer.cost(cur)
        found.append(
            (
                i,
                Finding(
                    CACHE_BREAK,
                    cur.source,
                    cur.session,
                    cur.project,
                    cur.model,
                    cur.ts,
                    cur.ts,
                    1,
                    cost or 0.0,
                    pricer.waste(cur, _shift_to_cache_read(cur, recovered)),
                    reason,
                    {
                        "previous_cache_tokens": expected,
                        "cache_read_tokens": cur.cache_read,
                        "rebuilt_tokens": recovered,
                        "gap_seconds": round(gap, 3),
                        "priced": cost is not None,
                    },
                ),
            )
        )
    return found


def _context_bloat(items: list[Usage], cfg: AuditConfig, pricer: _Pricer) -> tuple[Finding | None, dict[int, float]]:
    over = [(i, u) for i, u in enumerate(items) if u.total_input > cfg.context_threshold]
    if not over:
        return None, {}
    wastes = {i: pricer.waste(u, _cap_input(u, cfg.context_threshold)) for i, u in over}
    peak = max(u.total_input for _, u in over)
    avg = sum(u.total_input for _, u in over) / len(over)
    models: dict[str, int] = defaultdict(int)
    for _, u in over:
        models[u.model] += 1
    first, last = over[0][1], over[-1][1]
    finding = Finding(
        CONTEXT_BLOAT,
        first.source,
        first.session,
        first.project,
        max(models.items(), key=lambda kv: kv[1])[0],
        first.ts,
        last.ts,
        len(over),
        sum(pricer.cost(u) or 0.0 for _, u in over),
        sum(wastes.values()),
        f"{len(over):,} 次請求的輸入超過 {cfg.context_threshold:,}（最高 {compact(peak)}，平均 {compact(avg)}）",
        {"peak_input_tokens": peak, "average_input_tokens": round(avg), "threshold": cfg.context_threshold},
    )
    return finding, wastes


def _loops(items: list[Usage], cfg: AuditConfig, pricer: _Pricer) -> tuple[list[Finding], dict[int, float]]:
    n = len(items)
    repeat = [False] * n
    rapid = [False] * n
    # 連續幾乎相同的請求
    run_start = 0
    for i in range(1, n + 1):
        same = i < n and items[i].output == items[i - 1].output and items[i].output >= cfg.repeat_min_output
        if not same:
            if i - run_start >= cfg.repeat_min:
                for k in range(run_start, i):
                    repeat[k] = True
            run_start = i
    # 短時間大量、低產出
    prefix = [0]
    for u in items:
        prefix.append(prefix[-1] + u.output)
    j = 0
    for i in range(n):
        j = max(j, i)
        while j < n and items[j].ts - items[i].ts <= cfg.loop_window:
            j += 1
        count = j - i
        if count >= cfg.loop_min_requests and (prefix[j] - prefix[i]) / count <= cfg.loop_max_output:
            for k in range(i, j):
                rapid[k] = True

    findings: list[Finding] = []
    wastes: dict[int, float] = {}
    i = 0
    while i < n:
        if not (repeat[i] or rapid[i]):
            i += 1
            continue
        k = i
        while k < n and (repeat[k] or rapid[k]):
            k += 1
        seg = items[i:k]
        costs = [pricer.cost(u) for u in seg]
        for offset, c in enumerate(costs[1:], start=1):
            wastes[i + offset] = c or 0.0
        reasons = []
        if any(repeat[i:k]):
            reasons.append("連續好幾次輸出完全相同")
        if any(rapid[i:k]):
            span = seg[-1].ts - seg[0].ts
            avg_out = sum(u.output for u in seg) / len(seg)
            reasons.append(f"{len(seg)} 次請求集中在 {duration(span)}內、平均輸出 {avg_out:,.0f} token")
        models: dict[str, int] = defaultdict(int)
        for u in seg:
            models[u.model] += 1
        findings.append(
            Finding(
                LOOP,
                seg[0].source,
                seg[0].session,
                seg[0].project,
                max(models.items(), key=lambda kv: kv[1])[0],
                seg[0].ts,
                seg[-1].ts,
                len(seg),
                sum(c or 0.0 for c in costs),
                sum(c or 0.0 for c in costs[1:]),
                "；".join(reasons),
                {
                    "repeated": any(repeat[i:k]),
                    "rapid_low_output": any(rapid[i:k]),
                    "output_tokens": sum(u.output for u in seg),
                },
            )
        )
        i = k
    return findings, wastes


def audit(
    usages: list[Usage],
    rates: RateTable,
    *,
    filters: Filters | None = None,
    utc_offset: timedelta = timedelta(hours=8),
    currency_factor: float = 1.0,
    config: AuditConfig | None = None,
) -> AuditResult:
    cfg = config or AuditConfig()
    pricer = _Pricer(rates, currency_factor)
    result = AuditResult(cfg)
    sessions: dict[tuple[str, str], list[Usage]] = defaultdict(list)
    for u, _ in iter_filtered(usages, filters, utc_offset):
        sessions[(u.source, u.session)].append(u)
        result.requests += 1
        cost = pricer.cost(u)
        if cost is None:
            result.unpriced_requests += 1
            result.unpriced_models[u.model] = result.unpriced_models.get(u.model, 0) + 1
        else:
            result.cost_total += cost
            if u.tier != STANDARD:
                for part in rates.unknown_tiers(u.model, u.tier, u.ts):
                    result.unknown_tiers[u.model, part] = result.unknown_tiers.get((u.model, part), 0) + 1
        result.first_ts = u.ts if result.first_ts is None else min(result.first_ts, u.ts)
        result.last_ts = u.ts if result.last_ts is None else max(result.last_ts, u.ts)
    result.sessions = len(sessions)

    for items in sessions.values():
        items.sort(key=lambda u: u.ts)
        per_request: dict[int, float] = defaultdict(float)
        for i, finding in _cache_breaks(items, cfg, pricer):
            per_request[i] += finding.waste
            result.findings.append(finding)
        bloat, bloat_wastes = _context_bloat(items, cfg, pricer)
        if bloat is not None:
            result.findings.append(bloat)
            for i, w in bloat_wastes.items():
                per_request[i] += w
        loops, loop_wastes = _loops(items, cfg, pricer)
        result.findings.extend(loops)
        for i, w in loop_wastes.items():
            per_request[i] += w
        # 同一次請求被多種規則抓到時只算一次，而且不超過那次請求本身的金額
        result.waste_total += sum(min(w, pricer.cost(items[i]) or 0.0) for i, w in per_request.items())
    result.findings.sort(key=lambda f: (-f.waste, -f.cost, f.start_ts))
    return result


# ---------------------------------------------------------------- 輸出


def _local(ts: float, offset: timedelta) -> str:
    return datetime.fromtimestamp(ts, UTC).astimezone(timezone(offset)).strftime("%Y-%m-%d %H:%M")


def _short_session(s: str) -> str:
    return s if len(s) <= 14 else s[:6] + "…" + s[-6:]


def _share(part: float, whole: float) -> str:
    return f"{part / whole * 100:.1f}%" if whole > 0 else "—"


def _rows(
    result: AuditResult, kind: str, currency: str, offset: timedelta, top: int
) -> tuple[list[str], list[list[str]]]:
    items = result.of(kind)[:top]
    if kind == CACHE_BREAK:
        header = ["時間", "專案", "模型", "Session", "上一回合快取", "這一回合快取", "估算浪費", "原因"]
        rows = [
            [
                _local(f.start_ts, offset),
                truncate_left(basename(f.project), 24),
                f.model,
                _short_session(f.session),
                compact(f.data["previous_cache_tokens"]),
                compact(f.data["cache_read_tokens"]),
                money(f.waste, currency) if f.data["priced"] else "未定價",
                f.detail,
            ]
            for f in items
        ]
    elif kind == CONTEXT_BLOAT:
        header = ["期間", "專案", "主要模型", "Session", "次數", "最高輸入", "涉及費用", "估算浪費"]
        rows = [
            [
                f"{_local(f.start_ts, offset)} ～ {_local(f.end_ts, offset)[11:]}",
                truncate_left(basename(f.project), 24),
                f.model,
                _short_session(f.session),
                f"{f.requests:,}",
                compact(f.data["peak_input_tokens"]),
                money(f.cost, currency),
                money(f.waste, currency),
            ]
            for f in items
        ]
    else:
        header = ["期間", "專案", "主要模型", "Session", "請求", "涉及費用", "估算浪費", "原因"]
        rows = [
            [
                f"{_local(f.start_ts, offset)} ～ {_local(f.end_ts, offset)[11:]}",
                truncate_left(basename(f.project), 24),
                f.model,
                _short_session(f.session),
                f"{f.requests:,}",
                money(f.cost, currency),
                money(f.waste, currency),
                f.detail,
            ]
            for f in items
        ]
    return header, rows


def _grid(header: list[str], rows: list[list[str]], right: set[int]) -> list[str]:
    widths = [max(display_width(r[i]) for r in [header, *rows]) for i in range(len(header))]

    def fmt(r: list[str]) -> str:
        r = [printable(c) for c in r]
        cells = [
            " " * (w - display_width(c)) + c if i in right else c + " " * (w - display_width(c))
            for i, (c, w) in enumerate(zip(r, widths, strict=True))
        ]
        return "  ".join(cells).rstrip()

    return [fmt(header), "  ".join("-" * w for w in widths), *(fmt(r) for r in rows)]


RIGHT = {CACHE_BREAK: {4, 5, 6}, CONTEXT_BLOAT: {4, 5, 6, 7}, LOOP: {4, 5, 6}}


def _scope_line(result: AuditResult, currency: str, offset: timedelta) -> str:
    period = ""
    if result.first_ts is not None and result.last_ts is not None:
        period = f"（{_local(result.first_ts, offset)[:10]} – {_local(result.last_ts, offset)[:10]}）"
    unpriced = f"，其中 {result.unpriced_requests:,} 次沒有費率" if result.unpriced_requests else ""
    return (
        f"稽核範圍：{result.requests:,} 次請求、{result.sessions:,} 個 session、"
        f"總費用 {money(result.cost_total, currency)}{period}{unpriced}"
    )


def render_audit_table(result: AuditResult, currency: str, offset: timedelta, top: int = 10) -> str:
    out = [_scope_line(result, currency, offset), ""]
    summary = [
        [KIND_LABELS[k], f"{n:,}", f"{r:,}", money(w, currency), _share(w, result.cost_total)]
        for k, n, r, w in result.kind_summary()
    ]
    summary.append(
        [
            "合計（同一次請求只算一次）",
            "",
            "",
            money(result.waste_total, currency),
            _share(result.waste_total, result.cost_total),
        ]
    )
    out += _grid(["類型", "件數", "涉及請求", "估算浪費", "佔總費用"], summary, right={1, 2, 3, 4})
    if not result.findings:
        out += ["", "沒有發現快取失效、Context 膨脹或疑似死循環。"]
        return "\n".join(out)
    for kind in KINDS:
        items = result.of(kind)
        if not items:
            continue
        shown = min(top, len(items))
        out += ["", f"== {KIND_LABELS[kind]}（共 {len(items):,} 件，列出估算浪費最多的 {shown} 件）=="]
        header, rows = _rows(result, kind, currency, offset, top)
        out += _grid(header, rows, RIGHT[kind])
        out += ["建議："] + [f"  • {tip}" for tip in ADVICE[kind]]
    return "\n".join(out)


def render_audit_markdown(result: AuditResult, currency: str, offset: timedelta, top: int = 10) -> str:
    out = ["## TokenCost 稽核報告", "", _scope_line(result, currency, offset), ""]
    summary = [
        [KIND_LABELS[k], f"{n:,}", f"{r:,}", money(w, currency), _share(w, result.cost_total)]
        for k, n, r, w in result.kind_summary()
    ]
    summary.append(
        [
            "**合計**（同一次請求只算一次）",
            "",
            "",
            money(result.waste_total, currency),
            _share(result.waste_total, result.cost_total),
        ]
    )
    out += md_table(["類型", "件數", "涉及請求", "估算浪費", "佔總費用"], summary, right={1, 2, 3, 4})
    for kind in KINDS:
        items = result.of(kind)
        if not items:
            continue
        out += ["", f"### {KIND_LABELS[kind]}（共 {len(items):,} 件）", ""]
        header, rows = _rows(result, kind, currency, offset, top)
        out += md_table(header, rows, RIGHT[kind])
        out += ["", "**建議**", ""] + [f"- {tip}" for tip in ADVICE[kind]]
    if not result.findings:
        out += ["", "沒有發現快取失效、Context 膨脹或疑似死循環。"]
    return "\n".join(out) + "\n"


def audit_dict(result: AuditResult, meta: dict[str, Any], offset: timedelta) -> dict[str, Any]:
    cfg = result.config
    return {
        **meta,
        "config": {
            "context_threshold": cfg.context_threshold,
            "cache_min_tokens": cfg.cache_min_tokens,
            "cache_drop_ratio": cfg.cache_drop_ratio,
            "loop_window_seconds": cfg.loop_window,
            "loop_min_requests": cfg.loop_min_requests,
            "loop_max_output": cfg.loop_max_output,
            "repeat_min": cfg.repeat_min,
        },
        "scope": {
            "requests": result.requests,
            "sessions": result.sessions,
            "cost_total": round(result.cost_total, 6),
            "unpriced_requests": result.unpriced_requests,
            "unpriced_models": dict(sorted(result.unpriced_models.items())),
            "unknown_tiers": unknown_tiers_list(result.unknown_tiers),
        },
        "summary": [
            {"kind": k, "label": KIND_LABELS[k], "findings": n, "requests": r, "waste": round(w, 6)}
            for k, n, r, w in result.kind_summary()
        ],
        "waste_total": round(result.waste_total, 6),
        "waste_share": None if result.cost_total <= 0 else round(result.waste_total / result.cost_total, 6),
        "findings": [
            {
                "kind": f.kind,
                "source": f.source,
                "session": f.session,
                "project": f.project,
                "model": f.model,
                "start": _local(f.start_ts, offset),
                "end": _local(f.end_ts, offset),
                "start_ts": f.start_ts,
                "end_ts": f.end_ts,
                "requests": f.requests,
                "cost": round(f.cost, 6),
                "waste": round(f.waste, 6),
                "detail": f.detail,
                **f.data,
            }
            for f in result.findings
        ],
        "advice": {k: ADVICE[k] for k in KINDS if result.of(k)},
    }
