"""比較模式與共用指標：實際工作時間、百分位數、分佈、累積曲線、差額計算、各種輸出格式。"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta

import pytest

from tests.conftest import TEST_RATES_TOML
from tokencost.compare import (
    MetricRow,
    compare_dict,
    format_change,
    format_diff,
    headline,
    metric_rows,
    render_compare_markdown,
    render_compare_table,
)
from tokencost.html_compare import CompareContext, render_compare_html
from tokencost.metrics import Summary, active_seconds, distribution, percentile, request_cost, sample_curve, summarize
from tokencost.rates import RateTable
from tokencost.usage import Usage

RT = RateTable.from_toml(TEST_RATES_TOML)  # m-exact：輸入 1、輸出 10（每百萬）


def at(minute: float) -> float:
    return datetime(2026, 12, 1, 1, 0, tzinfo=UTC).timestamp() + minute * 60


def u(
    minute: float, inp: int = 100_000, out: int = 0, model: str = "m-exact", session: str = "s1", cr: int = 0
) -> Usage:
    return Usage(None, "claude", at(minute), "D:\\p\\demo", model, session, inp, out, 0, 0, 0, cr)


# ---------------------------------------------------------------- 指標


def test_active_seconds_excludes_long_pauses_and_counts_overlap_once() -> None:
    # 0、1、2 分鐘（工作 2 分鐘）→ 停 30 分鐘 → 32、33 分鐘（工作 1 分鐘）
    ts = [at(m) for m in (0, 1, 2, 32, 33)]
    assert active_seconds(ts) == 180
    assert active_seconds(ts, idle_gap=3600) == 33 * 60
    assert active_seconds([at(0), at(0.5), at(0.25)]) == 30  # 未排序、重疊的 session 合在一起算
    assert active_seconds([]) == 0
    assert active_seconds([at(0)]) == 0


def test_percentile_interpolates() -> None:
    values = [1.0, 2.0, 3.0, 4.0]
    assert percentile(values, 0) == 1.0
    assert percentile(values, 1) == 4.0
    assert percentile(values, 0.5) == pytest.approx(2.5)
    assert percentile([], 0.5) == 0.0
    assert percentile([7.0], 0.9) == 7.0


def test_distribution_buckets_and_top_share() -> None:
    d = distribution([0.001, 0.05, 0.5, 5.0, 50.0] + [0.002] * 5)
    assert d.count == 10
    assert [n for _, n, _ in d.buckets] == [6, 1, 1, 1, 1]
    assert d.max == 50.0
    assert d.top10_share == pytest.approx(50.0 / sum([0.001, 0.05, 0.5, 5.0, 50.0] + [0.002] * 5))
    assert d.buckets[0][0].startswith("< ")
    empty = distribution([])
    assert (empty.count, empty.top10_share) == (0, None)


def test_sample_curve_is_a_step_function() -> None:
    curve = [(0.0, 1.0), (10.0, 3.0), (20.0, 6.0)]
    assert sample_curve(curve, [0, 5, 10, 15, 25]) == [1.0, 1.0, 3.0, 3.0, 6.0]
    assert sample_curve([], [0, 1]) == [0.0, 0.0]


def test_request_cost() -> None:
    assert request_cost(RT, u(0, inp=1_000_000 // 10)) == pytest.approx(0.1)
    assert request_cost(RT, u(0, model="nobody")) is None


def test_summarize() -> None:
    data = [u(0), u(1, out=100_000), u(2, session="s2"), u(3, model="nobody")]
    s = summarize(data, RT, label="A", currency_factor=2.0)
    assert s.totals.requests == 4
    assert s.totals.cost_total == pytest.approx((0.1 + 0.1 + 1.0 + 0.1) * 2)
    assert s.sessions == 2
    assert s.active_seconds == 180
    assert s.cost_per_minute == pytest.approx(s.totals.cost_total / 3)
    assert s.distribution.count == 3  # 沒有費率的不算進分佈
    assert s.curve[-1][1] == pytest.approx(s.totals.cost_total)
    assert s.curve[0][0] == 0
    assert s.unpriced_models == {"nobody": 1}
    assert s.top_sessions[0][0] == "s1"


def test_rounding_noise_does_not_become_a_huge_percentage() -> None:
    a, b = summarize([], RT, label="A"), summarize([], RT, label="B")
    a.totals.cache_savings, b.totals.cache_savings = -6.8e-19, 1.3
    row = next(r for r in metric_rows(a, b) if r.key == "cache_savings")
    assert (row.a, row.b, row.change) == (0.0, 1.3, None)


def test_summarize_empty() -> None:
    s = summarize([], RT, label="空")
    assert (s.totals.requests, s.cost_per_minute, s.cost_per_request, s.span_seconds) == (0, None, None, 0)


# ---------------------------------------------------------------- 差額


def _pair() -> tuple[Summary, Summary]:
    a = summarize([u(0), u(1), u(2)], RT, label="工具A")  # 0.3
    b = summarize([u(0, cr=100_000), u(10)], RT, label="工具B")  # 0.1 + 0.05 + 0.1
    return a, b


def test_metric_rows_and_diff() -> None:
    a, b = _pair()
    rows = {r.key: r for r in metric_rows(a, b)}
    cost = rows["cost_total"]
    assert cost.a == pytest.approx(0.3)
    assert cost.b == pytest.approx(0.25)
    assert cost.diff == pytest.approx(-0.05)
    assert cost.change == pytest.approx(-0.05 / 0.3)
    assert rows["cache_hit_rate"].change is None  # 比例類指標只看百分點差
    assert rows["requests"].diff == -1


def test_formatting_of_diffs() -> None:
    assert format_diff(MetricRow("x", "x", "money", 1.0, 1.0042), "USD") == "+<$0.01"
    assert format_diff(MetricRow("x", "x", "money", 3.0, 1.0), "USD") == "-$2.00"
    assert format_diff(MetricRow("x", "x", "ratio", 0.5, 0.625), "USD") == "+12.5 pp"
    assert format_diff(MetricRow("x", "x", "count", 3, 3), "USD") == "±0"
    assert format_diff(MetricRow("x", "x", "seconds", 60, 30), "USD") == "-30 秒"
    assert format_diff(MetricRow("x", "x", "money", None, 1.0), "USD") == "—"
    assert format_change(MetricRow("x", "x", "money", 0, 1.0)) == "—"  # A 為 0 時無法算百分比
    assert format_change(MetricRow("x", "x", "money", 2.0, 3.0)) == "+50.0%"


def test_headline() -> None:
    a, b = _pair()
    assert headline(a, b, "USD").startswith("工具B 比 工具A 便宜 $0.05，少 16.7%")
    same = summarize([u(0)], RT, label="X")
    assert "總費用相同" in headline(same, same, "USD")


# ---------------------------------------------------------------- 輸出


def test_table_output() -> None:
    a, b = _pair()
    text = render_compare_table(a, b, "USD")
    for word in (
        "總費用",
        "快取命中率",
        "每分鐘燃燒率",
        "單筆金額 P90",
        "前 10% 請求佔費用",
        "依模型的費用",
        "單筆請求金額分佈",
    ):
        assert word in text
    assert "A：工具A" in text


def test_markdown_output_is_valid_table_and_escaped() -> None:
    a = summarize([u(0, model="m-exact")], RT, label="有|直線")
    b = summarize([u(0)], RT, label="B")
    md = render_compare_markdown(a, b, "USD", note="備註")
    lines = md.splitlines()
    assert lines[0].startswith("## TokenCost 比較")
    header = next(line for line in lines if line.startswith("| 指標"))
    sep = lines[lines.index(header) + 1]
    assert header.count(" | ") == sep.count(" | ")  # 每列欄數一致
    assert "有\\|直線" in md
    assert "> 備註" in md


def test_json_output() -> None:
    a, b = _pair()
    data = compare_dict(a, b, {"currency": "USD"})
    assert data["a"]["label"] == "工具A"
    assert data["b"]["totals"]["requests"] == 2
    keys = {m["key"] for m in data["metrics"]}
    assert {"cost_total", "cache_hit_rate", "cost_per_minute", "top10_share"} <= keys
    json.dumps(data)  # 可以序列化


class TestHtml:
    def _html(self, label_a: str = "A 工具", label_b: str = "B 工具") -> str:
        a = summarize([u(0), u(5), u(20, out=10_000)], RT, label=label_a)
        b = summarize([u(0, cr=100_000), u(30)], RT, label=label_b)
        return render_compare_html(CompareContext(a, b, "比較", "USD", timedelta(hours=8), ["頁尾"], ["提醒"]))

    def test_structure(self) -> None:
        html = self._html()
        assert html.startswith("<!DOCTYPE html>")
        for word in ("累積費用燃燒曲線", "依模型的費用", "高消耗分佈", "完整指標", "最花錢的 Session", "頁尾", "提醒"):
            assert word in html
        assert html.count('class="line a"') == 1
        assert html.count('class="line b"') == 1
        data = json.loads(re.search(r'id="curve-data">(.*?)</script>', html, re.S).group(1))  # type: ignore[union-attr]
        assert len(data["x"]) == 200
        assert len(data["a"]) <= len(data["x"])

    def test_escapes_and_no_external_resources(self) -> None:
        evil = "<img src=x onerror=alert(1)>"
        html = self._html(label_a=evil)
        assert evil not in html
        assert "&lt;img" in html
        assert not re.search(r"""(src|href)\s*=\s*["']?\s*(https?:)?//""", html, re.I)
        assert "default-src 'none'" in html

    def test_empty_sides(self) -> None:
        empty = summarize([], RT, label="空")
        html = render_compare_html(CompareContext(empty, empty, "比較", "USD", timedelta(hours=8)))
        assert "兩邊都沒有用量" in html
