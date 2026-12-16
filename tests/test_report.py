"""彙總：分組、時區切日、篩選、排序、列數限制、未定價、快取指標、session、幣別。"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest

from tests.conftest import TEST_RATES_TOML
from tokencost.rates import RateTable
from tokencost.report import Filters, Totals, build_report
from tokencost.usage import Usage

CLAUDE, CODEX = "claude", "codex"


def at(s: str) -> float:
    return datetime.fromisoformat(s).replace(tzinfo=UTC).timestamp()


def u(
    when: str = "2026-12-01T03:00:00",
    project: str = "D:\\p\\alpha",
    model: str = "m-exact",
    source: str = CLAUDE,
    inp: int = 1_000_000,
    out: int = 0,
    cr: int = 0,
    session: str = "s1",
    reasoning: int = 0,
    cw5: int = 0,
) -> Usage:
    return Usage(None, source, at(when), project, model, session, inp, out, reasoning, cw5, 0, cr)


@pytest.fixture
def rt() -> RateTable:
    return RateTable.from_toml(TEST_RATES_TOML)


USAGES = [
    u("2026-12-01T03:00:00", inp=100_000),  # 台灣 12-01 11:00，0.1 元
    u("2026-12-01T16:30:00", "D:\\p\\beta", inp=0, out=100_000),  # 台灣 12-02 00:30，1.0 元
    u("2026-12-31T20:00:00", "D:\\p\\beta", "m-other", CODEX, inp=100_000),  # 台灣 2027-01-01，0.7 元
    u("2026-12-05T00:00:00", model="mystery", inp=5),  # 沒有費率
]


def rows(report_rows: list[tuple[tuple[str, ...], Totals]]) -> dict[tuple[str, ...], Totals]:
    return dict(report_rows)


class TestGrouping:
    def test_default_date_project_model(self, rt: RateTable) -> None:
        rep = build_report(USAGES, rt)
        assert [k for k, _ in rep.rows] == [
            ("2026-12-01", "D:\\p\\alpha", "m-exact"),
            ("2026-12-02", "D:\\p\\beta", "m-exact"),
            ("2026-12-05", "D:\\p\\alpha", "mystery"),
            ("2027-01-01", "D:\\p\\beta", "m-other"),
        ]
        assert rep.total.requests == 4
        assert rep.total.cost_total == pytest.approx(0.1 + 1.0 + 0.7)

    def test_month_and_source(self, rt: RateTable) -> None:
        rep = build_report(USAGES, rt, ("month", "source"))
        got = {k: t.requests for k, t in rep.rows}
        assert got == {("2026-12", CLAUDE): 3, ("2027-01", CODEX): 1}

    def test_utc_offset_moves_day_boundary(self, rt: RateTable) -> None:
        one = [u("2026-12-01T16:30:00")]
        assert build_report(one, rt, ("date",)).rows[0][0] == ("2026-12-02",)
        assert build_report(one, rt, ("date",), utc_offset=timedelta(0)).rows[0][0] == ("2026-12-01",)
        assert build_report(one, rt, ("date",), utc_offset=timedelta(hours=-5)).rows[0][0] == ("2026-12-01",)

    @pytest.mark.parametrize(
        ("when", "day"),
        [
            ("2026-12-01T15:59:59.999", "2026-12-01"),
            ("2026-12-01T16:00:00", "2026-12-02"),
            ("2026-12-31T16:00:00", "2027-01-01"),
        ],
    )
    def test_taipei_midnight_boundary(self, rt: RateTable, when: str, day: str) -> None:
        assert build_report([u(when)], rt, ("date",)).rows[0][0] == (day,)

    def test_invalid_arguments(self, rt: RateTable) -> None:
        with pytest.raises(ValueError, match="分組"):
            build_report(USAGES, rt, ("weekday",))
        with pytest.raises(ValueError, match="分組"):
            build_report(USAGES, rt, ())
        with pytest.raises(ValueError, match="排序"):
            build_report(USAGES, rt, sort="random")


class TestFilters:
    def test_since_until_inclusive_on_local_dates(self, rt: RateTable) -> None:
        f = Filters(since=date(2026, 12, 2), until=date(2026, 12, 5))
        rep = build_report(USAGES, rt, ("date",), filters=f)
        assert [k for k, _ in rep.rows] == [("2026-12-02",), ("2026-12-05",)]

    def test_project_and_model_substring_case_insensitive(self, rt: RateTable) -> None:
        rep = build_report(USAGES, rt, ("project",), filters=Filters(project="BETA"))
        assert [k for k, _ in rep.rows] == [("D:\\p\\beta",)]
        rep = build_report(USAGES, rt, ("model",), filters=Filters(model="EXACT"))
        assert rep.total.requests == 2

    def test_filter_that_matches_nothing(self, rt: RateTable) -> None:
        rep = build_report(USAGES, rt, filters=Filters(project="zzz"))
        assert rep.rows == []
        assert rep.total.requests == 0


class TestSortAndLimit:
    def test_sort_by_cost_desc(self, rt: RateTable) -> None:
        rep = build_report(USAGES, rt, ("model",), sort="cost")
        assert [k[0] for k, _ in rep.rows] == ["m-exact", "m-other", "mystery"]

    def test_sort_by_requests_and_tokens(self, rt: RateTable) -> None:
        rep = build_report(USAGES, rt, ("project",), sort="requests")
        assert rep.rows[0][0] == ("D:\\p\\alpha",)
        rep = build_report(USAGES, rt, ("project",), sort="tokens")
        assert rep.rows[0][0] == ("D:\\p\\beta",)

    def test_limit_keeps_totals_for_all_rows(self, rt: RateTable) -> None:
        rep = build_report(USAGES, rt, ("date",), sort="cost", limit=1)
        assert len(rep.rows) == 1
        assert rep.omitted_rows == 3
        assert rep.rows[0][0] == ("2026-12-02",)
        assert rep.total.requests == 4

    def test_limit_larger_than_rows(self, rt: RateTable) -> None:
        rep = build_report(USAGES, rt, ("date",), limit=99)
        assert rep.omitted_rows == 0


class TestPricing:
    def test_unpriced_counted_but_not_costed(self, rt: RateTable) -> None:
        rep = build_report(USAGES, rt, ("model",))
        mystery = rows(rep.rows)[("mystery",)]
        assert (mystery.requests, mystery.unpriced_requests, mystery.cost_total) == (1, 1, 0.0)
        assert mystery.fully_unpriced
        assert rep.unpriced_models == {"mystery": 1}
        assert rep.total.unpriced_requests == 1
        assert not rep.total.fully_unpriced

    def test_long_context_counted(self, rt: RateTable) -> None:
        big = [u(inp=150_000, cr=50_001), u(inp=150_000, cr=50_000)]
        rep = build_report(big, rt, ("model",))
        t = rep.rows[0][1]
        assert t.long_context_requests == 1
        # 長上下文那筆：150,000 × 100 + 50,001 × 50；另一筆：150,000 × 1 + 50,000 × 0.5（每百萬）
        assert t.cost_total == pytest.approx(15 + 2.50005 + 0.15 + 0.025)

    def test_cost_breakdown_fields(self, rt: RateTable) -> None:
        usage = Usage(
            None, CLAUDE, at("2026-12-01T00:00:00"), "p", "m-exact", "s", 100_000, 1_000_000, 0, 1_000, 2_000, 3_000
        )
        t = build_report([usage], rt, ("model",)).total
        assert (t.cost_input, t.cost_output) == pytest.approx((0.1, 10.0))
        assert (t.cost_cache_write_5m, t.cost_cache_write_1h, t.cost_cache_read) == pytest.approx(
            (1_000 * 2 / 1e6, 2_000 * 3 / 1e6, 3_000 * 0.5 / 1e6)
        )
        assert t.tokens_total == 1_106_000


# ---------------------------------------------------------------- 快取指標、session、幣別與來源


class TestCacheMetrics:
    def test_hit_rate_savings_and_rate(self, rt: RateTable) -> None:
        # m-exact：輸入 1、寫 5m 2、讀 0.5（每百萬）
        rep = build_report([u(inp=10_000, cr=90_000, cw5=0)], rt, ("model",))
        t = rep.total
        assert t.cache_hit_rate == pytest.approx(0.9)
        assert t.cache_savings == pytest.approx(90_000 * (1 - 0.5) / 1e6)
        assert t.cost_without_cache == pytest.approx(100_000 * 1 / 1e6)
        assert t.savings_rate == pytest.approx(0.45)

    def test_no_prompt_tokens(self) -> None:
        t = Totals()
        assert (t.cache_hit_rate, t.savings_rate) == (None, None)

    def test_reasoning_tracked_and_priced(self) -> None:
        rt = RateTable.from_dict(
            {"models": {"r": {"input": 1, "output": 10, "reasoning": 20, "cache_write": 1, "cache_read": 0.1}}}
        )
        t = build_report([u(model="r", inp=0, out=1_000_000, reasoning=250_000)], rt, ("model",)).total
        assert (t.output, t.reasoning) == (1_000_000, 250_000)
        assert (t.cost_output, t.cost_reasoning) == pytest.approx((7.5, 5.0))
        assert t.cost_total == pytest.approx(12.5)


class TestSessions:
    def test_session_stats(self, rt: RateTable) -> None:
        data = [
            u("2026-12-01T03:00:00", session="a", inp=100_000),
            u("2026-12-01T05:00:00", session="a", model="m-other", inp=10),
            u("2026-12-01T01:00:00", session="a", inp=10),
            u("2026-12-02T00:00:00", session="b", out=1_000_000),
            u("2026-12-02T00:00:00", source=CODEX, session="a", inp=1),  # 不同來源的同名 session 分開算
        ]
        sessions = build_report(data, rt, ("model",)).sessions
        assert [(s.source, s.session) for s in sessions] == [(CLAUDE, "b"), (CLAUDE, "a"), (CODEX, "a")]
        a = sessions[1]
        assert a.duration_seconds == 4 * 3600
        assert a.main_model == "m-exact"
        assert a.models == {"m-exact": 2, "m-other": 1}
        assert a.totals.requests == 3

    def test_group_by_session(self, rt: RateTable) -> None:
        rep = build_report([u(session="x"), u(session="y"), u(session="x")], rt, ("session",))
        assert {k: t.requests for k, t in rep.rows} == {("x",): 2, ("y",): 1}

    def test_first_and_last_timestamps(self, rt: RateTable) -> None:
        rep = build_report(USAGES, rt)
        assert (rep.first_ts, rep.last_ts) == (at("2026-12-01T03:00:00"), at("2026-12-31T20:00:00"))
        assert build_report([], rt).first_ts is None


class TestCurrencyAndSource:
    def test_currency_factor_scales_all_money(self, rt: RateTable) -> None:
        usd = build_report(USAGES, rt, ("model",))
        twd = build_report(USAGES, rt, ("model",), currency_factor=33)
        assert twd.total.cost_total == pytest.approx(usd.total.cost_total * 33)
        assert twd.total.cache_savings == pytest.approx(usd.total.cache_savings * 33)
        assert twd.sessions[0].totals.cost_total == pytest.approx(usd.sessions[0].totals.cost_total * 33)
        assert twd.total.requests == usd.total.requests

    def test_source_filter(self, rt: RateTable) -> None:
        rep = build_report(USAGES, rt, ("source",), filters=Filters(source=CODEX))
        assert [k for k, _ in rep.rows] == [(CODEX,)]


def test_merge_adds_every_field() -> None:
    a = Totals(requests=1, input=2, cost_input=0.5, cache_savings=0.1, reasoning=3)
    b = Totals(requests=2, input=3, cost_input=0.25, cache_savings=0.2, reasoning=4)
    a.merge(b)
    assert (a.requests, a.input, a.cost_input, a.reasoning) == (3, 5, 0.75, 7)
    assert a.cache_savings == pytest.approx(0.3)
