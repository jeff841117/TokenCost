"""離線單檔 HTML 報表：深色主題、內嵌 CSS 與 SVG、少量原生 JS，不載入任何外部資源。

版面：KPI 卡片 → 每日費用趨勢（折線＋面積）→ 依模型／專案（／工具）費用長條 → 高消耗 session 排行。

安全：紀錄裡的專案路徑、模型名稱都是外部資料，一律經過 HTML 跳脫；給 JS 的資料以 JSON 放在
``<script type="application/json">`` 裡（``<``、``>``、``&`` 轉成 \\u 跳脫），JS 只用 textContent 寫入。
另外加上 Content-Security-Policy，禁止載入任何外部資源。
"""

from __future__ import annotations

import html
import json
import math
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta, timezone
from typing import Any

from . import __version__
from .formatters import basename, compact, duration, format_percent, money
from .report import SessionStats, Totals

TOP_BARS = 10
MONTHLY_AFTER_DAYS = 120
PLOT_W = 1000
PLOT_H = 240
SOURCE_LABELS = {"claude": "Claude Code", "codex": "Codex", "gemini": "Gemini CLI", "api": "API 回應紀錄", "csv": "CSV"}


@dataclass
class HtmlContext:
    title: str
    currency: str
    utc_offset: timedelta
    total: Totals
    by_date: list[tuple[str, Totals]]
    by_model: list[tuple[str, Totals]]
    by_project: list[tuple[str, Totals]]
    by_source: list[tuple[str, Totals]]
    sessions: list[SessionStats]
    top_sessions: int = 10
    first_ts: float | None = None
    last_ts: float | None = None
    footer: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    generated_at: datetime = field(default_factory=lambda: datetime.now(UTC))


# ---------------------------------------------------------------- 格式


def esc(value: object) -> str:
    return html.escape(str(value), quote=True)


def local_time(ts: float, offset: timedelta) -> str:
    return datetime.fromtimestamp(ts, UTC).astimezone(timezone(offset)).strftime("%Y-%m-%d %H:%M")


def _json_for_script(data: object) -> str:
    """放進 <script> 的 JSON：跳脫 < > &，避免 </script> 之類的內容提前結束標籤。"""
    raw = json.dumps(data, ensure_ascii=False)
    return raw.replace("&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e")


def nice_ceiling(value: float) -> float:
    """座標軸的上限：取 1、2、2.5、5 × 10ⁿ 這類整齊的數字，分成 4 格。"""
    if value <= 0:
        return 1.0
    step = value / 4
    magnitude = 10.0 ** math.floor(math.log10(step))
    for m in (1, 2, 2.5, 5):
        if step <= m * magnitude * (1 + 1e-9):
            return 4 * m * magnitude
    return 40 * magnitude


# ---------------------------------------------------------------- 區塊


def _kpis(ctx: HtmlContext) -> str:
    t, cur = ctx.total, ctx.currency
    star = "*" if t.unpriced_requests else ""
    unpriced = (
        f'<p class="warn"><span aria-hidden="true">⚠</span> {t.unpriced_requests:,} 次請求沒有費率，未計入金額</p>'
        if t.unpriced_requests
        else ""
    )
    if ctx.first_ts is not None and ctx.last_ts is not None:
        start = local_time(ctx.first_ts, ctx.utc_offset)[:10]
        end = local_time(ctx.last_ts, ctx.utc_offset)[:10]
        days = (date.fromisoformat(end) - date.fromisoformat(start)).days + 1
        period, period_sub = f"{days:,} 天", (start if start == end else f"{start} – {end}")
    else:
        period, period_sub = "—", "沒有資料"
    savings = t.savings_rate
    cards = [
        (
            "hero",
            "總費用",
            f"{money(t.cost_total, cur)}{star}",
            f"{t.requests:,} 次請求 · {len(ctx.sessions):,} 個 session",
        ),
        (
            "",
            "總 Token",
            compact(t.tokens_total),
            f"輸入 {compact(t.input)} · 輸出 {compact(t.output)} · 快取 {compact(t.cache_read + t.cache_write)}",
        ),
        (
            "",
            "快取命中率",
            format_percent(t.cache_hit_rate),
            f"快取讀取 {compact(t.cache_read)} ÷ 全部輸入 {compact(t.prompt_tokens)}",
        ),
        (
            "",
            "快取節省率",
            format_percent(savings),
            f"省下 {money(t.cache_savings, cur)}（不用快取需 {money(t.cost_without_cache, cur)}）",
        ),
        ("", "期間", period, period_sub),
    ]
    tiles = "".join(
        f'<div class="kpi {cls}"><div class="kpi-label">{esc(label)}</div>'
        f'<div class="kpi-value">{esc(value)}</div><div class="kpi-sub">{esc(sub)}</div></div>'
        for cls, label, value, sub in cards
    )
    return f'<section class="kpis" aria-label="總覽">{tiles}</section>{unpriced}'


def _timeline(ctx: HtmlContext) -> tuple[list[str], list[float]]:
    """補齊沒有用量的日子；超過 MONTHLY_AFTER_DAYS 天時改成每月一點。"""
    if not ctx.by_date:
        return [], []
    values = {d: t.cost_total for d, t in ctx.by_date}
    first, last = date.fromisoformat(ctx.by_date[0][0]), date.fromisoformat(ctx.by_date[-1][0])
    days = (last - first).days + 1
    if days <= MONTHLY_AFTER_DAYS:
        labels = [(first + timedelta(days=i)).isoformat() for i in range(days)]
        return labels, [values.get(d, 0.0) for d in labels]
    months: dict[str, float] = {}
    for i in range(days):
        d = (first + timedelta(days=i)).isoformat()
        months[d[:7]] = months.get(d[:7], 0.0) + values.get(d, 0.0)
    return list(months), list(months.values())


def _trend(ctx: HtmlContext) -> str:
    labels, values = _timeline(ctx)
    if not labels:
        return '<section class="card"><h2>費用趨勢</h2><p class="empty">指定範圍內沒有任何用量。</p></section>'
    monthly = len(labels[0]) == 7
    n = len(labels)
    top = nice_ceiling(max(values))
    xs = [(i + 0.5) * PLOT_W / n for i in range(n)]
    ys = [PLOT_H - v / top * PLOT_H for v in values]
    line = " ".join(f"{'M' if i == 0 else 'L'}{x:.2f},{y:.2f}" for i, (x, y) in enumerate(zip(xs, ys, strict=True)))
    area = f"{line} L{xs[-1]:.2f},{PLOT_H} L{xs[0]:.2f},{PLOT_H} Z"
    grid = "".join(
        f'<div class="grid{" base" if k == 0 else ""}" style="bottom:{k * 25}%">'
        f"<span>{esc(money(top * k / 4, ctx.currency))}</span></div>"
        for k in range(5)
    )
    picks = sorted({0, n // 2, n - 1})
    xlabels = "".join(
        f'<span class="{"first" if i == 0 else "last" if i == n - 1 else ""}" '
        f'style="left:{xs[i] / PLOT_W * 100:.3f}%">{esc(labels[i])}</span>'
        for i in picks
    )
    points = [
        {
            "x": xs[i] / PLOT_W * 100,
            "y": ys[i] / PLOT_H * 100,
            "label": labels[i],
            "value": money(values[i], ctx.currency),
        }
        for i in range(n)
    ]
    rows = "".join(
        f"<tr><td>{esc(lbl)}</td><td class='num'>{esc(money(v, ctx.currency))}</td></tr>"
        for lbl, v in zip(labels, values, strict=True)
    )
    unit = "每月" if monthly else "每日"
    peak = max(range(n), key=lambda i: values[i])
    peak_text = f"{esc(labels[peak])}，{esc(money(values[peak], ctx.currency))}"
    first_col = "月份" if monthly else "日期"
    return f"""
<section class="card">
  <h2>{unit}費用趨勢</h2>
  <p class="sub">最高：{peak_text}</p>
  <div class="plot" id="trend-plot" tabindex="0" role="img"
       aria-label="{esc(unit)}費用折線圖，共 {n} 個時間點，最高 {peak_text}">
    {grid}
    <svg viewBox="0 0 {PLOT_W} {PLOT_H}" preserveAspectRatio="none" aria-hidden="true">
      <path class="area" d="{area}"/>
      <path class="line" d="{line}"/>
    </svg>
    <div class="cross" hidden></div>
    <div class="dot" hidden></div>
    <div class="tip" hidden><strong class="tip-v"></strong><span class="tip-k"></span></div>
  </div>
  <div class="xaxis">{xlabels}</div>
  <script type="application/json" id="trend-data">{_json_for_script(points)}</script>
  <details><summary>查看資料表</summary>
    <div class="table-wrap"><table><thead><tr><th>{first_col}</th><th class="num">費用</th></tr></thead>
    <tbody>{rows}</tbody></table></div>
  </details>
</section>"""


def _fold(items: list[tuple[str, Totals]], limit: int) -> list[tuple[str, Totals, int]]:
    """前 limit 名照列，其餘合併成「其他」。回傳 (名稱, 小計, 合併了幾項)。"""
    ordered = sorted(items, key=lambda kv: (-kv[1].cost_total, -kv[1].tokens_total, kv[0]))
    shown: list[tuple[str, Totals, int]] = [(name, t, 1) for name, t in ordered[:limit]]
    rest = ordered[limit:]
    if rest:
        other = Totals()
        for _, t in rest:
            other.merge(t)
        shown.append((f"其他 {len(rest)} 項", other, len(rest)))
    return shown


def _bars(title: str, items: list[tuple[str, Totals]], ctx: HtmlContext, label: Any = None) -> str:
    if not items:
        return ""
    shown = _fold(items, TOP_BARS)
    peak = max((t.cost_total for _, t, _ in shown), default=0.0) or 1.0
    rows = []
    for name, t, _count in shown:
        shown_name = label(name) if label else name
        value = (
            "未定價" if t.fully_unpriced else money(t.cost_total, ctx.currency) + ("*" if t.unpriced_requests else "")
        )
        share = 0.0 if t.fully_unpriced else max(t.cost_total / peak * 100, 0.0)
        detail = (
            f"{name}：{value}，{t.requests:,} 次請求，{compact(t.tokens_total)} token，"
            f"命中率 {format_percent(t.cache_hit_rate)}"
        )
        rows.append(
            f'<div class="bar-row" tabindex="0" title="{esc(detail)}" aria-label="{esc(detail)}">'
            f'<span class="bar-label">{esc(shown_name)}</span>'
            f'<span class="bar-track"><span class="bar" style="--share:{share:.3f}"></span>'
            f'<span class="bar-value">{esc(value)}</span></span></div>'
        )
    return f'<section class="card"><h2>{esc(title)}</h2><div class="bars">{"".join(rows)}</div></section>'


def _sessions(ctx: HtmlContext) -> str:
    top = ctx.sessions[: ctx.top_sessions]
    if not top:
        return ""
    rows = []
    for rank, s in enumerate(top, 1):
        t = s.totals
        cost = (
            "未定價" if t.fully_unpriced else money(t.cost_total, ctx.currency) + ("*" if t.unpriced_requests else "")
        )
        models = "、".join(f"{m}（{n:,}）" for m, n in sorted(s.models.items(), key=lambda kv: (-kv[1], kv[0])))
        sid = s.session if len(s.session) <= 18 else s.session[:8] + "…" + s.session[-6:]
        main = s.main_model + (" 等" if len(s.models) > 1 else "")
        rows.append(
            "<tr>"
            f"<td class='num rank' data-label='#'>{rank}</td>"
            f"<td class='sid' data-label='Session'><span class='mono' title='{esc(s.session)}'>{esc(sid)}</span>"
            f"<span class='tag'>{esc(SOURCE_LABELS.get(s.source, s.source))}</span></td>"
            f"<td class='wide' data-label='專案' title='{esc(s.project)}'>{esc(basename(s.project))}</td>"
            f"<td class='wide' data-label='主要模型' title='{esc(models)}'>{esc(main)}</td>"
            f"<td class='num' data-label='開始'>{esc(local_time(s.first_ts, ctx.utc_offset))}</td>"
            f"<td class='num' data-label='時長'>{esc(duration(s.duration_seconds))}</td>"
            f"<td class='num' data-label='請求'>{t.requests:,}</td>"
            f"<td class='num' data-label='Token'>{esc(compact(t.tokens_total))}</td>"
            f"<td class='num' data-label='命中率'>{esc(format_percent(t.cache_hit_rate))}</td>"
            f"<td class='num strong cost' data-label='費用'>{esc(cost)}</td>"
            "</tr>"
        )
    return f"""
<section class="card wide">
  <h2>高消耗 Session 排行</h2>
  <p class="sub">依費用排序，前 {len(top)} 名（共 {len(ctx.sessions):,} 個 session）</p>
  <div class="table-wrap"><table class="sessions">
    <thead><tr><th class="num">#</th><th>Session</th><th>專案</th><th>主要模型</th><th class="num">開始</th>
    <th class="num">時長</th><th class="num">請求</th><th class="num">Token</th><th class="num">命中率</th>
    <th class="num">費用</th></tr></thead>
    <tbody>{"".join(rows)}</tbody>
  </table></div>
</section>"""


# ---------------------------------------------------------------- 整頁

CSS = """
:root{color-scheme:dark;--page:#0b0b0b;--surface:#191919;--ink:#efefef;--ink-2:#9c9c9c;--grid:#303030;
--axis:#474747;--border:rgba(255,255,255,.10);--series:#338ced;--wash:rgba(51,140,237,.10);--warn:#fbb315;
font-family:system-ui,-apple-system,"Segoe UI","Noto Sans TC","Microsoft JhengHei",sans-serif}
*{box-sizing:border-box}
[hidden]{display:none!important}
body{margin:0;background:var(--page);color:var(--ink);line-height:1.5}
main{max-width:1180px;margin:0 auto;padding:32px 20px 48px}
header h1{font-size:24px;font-weight:600;margin:0 0 4px}
header p{margin:0;color:var(--ink-2);font-size:14px}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(190px,100%),1fr));gap:12px;margin:24px 0 8px}
@media (min-width:1000px){.kpis{grid-template-columns:minmax(0,1.6fr) repeat(4,minmax(0,1fr))}}
.kpi{background:var(--surface);border:1px solid var(--border);border-radius:12px;padding:16px 18px;min-width:0}
.kpi-label{color:var(--ink-2);font-size:13px}
.kpi-value{font-size:28px;font-weight:600;margin:4px 0;overflow-wrap:anywhere}
.kpi.hero .kpi-value{font-size:48px;line-height:1.1}
.kpi-sub{color:var(--ink-2);font-size:13px;overflow-wrap:anywhere}
.warn{color:var(--ink-2);font-size:13px;margin:8px 0 0}.warn span{color:var(--warn)}
.grid2{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(420px,100%),1fr));gap:16px}
.card{background:var(--surface);border:1px solid var(--border);border-radius:12px;padding:20px;margin-top:16px;
min-width:0}
.card h2{font-size:16px;font-weight:600;margin:0}
.sub{color:var(--ink-2);font-size:13px;margin:2px 0 16px}
.card>h2+.bars{margin-top:16px}
.empty{color:var(--ink-2)}
.plot{position:relative;height:240px;margin:8px 8px 0 76px;outline:none}
.plot:focus-visible{box-shadow:0 0 0 2px var(--series);border-radius:4px}
.plot .grid{position:absolute;left:0;right:0;border-top:1px solid var(--grid);height:0}
.plot .grid.base{border-top-color:var(--axis)}
.plot .grid span{position:absolute;right:calc(100% + 10px);transform:translateY(-50%);color:var(--ink-2);
font-size:12px;font-variant-numeric:tabular-nums;white-space:nowrap}
.plot svg{position:absolute;inset:0;width:100%;height:100%;overflow:visible}
.plot .line{fill:none;stroke:var(--series);stroke-width:2;stroke-linejoin:round;stroke-linecap:round;
vector-effect:non-scaling-stroke}
.plot .area{fill:var(--wash);stroke:none}
.cross{position:absolute;top:0;bottom:0;width:0;border-left:1px solid var(--axis);pointer-events:none}
.dot{position:absolute;width:10px;height:10px;margin:-5px 0 0 -5px;border-radius:50%;background:var(--series);
box-shadow:0 0 0 2px var(--surface);pointer-events:none}
.tip{position:absolute;top:-8px;transform:translate(-50%,-100%);background:#262626;border:1px solid var(--border);
border-radius:8px;padding:6px 10px;font-size:12px;white-space:nowrap;pointer-events:none;display:flex;
flex-direction:column}
.tip strong{font-size:14px}.tip span{color:var(--ink-2)}
.xaxis{position:relative;height:20px;margin:6px 8px 0 76px;color:var(--ink-2);font-size:12px}
.xaxis span{position:absolute;transform:translateX(-50%);white-space:nowrap}
.xaxis span.first{transform:none;left:0!important}.xaxis span.last{transform:none;left:auto!important;right:0}
details{margin-top:14px;color:var(--ink-2);font-size:13px}
summary{cursor:pointer}
.bars{display:flex;flex-direction:column;gap:10px}
.bar-row{display:grid;grid-template-columns:minmax(0,200px) 1fr;gap:12px;align-items:center;border-radius:6px;
outline:none}
.bar-row:hover .bar,.bar-row:focus-visible .bar{filter:brightness(1.2)}
.bar-row:focus-visible{box-shadow:0 0 0 2px var(--series)}
.bar-label{font-size:13px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.bar-track{display:flex;align-items:center;gap:8px;min-width:0}
/* 長條最長只佔軌道的 65%，留位置給末端的金額；所有長條同一個比例，長短仍然正確 */
.bar{display:block;height:14px;width:calc(var(--share) * .65%);background:var(--series);
border-radius:0 4px 4px 0;flex:none}
.bar-value{font-size:13px;font-variant-numeric:tabular-nums;white-space:nowrap}
.table-wrap{overflow-x:auto}
table{width:100%;border-collapse:collapse;font-size:13px}
th,td{padding:8px 10px;border-bottom:1px solid var(--grid);text-align:left;white-space:nowrap}
th{color:var(--ink-2);font-weight:500}
td.num,th.num{text-align:right;font-variant-numeric:tabular-nums}
td.strong{font-weight:600}
.mono{font-family:ui-monospace,"Cascadia Mono",Consolas,monospace}
.tag{margin-left:8px;padding:1px 6px;border:1px solid var(--border);border-radius:999px;color:var(--ink-2);
font-size:11px}
footer{margin-top:28px;color:var(--ink-2);font-size:12px}
footer p,footer li{margin:4px 0;overflow-wrap:anywhere}
footer ul{margin:8px 0 0;padding-left:18px}
@media (max-width:640px){main{padding:20px 14px 36px}.kpi.hero .kpi-value{font-size:40px}
.kpis{grid-template-columns:repeat(2,minmax(0,1fr))}.kpi.hero{grid-column:1/-1}.kpi{padding:14px}.kpi-value{font-size:22px}
.grid2{grid-template-columns:1fr}.bar-row{grid-template-columns:1fr;gap:4px}.plot,.xaxis{margin-left:64px}
.xaxis span:not(.first):not(.last){display:none}
/* 排行表在手機上改成一列一張卡片，不用左右捲 */
table.sessions thead{display:none}
table.sessions tr{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:2px 12px;padding:10px 0;
border-bottom:1px solid var(--grid)}
table.sessions td{display:flex;justify-content:space-between;gap:8px;padding:2px 0;border:0;white-space:normal;
text-align:right;min-width:0;overflow-wrap:anywhere}
table.sessions td::before{content:attr(data-label);color:var(--ink-2);text-align:left;flex:none}
table.sessions td.rank,table.sessions td.sid{grid-column:1/-1;justify-content:flex-start}
table.sessions td.wide{grid-column:1/-1}
table.sessions td.rank::before{content:'#'}table.sessions td.sid::before{content:none}
table.sessions td.cost{grid-column:1/-1;font-size:15px}}
@media print{:root{color-scheme:light}}
"""

JS = """
(function(){
  var plot=document.getElementById('trend-plot');
  if(!plot)return;
  var pts=JSON.parse(document.getElementById('trend-data').textContent);
  var cross=plot.querySelector('.cross'),dot=plot.querySelector('.dot'),tip=plot.querySelector('.tip');
  var tv=tip.querySelector('.tip-v'),tk=tip.querySelector('.tip-k'),cur=-1;
  function show(i){
    cur=Math.max(0,Math.min(pts.length-1,i));var p=pts[cur];
    cross.style.left=p.x+'%';dot.style.left=p.x+'%';dot.style.top=p.y+'%';
    tip.style.left=Math.max(8,Math.min(92,p.x))+'%';
    tv.textContent=p.value;tk.textContent=p.label;
    cross.hidden=dot.hidden=tip.hidden=false;
  }
  function hide(){cross.hidden=dot.hidden=tip.hidden=true;}
  plot.addEventListener('pointermove',function(e){
    var r=plot.getBoundingClientRect();show(Math.floor((e.clientX-r.left)/r.width*pts.length));
  });
  plot.addEventListener('pointerleave',hide);
  plot.addEventListener('focus',function(){show(cur<0?pts.length-1:cur);});
  plot.addEventListener('blur',hide);
  plot.addEventListener('keydown',function(e){
    if(e.key==='ArrowLeft'){show(cur-1);e.preventDefault();}
    else if(e.key==='ArrowRight'){show(cur+1);e.preventDefault();}
    else if(e.key==='Home'){show(0);e.preventDefault();}
    else if(e.key==='End'){show(pts.length-1);e.preventDefault();}
  });
})();
"""

CSP = (
    "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
    "img-src data:; base-uri 'none'; form-action 'none'"
)


def render_html(ctx: HtmlContext) -> str:
    sources = [s for s, _ in ctx.by_source]
    source_names = "、".join(SOURCE_LABELS.get(s, s) for s in sources) or "—"
    generated = ctx.generated_at.astimezone(timezone(ctx.utc_offset)).strftime("%Y-%m-%d %H:%M")
    charts = [
        _bars("依模型的費用", ctx.by_model, ctx),
        _bars("依專案的費用", ctx.by_project, ctx, basename),
    ]
    if len(ctx.by_source) > 1:
        charts.append(_bars("依工具的費用", ctx.by_source, ctx, lambda s: SOURCE_LABELS.get(s, s)))
    footer = "".join(f"<p>{esc(line)}</p>" for line in ctx.footer)
    notes = "".join(f"<li>{esc(n)}</li>" for n in ctx.notes)
    notes_html = f"<ul>{notes}</ul>" if notes else ""
    return f"""<!DOCTYPE html>
<html lang="zh-Hant">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="{CSP}">
<meta name="generator" content="tokencost {esc(__version__)}">
<title>{esc(ctx.title)}</title>
<style>{CSS}</style>
</head>
<body>
<main>
<header>
  <h1>{esc(ctx.title)}</h1>
  <p>資料來源：{esc(source_names)} · 金額單位 {esc(ctx.currency)} · 產生於 {esc(generated)}</p>
</header>
{_kpis(ctx)}
{_trend(ctx)}
<div class="grid2">{"".join(charts)}</div>
{_sessions(ctx)}
<footer>{footer}{notes_html}</footer>
</main>
<script>{JS}</script>
</body>
</html>
"""
