"""HTML 報表：內容、圖表資料、安全（跳脫、不載入外部資源）、邊界情況。"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta

import pytest

from tests.conftest import TEST_RATES_TOML
from tokencost.formatters import compact, duration, money
from tokencost.html_report import HtmlContext, nice_ceiling, render_html
from tokencost.rates import RateTable
from tokencost.report import build_report
from tokencost.usage import Usage

EVIL = '<script>alert("x")</script>&"\'</title>'


def at(s: str) -> float:
    return datetime.fromisoformat(s).replace(tzinfo=UTC).timestamp()


def make(usages: list[Usage], **kwargs: object) -> str:
    rt = RateTable.from_toml(TEST_RATES_TOML)

    def rep(*dims: str) -> list[tuple[str, object]]:
        return [(k[0], t) for k, t in build_report(usages, rt, dims, sort="cost").rows]

    by_date = build_report(usages, rt, ("date",))
    ctx = HtmlContext(
        title=str(kwargs.pop("title", "測試報表")),
        currency=str(kwargs.pop("currency", "USD")),
        utc_offset=timedelta(hours=8),
        total=by_date.total,
        by_date=[(k[0], t) for k, t in by_date.rows],
        by_model=rep("model"),  # type: ignore[arg-type]
        by_project=rep("project"),  # type: ignore[arg-type]
        by_source=rep("source"),  # type: ignore[arg-type]
        sessions=by_date.sessions,
        first_ts=by_date.first_ts,
        last_ts=by_date.last_ts,
        footer=["頁尾說明"],
        notes=["一則提醒"],
        **kwargs,  # type: ignore[arg-type]
    )
    return render_html(ctx)


def u(
    when: str,
    project: str = "D:\\work\\alpha",
    model: str = "m-exact",
    session: str = "s1",
    source: str = "claude",
    inp: int = 100_000,
) -> Usage:
    return Usage(None, source, at(when), project, model, session, inp, 1_000, 0, 0, 0, 50_000)


@pytest.fixture
def page() -> str:
    data = [
        u("2026-12-01T03:00:00", session="aaa"),
        u("2026-12-03T03:00:00", "D:\\work\\beta", "m-other", session="bbb", inp=200_000),
        u("2026-12-03T05:00:00", "D:\\work\\beta", "mystery", session="bbb", inp=5),
        u("2026-12-05T03:00:00", session="ccc", source="codex"),
    ]
    return make(data)


class TestContent:
    def test_document_basics(self, page: str) -> None:
        assert page.startswith("<!DOCTYPE html>")
        assert '<html lang="zh-Hant">' in page
        assert "<title>測試報表</title>" in page
        assert 'name="viewport"' in page

    def test_kpis(self, page: str) -> None:
        for label in ("總費用", "總 Token", "快取命中率", "快取節省率", "期間"):
            assert f'<div class="kpi-label">{label}</div>' in page
        assert "5 天" in page  # 12-01 到 12-05
        assert "沒有費率，未計入金額" in page  # mystery 沒有費率

    def test_charts_and_tables(self, page: str) -> None:
        assert "每日費用趨勢" in page
        assert '<svg viewBox="0 0 1000 240"' in page
        assert "依模型的費用" in page
        assert "依專案的費用" in page
        assert "依工具的費用" in page  # 有兩種來源才出現
        assert "高消耗 Session 排行" in page
        assert "查看資料表" in page
        assert page.count("<tr><td>2026-12-0") == 5  # 每天一列，沒用量的日子補 0

    def test_trend_points_json_is_valid(self, page: str) -> None:
        raw = re.search(r'<script type="application/json" id="trend-data">(.*?)</script>', page, re.S)
        assert raw is not None
        points = json.loads(raw.group(1))
        assert [p["label"] for p in points] == [f"2026-12-0{i}" for i in range(1, 6)]
        assert all(0 <= p["x"] <= 100 and 0 <= p["y"] <= 100 for p in points)

    def test_footer_and_notes(self, page: str) -> None:
        assert "頁尾說明" in page
        assert "<li>一則提醒</li>" in page

    def test_unpriced_bar_and_session_labels(self, page: str) -> None:
        assert "未定價" in page
        assert ">beta<" in page  # 專案顯示資料夾名稱
        assert 'title="D:\\work\\beta' in page or "title='D:\\work\\beta'" in page


class TestSafety:
    def test_untrusted_names_are_escaped(self) -> None:
        html = make([u("2026-12-01T03:00:00", project=EVIL, model=EVIL, session=EVIL)], title=EVIL)
        assert EVIL not in html
        assert "<script>alert" not in html
        assert "&lt;script&gt;" in html
        # 唯一的 <script> 是報表自己的兩段（資料與互動）
        assert html.count("<script") == 2

    def test_json_in_script_cannot_close_the_tag(self) -> None:
        html = make([u("2026-12-01T03:00:00", model="</script><b>")])
        data = re.search(r'id="trend-data">(.*?)</script>', html, re.S)
        assert data is not None
        assert "<" not in data.group(1)

    def test_no_external_resources(self, page: str) -> None:
        assert not re.search(r"""(src|href)\s*=\s*["']?\s*(https?:)?//""", page, re.I)
        assert "@import" not in page
        assert "url(" not in page
        assert "default-src 'none'" in page  # Content-Security-Policy


class TestEdges:
    def test_empty_report(self) -> None:
        html = make([])
        assert "指定範圍內沒有任何用量" in html
        assert "高消耗 Session 排行" not in html
        assert 'id="trend-data"' not in html

    def test_single_day(self) -> None:
        html = make([u("2026-12-01T03:00:00")])
        assert "1 天" in html
        assert html.count("<tr><td>2026-12-01</td>") == 1

    def test_long_range_switches_to_monthly(self) -> None:
        html = make([u("2026-01-01T03:00:00"), u("2026-09-01T03:00:00")])
        assert "每月費用趨勢" in html
        assert "<tr><td>2026-05</td>" in html

    def test_bars_fold_tail_into_other(self) -> None:
        html = make([u("2026-12-01T03:00:00", project=f"D:\\p\\proj-{i:02d}", inp=1000 * (i + 1)) for i in range(14)])
        assert "其他 4 項" in html

    def test_top_sessions_limit(self) -> None:
        html = make([u("2026-12-01T03:00:00", session=f"s{i}") for i in range(5)], top_sessions=2)
        assert "前 2 名（共 5 個 session）" in html

    def test_twd_currency_symbol(self) -> None:
        assert "NT$" in make([u("2026-12-01T03:00:00")], currency="TWD")


@pytest.mark.parametrize(
    ("value", "expected"),
    [(0, 1.0), (61.18, 80.0), (4, 4.0), (0.07, 0.08), (12_345, 20_000.0), (1, 1.0), (101, 200.0)],
)
def test_nice_ceiling(value: float, expected: float) -> None:
    assert nice_ceiling(value) == pytest.approx(expected)


def test_number_helpers() -> None:
    assert money(1234.5, "USD") == "$1,234.50"
    assert money(-3, "TWD") == "-NT$3.00"
    assert money(5, "EUR") == "5.00 EUR"
    assert compact(999) == "999"
    assert compact(12_345) == "12.3K"
    assert compact(3_400_000_000) == "3.4B"
    assert duration(30) == "30 秒"
    assert duration(125 * 60) == "2 小時 5 分"
    assert duration(45 * 60) == "45 分鐘"
    assert duration(50 * 3600) == "2 天 2 小時"
    assert duration(72 * 3600) == "3 天"
    assert duration(3600) == "1 小時"
