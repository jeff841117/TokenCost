"""輸出格式：表格對齊（含中文寬度）、JSON 結構、CSV 欄位。"""

from __future__ import annotations

import csv
import io
import json
from datetime import UTC, datetime

import pytest

from tests.conftest import TEST_RATES_TOML
from tokencost.formatters import (
    DATA_FIELDS,
    UNPRICED_LABEL,
    display_width,
    format_cost,
    format_percent,
    format_savings,
    money,
    project_labels,
    render_json,
    render_table,
    report_dict,
    truncate_left,
    write_csv,
)
from tokencost.rates import RateTable
from tokencost.report import Report, Totals, build_report
from tokencost.usage import Usage


def usage(project: str, model: str = "m-exact", inp: int = 100_000, cr: int = 0) -> Usage:
    ts = datetime(2026, 12, 1, tzinfo=UTC).timestamp()
    return Usage(None, "claude", ts, project, model, "s1", inp, 0, 0, 0, 0, cr)


@pytest.fixture
def report() -> Report:
    rt = RateTable.from_toml(TEST_RATES_TOML)
    data = [usage("D:\\work\\中文專案"), usage("D:\\work\\beta", "nobody"), usage("D:\\work\\beta")]
    return build_report(data, rt, ("project", "model"))


def test_display_width_counts_cjk_as_two() -> None:
    assert display_width("abc") == 3
    assert display_width("中文") == 4
    assert display_width("快取寫入5m") == 10


def test_truncate_left_keeps_tail() -> None:
    assert truncate_left("short", 10) == "short"
    cut = truncate_left("D:\\very\\long\\path\\to\\project", 12)
    assert cut.startswith("…")
    assert cut.endswith("project")
    assert display_width(cut) <= 12


def test_project_labels_use_folder_name_unless_ambiguous() -> None:
    labels = project_labels(["D:\\a\\app", "D:\\b\\app", "D:\\c\\tool", "/home/u/site/"])
    assert labels["D:\\a\\app"] == "D:\\a\\app"
    assert labels["D:\\b\\app"] == "D:\\b\\app"
    assert labels["D:\\c\\tool"] == "tool"
    assert labels["/home/u/site/"] == "site"


def test_format_cost_variants() -> None:
    assert format_cost(Totals(requests=2, unpriced_requests=2)) == UNPRICED_LABEL
    assert format_cost(Totals(requests=2, unpriced_requests=1, cost_input=1234.5)) == "1,234.50*"
    assert format_cost(Totals(requests=1, cost_output=0.125)) == "0.12"
    assert format_cost(Totals()) == "0.00"


class TestTable:
    def test_columns_line_up_with_cjk(self, report: Report) -> None:
        lines = render_table(report).splitlines()
        rule = lines[1]
        assert set(rule) <= {"-", " "}
        # 每一欄的結尾位置（以顯示寬度計）都和分隔線一致
        widths = {display_width(line) for line in lines if line and not line.startswith("（")}
        assert max(widths) == display_width(rule)
        assert any("中文專案" in line for line in lines[2:-2])
        assert lines[-1].startswith("合計")

    def test_unpriced_and_partial_markers(self, report: Report) -> None:
        text = render_table(report)
        assert UNPRICED_LABEL in text
        total_line = text.splitlines()[-1]
        assert total_line.split()[-2].endswith("*")  # 費用欄（最後一欄是快取省下）

    def test_currency_in_header(self, report: Report) -> None:
        assert "費用(EUR)" in render_table(report, "EUR").splitlines()[0]

    def test_rounding_noise_has_no_minus_sign(self) -> None:
        assert money(-6.7e-19, "USD") == "$0.00"
        assert money(-0.004, "USD") == "$0.00"
        assert money(-0.006, "USD") == "-$0.01"
        assert format_percent(-4e-20) == "0.0%"
        assert format_percent(-0.001) == "-0.1%"

    def test_empty_report(self) -> None:
        assert "沒有任何用量" in render_table(Report(group_by=("date",)))

    def test_omitted_rows_note(self) -> None:
        rt = RateTable.from_toml(TEST_RATES_TOML)
        rep = build_report([usage("a"), usage("b"), usage("c")], rt, ("project",), limit=1)
        assert "另有 2 列沒有顯示" in render_table(rep)


class TestJson:
    def test_structure(self, report: Report) -> None:
        data = json.loads(render_json(report, {"tool": "tokencost"}))
        assert data["tool"] == "tokencost"
        assert data["group_by"] == ["project", "model"]
        assert data["omitted_rows"] == 0
        assert data["unpriced_models"] == {"nobody": 1}
        assert set(data["total"]) == set(DATA_FIELDS)
        first = data["rows"][0]
        assert {"project", "model"} <= set(first)
        assert first["project"].startswith("D:\\work\\")  # JSON 保留完整路徑

    def test_costs_rounded_and_numeric(self, report: Report) -> None:
        total = report_dict(report, {})["total"]
        assert total["cost_total"] == pytest.approx(0.2)
        assert isinstance(total["requests"], int)

    def test_non_ascii_kept_readable(self, report: Report) -> None:
        assert "中文專案" in render_json(report, {})


class TestCsv:
    def test_header_rows_and_no_total_line(self, report: Report) -> None:
        buf = io.StringIO()
        write_csv(report, buf)
        assert buf.getvalue().count("\r\n") == 4  # 標題 + 3 列，沒有合計列
        rows = list(csv.DictReader(io.StringIO(buf.getvalue())))
        assert list(rows[0]) == ["project", "model", *DATA_FIELDS]
        assert len(rows) == 3
        nobody = next(r for r in rows if r["model"] == "nobody")
        assert (nobody["unpriced_requests"], nobody["cost_total"]) == ("1", "0.000000")

    def test_custom_line_terminator(self, report: Report) -> None:
        buf = io.StringIO()
        write_csv(report, buf, lineterminator="\n")
        assert "\r" not in buf.getvalue()


# ---------------------------------------------------------------- 命中率、快取省下、session


def test_format_percent_and_savings() -> None:
    assert format_percent(None) == "—"
    assert format_percent(0.8754) == "87.5%"
    assert format_savings(Totals(requests=1, unpriced_requests=1)) == "—"
    assert format_savings(Totals(requests=1, cache_savings=1234.5)) == "1,234.50"


def test_table_has_cache_columns() -> None:
    rt = RateTable.from_toml(TEST_RATES_TOML)
    rep = build_report([usage("a", inp=10_000, cr=90_000)], rt, ("project",))
    header, *_, total = render_table(rep).splitlines()
    for col in ("命中率", "快取省下", "快取寫入", "快取讀取"):
        assert col in header
    assert "90.0%" in total


def test_json_has_savings_rate_and_top_sessions(report: Report) -> None:
    data = report_dict(report, {}, top_sessions=1)
    assert len(data["top_sessions"]) == 1
    session = data["top_sessions"][0]
    assert {"source", "session", "project", "models", "first_at", "last_at", "duration_seconds", "cost_total"} <= set(
        session
    )
    assert session["first_at"].endswith("+00:00")
    assert "savings_rate" in data


def test_csv_empty_hit_rate_when_no_prompt() -> None:
    rt = RateTable.from_toml(TEST_RATES_TOML)
    rep = build_report([Usage(None, "claude", 0.0, "p", "m-exact", "s", 0, 5, 0, 0, 0, 0)], rt, ("model",))
    buf = io.StringIO()
    write_csv(rep, buf)
    row = next(csv.DictReader(io.StringIO(buf.getvalue())))
    assert row["cache_hit_rate"] == ""
