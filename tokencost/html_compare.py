"""兩份資料集並排比較的離線 HTML 報表（深色主題，與 html_report.py 共用樣式與安全規則）。

- A 用藍色、B 用橙色（兩色以圖表規範的驗證腳本確認在深色背景上、含色盲模擬都分得開）
- 兩個數列一律附圖例，數值同時直接標在圖上，不只靠顏色辨識
- 所有來自紀錄的文字都經過 HTML 跳脫；給 JS 的資料以 JSON 放在 script 標籤裡，只用 textContent 寫入
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone

from . import __version__
from .compare import (
    format_change,
    format_diff,
    format_value,
    headline,
    metric_rows,
    model_rows,
)
from .formatters import basename, duration, money
from .html_report import CSP, CSS, PLOT_H, PLOT_W, _json_for_script, esc, nice_ceiling
from .metrics import Summary, sample_curve
from .report import Totals

CURVE_POINTS = 200
KPI_KEYS = ("cost_total", "tokens_total", "cache_hit_rate", "cost_per_minute", "active_seconds", "top10_share")

EXTRA_CSS = """
:root{--series-2:#e76624}
.legend{display:flex;gap:16px;flex-wrap:wrap;margin:8px 0 0;color:var(--ink-2);font-size:13px}
.sw{display:inline-block;width:10px;height:10px;border-radius:2px;margin-right:6px;vertical-align:-1px}
.sw.a{background:var(--series)}.sw.b{background:var(--series-2)}
.headline{font-size:16px;margin:20px 0 0}
.pair{display:grid;grid-template-columns:auto 1fr;gap:2px 8px;align-items:baseline;margin-top:6px}
.pair .v{font-size:22px;font-weight:600;font-variant-numeric:tabular-nums;overflow-wrap:anywhere}
.diff{color:var(--ink-2);font-size:13px;margin-top:6px}
.plot .line.b{stroke:var(--series-2)}
.dot.b{background:var(--series-2)}
.tip .row{display:flex;gap:6px;align-items:center}
.gbars{display:flex;flex-direction:column;gap:12px}
.grow{display:grid;grid-template-columns:minmax(0,200px) 1fr;gap:12px;align-items:center}
.gtrack{display:flex;flex-direction:column;gap:2px;min-width:0}
.gline{display:flex;align-items:center;gap:8px;min-width:0}
.gbar{display:block;height:10px;width:calc(var(--share) * .55%);border-radius:0 4px 4px 0;flex:none}
.gbar.a{background:var(--series)}.gbar.b{background:var(--series-2)}
.gval{font-size:12px;font-variant-numeric:tabular-nums;white-space:nowrap;color:var(--ink)}
@media (min-width:1000px){.kpis{grid-template-columns:repeat(3,minmax(0,1fr))}}
.cols{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(420px,100%),1fr));gap:16px}
@media (max-width:640px){.grow{grid-template-columns:1fr;gap:4px}
/* 手機上表格允許文字換行、縮小內距，不用左右捲；數字一律不折斷 */
.card table th,.card table td{white-space:normal;padding:6px 4px;overflow-wrap:anywhere}
.card table td.num,.card table th.num{white-space:nowrap;overflow-wrap:normal}
.card table{font-size:12px}
/* 完整指標表在手機上改成一列一張卡片 */
table.metrics thead{display:none}
table.metrics tr{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:2px 12px;padding:8px 0;
border-bottom:1px solid var(--grid)}
table.metrics td{display:flex;justify-content:space-between;gap:6px;border:0;padding:1px 0}
table.metrics td.label{grid-column:1/-1;font-weight:600}
table.metrics td::before{content:attr(data-label);color:var(--ink-2)}
table.metrics td.label::before{content:none}}
"""

COMPARE_JS = """
(function(){
  var plot=document.getElementById('curve-plot');
  if(!plot)return;
  var d=JSON.parse(document.getElementById('curve-data').textContent);
  var cross=plot.querySelector('.cross'),tip=plot.querySelector('.tip');
  var da=plot.querySelector('.dot.a'),db=plot.querySelector('.dot.b');
  var tk=tip.querySelector('.tip-k'),ta=tip.querySelector('.tip-a'),tb=tip.querySelector('.tip-b');
  var n=d.x.length,cur=-1;
  function put(dot,ys,i){
    if(i<ys.length){dot.style.left=d.x[i]+'%';dot.style.top=ys[i]+'%';dot.hidden=false;}else{dot.hidden=true;}
  }
  function show(i){
    cur=Math.max(0,Math.min(n-1,i));
    cross.style.left=d.x[cur]+'%';tip.style.left=Math.max(10,Math.min(90,d.x[cur]))+'%';
    put(da,d.ay,cur);put(db,d.by,cur);
    tk.textContent=d.label[cur];
    ta.textContent=d.a[Math.min(cur,d.a.length-1)]+(cur>=d.a.length?'（已結束）':'');
    tb.textContent=d.b[Math.min(cur,d.b.length-1)]+(cur>=d.b.length?'（已結束）':'');
    cross.hidden=tip.hidden=false;
  }
  function hide(){cross.hidden=tip.hidden=da.hidden=db.hidden=true;}
  plot.addEventListener('pointermove',function(e){
    var r=plot.getBoundingClientRect();show(Math.round((e.clientX-r.left)/r.width*(n-1)));
  });
  plot.addEventListener('pointerleave',hide);
  plot.addEventListener('focus',function(){show(cur<0?n-1:cur);});
  plot.addEventListener('blur',hide);
  plot.addEventListener('keydown',function(e){
    var step=Math.max(1,Math.round(n/50));
    if(e.key==='ArrowLeft'){show(cur-step);e.preventDefault();}
    else if(e.key==='ArrowRight'){show(cur+step);e.preventDefault();}
    else if(e.key==='Home'){show(0);e.preventDefault();}
    else if(e.key==='End'){show(n-1);e.preventDefault();}
  });
})();
"""


@dataclass
class CompareContext:
    a: Summary
    b: Summary
    title: str
    currency: str
    utc_offset: timedelta
    footer: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    generated_at: datetime = field(default_factory=lambda: datetime.now(UTC))


def _legend(ctx: CompareContext) -> str:
    return (
        f'<div class="legend"><span><span class="sw a"></span>A：{esc(ctx.a.label)}</span>'
        f'<span><span class="sw b"></span>B：{esc(ctx.b.label)}</span></div>'
    )


def _kpis(ctx: CompareContext) -> str:
    rows = {r.key: r for r in metric_rows(ctx.a, ctx.b)}
    cards = []
    for key in KPI_KEYS:
        r = rows[key]
        change = format_change(r)
        diff = format_diff(r, ctx.currency) + ("" if change == "—" else f"（{change}）")
        cards.append(
            f'<div class="kpi"><div class="kpi-label">{esc(r.label)}</div>'
            f'<div class="pair"><span class="sw a" title="A"></span>'
            f'<span class="v">{esc(format_value(r.kind, r.a, ctx.currency))}</span>'
            f'<span class="sw b" title="B"></span>'
            f'<span class="v">{esc(format_value(r.kind, r.b, ctx.currency))}</span></div>'
            f'<div class="diff">B − A：{esc(diff)}</div></div>'
        )
    return f'<section class="kpis" aria-label="主要指標對照">{"".join(cards)}</section>'


def _elapsed_label(minutes: float) -> str:
    return "0" if minutes <= 0 else duration(minutes * 60)


def _curve(ctx: CompareContext) -> str:
    a, b = ctx.a, ctx.b
    if not a.curve and not b.curve:
        return '<section class="card"><h2>累積費用燃燒曲線</h2><p class="empty">兩邊都沒有用量。</p></section>'
    end_a = a.curve[-1][0] if a.curve else 0.0
    end_b = b.curve[-1][0] if b.curve else 0.0
    span = max(end_a, end_b)
    n = CURVE_POINTS if span > 0 else 1
    xs = [span * i / (n - 1) for i in range(n)] if n > 1 else [0.0]
    top = nice_ceiling(max(a.totals.cost_total, b.totals.cost_total, 0.0))

    def series(s: Summary, end: float) -> list[float]:
        upto = [x for x in xs if x <= end + 1e-9] if s.curve else []
        return sample_curve(s.curve, upto)

    va, vb = series(a, end_a), series(b, end_b)

    def path(values: list[float]) -> str:
        pts = [(xs[i] / span * PLOT_W if span else PLOT_W / 2, PLOT_H - v / top * PLOT_H) for i, v in enumerate(values)]
        if len(pts) == 1:
            pts = [(pts[0][0] - 4, pts[0][1]), (pts[0][0] + 4, pts[0][1])]
        return " ".join(f"{'M' if i == 0 else 'L'}{x:.2f},{y:.2f}" for i, (x, y) in enumerate(pts))

    grid = "".join(
        f'<div class="grid{" base" if k == 0 else ""}" style="bottom:{k * 25}%">'
        f"<span>{esc(money(top * k / 4, ctx.currency))}</span></div>"
        for k in range(5)
    )
    xlabels = "".join(
        f'<span class="{cls}" style="left:{pos}%">{esc(_elapsed_label(span * pos / 100))}</span>'
        for cls, pos in (("first", 0), ("", 50), ("last", 100))
    )
    data = {
        "x": [x / span * 100 if span else 50 for x in xs],
        "label": [f"經過 {_elapsed_label(x)}" for x in xs],
        "a": [money(v, ctx.currency) for v in va] or ["—"],
        "b": [money(v, ctx.currency) for v in vb] or ["—"],
        "ay": [100 - v / top * 100 for v in va],
        "by": [100 - v / top * 100 for v in vb],
    }
    checkpoints = sorted({0, n // 4, n // 2, 3 * n // 4, n - 1})
    rows = "".join(
        f"<tr><td>{esc(_elapsed_label(xs[i]))}</td>"
        f"<td class='num'>{esc(money(va[min(i, len(va) - 1)], ctx.currency) if va else '—')}</td>"
        f"<td class='num'>{esc(money(vb[min(i, len(vb) - 1)], ctx.currency) if vb else '—')}</td></tr>"
        for i in checkpoints
    )
    total_a, total_b = money(a.totals.cost_total, ctx.currency), money(b.totals.cost_total, ctx.currency)
    lines = "".join(f'<path class="line {cls}" d="{path(v)}"/>' for cls, v in (("a", va), ("b", vb)) if v)
    return f"""
<section class="card">
  <h2>累積費用燃燒曲線</h2>
  <p class="sub">x 軸是自第一筆請求起經過的時間（含停頓）；線越陡代表花得越快</p>
  {_legend(ctx)}
  <div class="plot" id="curve-plot" tabindex="0" role="img"
       aria-label="累積費用曲線：A 共 {esc(total_a)}，B 共 {esc(total_b)}">
    {grid}
    <svg viewBox="0 0 {PLOT_W} {PLOT_H}" preserveAspectRatio="none" aria-hidden="true">{lines}</svg>
    <div class="cross" hidden></div>
    <div class="dot a" hidden></div>
    <div class="dot b" hidden></div>
    <div class="tip" hidden><span class="tip-k"></span>
      <span class="row"><span class="sw a"></span><strong class="tip-a"></strong></span>
      <span class="row"><span class="sw b"></span><strong class="tip-b"></strong></span></div>
  </div>
  <div class="xaxis">{xlabels}</div>
  <script type="application/json" id="curve-data">{_json_for_script(data)}</script>
  <details><summary>查看資料表</summary>
    <div class="table-wrap"><table><thead><tr><th>經過時間</th><th class="num">A</th><th class="num">B</th></tr></thead>
    <tbody>{rows}</tbody></table></div>
  </details>
</section>"""


def _cost_label(t: Totals | None, currency: str) -> str:
    if t is None:
        return "—"
    if t.fully_unpriced:
        return "未定價"
    return money(t.cost_total, currency) + ("*" if t.unpriced_requests else "")


def _grouped(title: str, sub: str, items: list[tuple[str, float, str, float, str]], ctx: CompareContext) -> str:
    """分組長條：每個項目兩條（A 藍、B 橙），數值標在長條末端。items：(名稱, A 值, A 標籤, B 值, B 標籤)"""
    if not items:
        return ""
    peak = max(max(va, vb) for _, va, _, vb, _ in items) or 1.0
    rows = []
    for name, va, la, vb, lb in items:
        rows.append(
            f'<div class="grow"><span class="bar-label" title="{esc(name)}">{esc(name)}</span><span class="gtrack">'
            f'<span class="gline"><span class="gbar a" style="--share:{va / peak * 100:.3f}"></span>'
            f'<span class="gval">{esc(la)}</span></span>'
            f'<span class="gline"><span class="gbar b" style="--share:{vb / peak * 100:.3f}"></span>'
            f'<span class="gval">{esc(lb)}</span></span></span></div>'
        )
    return (
        f'<section class="card"><h2>{esc(title)}</h2><p class="sub">{esc(sub)}</p>{_legend(ctx)}'
        f'<div class="gbars" style="margin-top:14px">{"".join(rows)}</div></section>'
    )


def _models(ctx: CompareContext) -> str:
    items = [
        (
            m,
            ta.cost_total if ta else 0.0,
            _cost_label(ta, ctx.currency),
            tb.cost_total if tb else 0.0,
            _cost_label(tb, ctx.currency),
        )
        for m, ta, tb in model_rows(ctx.a, ctx.b, limit=8)
    ]
    return _grouped("依模型的費用", "兩邊合計最花錢的 8 個模型", items, ctx)


def _distribution(ctx: CompareContext) -> str:
    items = [
        (label, sa, f"{money(sa, ctx.currency)}（{na:,} 次）", sb, f"{money(sb, ctx.currency)}（{nb:,} 次）")
        for (label, na, sa), (_, nb, sb) in zip(ctx.a.distribution.buckets, ctx.b.distribution.buckets, strict=True)
    ]
    return _grouped("高消耗分佈", "單筆請求金額落在各區間的總金額與次數", items, ctx)


def _metrics_table(ctx: CompareContext) -> str:
    body = "".join(
        f"<tr><td class='label'>{esc(r.label)}</td>"
        f"<td class='num' data-label='A'>{esc(format_value(r.kind, r.a, ctx.currency))}</td>"
        f"<td class='num' data-label='B'>{esc(format_value(r.kind, r.b, ctx.currency))}</td>"
        f"<td class='num' data-label='差額'>{esc(format_diff(r, ctx.currency))}</td>"
        f"<td class='num' data-label='變化'>{esc(format_change(r))}</td></tr>"
        for r in metric_rows(ctx.a, ctx.b)
    )
    return f"""
<section class="card">
  <h2>完整指標</h2>
  <p class="sub">差額＝B − A；變化＝(B − A) ÷ A；比例類指標以百分點（pp）表示差異</p>
  <div class="table-wrap"><table class="metrics">
    <thead><tr><th>指標</th><th class="num"><span class="sw a"></span>A</th>
    <th class="num"><span class="sw b"></span>B</th><th class="num">差額</th><th class="num">變化</th></tr></thead>
    <tbody>{body}</tbody></table></div>
</section>"""


def _sessions(ctx: CompareContext) -> str:
    blocks = []
    for side, s in (("a", ctx.a), ("b", ctx.b)):
        if not s.top_sessions:
            continue
        rows = "".join(
            f"<tr><td><span class='mono' title='{esc(sid)}'>{esc(_short(sid))}</span></td>"
            f"<td title='{esc(proj)}'>{esc(basename(proj))}</td><td class='num'>{t.requests:,}</td>"
            f"<td class='num strong'>{esc(_cost_label(t, ctx.currency))}</td></tr>"
            for sid, proj, t in s.top_sessions
        )
        blocks.append(
            f'<section class="card"><h2><span class="sw {side}"></span>{side.upper()} 最花錢的 Session</h2>'
            f'<p class="sub">{esc(s.label)}</p><div class="table-wrap"><table>'
            f"<thead><tr><th>Session</th><th>專案</th><th class='num'>請求</th><th class='num'>費用</th></tr></thead>"
            f"<tbody>{rows}</tbody></table></div></section>"
        )
    return f'<div class="cols">{"".join(blocks)}</div>' if blocks else ""


def _short(sid: str) -> str:
    return sid if len(sid) <= 18 else sid[:8] + "…" + sid[-6:]


def render_compare_html(ctx: CompareContext) -> str:
    generated = ctx.generated_at.astimezone(timezone(ctx.utc_offset)).strftime("%Y-%m-%d %H:%M")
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
<style>{CSS}{EXTRA_CSS}</style>
</head>
<body>
<main>
<header>
  <h1>{esc(ctx.title)}</h1>
  <p>金額單位 {esc(ctx.currency)} · 產生於 {esc(generated)}</p>
  {_legend(ctx)}
</header>
<p class="headline">{esc(headline(ctx.a, ctx.b, ctx.currency))}</p>
{_kpis(ctx)}
{_curve(ctx)}
<div class="grid2">{_models(ctx)}{_distribution(ctx)}</div>
{_metrics_table(ctx)}
{_sessions(ctx)}
<footer>{footer}{notes_html}</footer>
</main>
<script>{COMPARE_JS}</script>
</body>
</html>
"""
