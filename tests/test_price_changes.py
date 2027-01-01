"""依日期生效的價格：調價的界線、時區、跨調價日的報表、沒有時間的用量、舊格式費率檔、寫錯的設定。"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from tests.conftest import SAMPLE_RATES_TOML, TEST_RATES_TOML, Writer, claude_line
from tokencost import cli
from tokencost.audit import audit
from tokencost.metrics import request_cost
from tokencost.rates import ModelRates, RatesError, RateTable, user_rates_path
from tokencost.report import build_report
from tokencost.usage import Usage
from tokencost.watch import ROLLING, compute_status

MILLION = 1_000_000
OLD = {"input": 1, "output": 10, "cache_write": 1, "cache_read": 0.1}
NEW = {"effective_from": date(2027, 1, 1), "input": 2, "output": 20, "cache_write": 2.5, "cache_read": 0.2}
LONG = {"input": 10, "output": 100, "cache_write": 10, "cache_read": 1}
LONG_NEW = {"input": 20, "output": 200, "cache_write": 20, "cache_read": 2}
TWD_OFFSET = timedelta(hours=8)


def ts(text: str) -> float:
    """沒寫時區時是 UTC。"""
    when = datetime.fromisoformat(text)
    return (when if when.tzinfo else when.replace(tzinfo=UTC)).timestamp()


def table(*changes: dict[str, Any], **model: Any) -> RateTable:
    return RateTable.from_dict({"models": {"m": {**OLD, **model, "price_changes": list(changes)}}})


def found(rt: RateTable, model: str, when: float | None = None) -> ModelRates:
    rates = rt.lookup(model, when)
    assert rates is not None, model
    return rates


def prices(m: ModelRates) -> tuple[float, ...]:
    b = m.base
    return (b.input, b.output, b.cache_write_5m, b.cache_write_1h, b.cache_read)


def usage(when: str, model: str = "m", inp: int = MILLION, out: int = 0) -> Usage:
    return Usage(None, "claude", ts(when), "p", model, "s", inp, out, 0, 0, 0, 0)


@pytest.fixture
def run(capsys: pytest.CaptureFixture[str]) -> Callable[..., Any]:
    def _run(*args: str) -> Any:
        assert cli.main(list(args)) == 0
        return capsys.readouterr().out

    return _run


# ---------------------------------------------------------------- 界線與時區


class TestBoundary:
    @pytest.mark.parametrize(
        ("when", "expected"),
        [
            ("2026-12-31T23:59:59.999", 1.0),  # 前一刻：舊價
            ("2027-01-01T00:00:00", 2.0),  # 當下：新價
            ("2027-01-01T00:00:01", 2.0),  # 之後：新價
        ],
    )
    def test_just_before_at_and_after(self, when: str, expected: float) -> None:
        cost = table(NEW).cost("m", MILLION, 0, 0, 0, 0, ts(when))
        assert cost is not None
        assert cost[0] == pytest.approx(expected)

    def test_every_price_field_changes_together(self) -> None:
        rt = table(NEW)
        args = ("m", MILLION, MILLION, 400_000, MILLION, 0, MILLION)
        before, _ = rt.price(*args, ts("2026-12-31T23:59:59"))
        after, _ = rt.price(*args, ts("2027-01-01"))
        assert before is not None
        assert after is not None
        # 輸入、輸出（60 萬）、推理（40 萬）、寫 5m、寫 1h、讀、因快取省下（200 萬快取 token 照輸入價 − 寫入 − 讀取）
        assert before == pytest.approx((1, 6, 4, 1, 0, 0.1, 2 * 1 - 1 - 0.1))
        assert after == pytest.approx((2, 12, 8, 2.5, 0, 0.2, 2 * 2 - 2.5 - 0.2))

    def test_several_changes_in_any_order(self) -> None:
        later = {**NEW, "effective_from": date(2027, 6, 1), "input": 3}
        rt = table(later, NEW)  # 檔案裡先寫晚的那次也沒關係
        times = ("2026-06-01", "2027-01-01", "2027-05-31T23:59:59", "2027-06-01", "2030-01-01")
        assert [found(rt, "m", ts(t)).base.input for t in times] == [1, 2, 2, 3, 3]

    @pytest.mark.parametrize(
        ("effective_from", "boundary"),
        [
            (date(2027, 1, 1), "2027-01-01T00:00:00+00:00"),  # 只有日期：UTC 的 00:00
            (datetime(2027, 1, 1, 6, 30), "2027-01-01T06:30:00+00:00"),  # 沒寫時區：UTC
            (datetime(2027, 1, 1, tzinfo=timezone(timedelta(hours=-8))), "2027-01-01T08:00:00+00:00"),
            (datetime(2027, 1, 1, tzinfo=timezone(TWD_OFFSET)), "2026-12-31T16:00:00+00:00"),
        ],
    )
    def test_time_zone_of_effective_from(self, effective_from: date, boundary: str) -> None:
        rt = table({**NEW, "effective_from": effective_from})
        assert found(rt, "m", ts(boundary) - 1).base.input == 1
        assert found(rt, "m", ts(boundary)).base.input == 2

    def test_toml_dates_with_and_without_offset(self) -> None:
        text = """
[models."m"]
input = 1
output = 10
cache_write = 1
cache_read = 0.1
[[models."m".price_changes]]
effective_from = 2027-01-01
input = 2
output = 20
cache_write = 2
cache_read = 0.2
[[models."m".price_changes]]
effective_from = 2027-06-01T00:00:00-08:00
input = 3
output = 30
cache_write = 3
cache_read = 0.3
"""
        rt = RateTable.from_toml(text)
        times = ("2027-01-01T00:00:00", "2027-06-01T07:59:59", "2027-06-01T08:00:00")
        assert [found(rt, "m", ts(t)).base.input for t in times] == [2, 2, 3]

    def test_wildcard_models_change_too(self) -> None:
        rt = RateTable.from_dict({"models": {"m-*": {**OLD, "price_changes": [NEW]}}})
        assert found(rt, "m-x", ts("2026-12-31")).base.input == 1
        assert found(rt, "m-x", ts("2027-01-01")).base.input == 2


class TestLongContext:
    def test_long_rates_change_and_threshold_is_inherited(self) -> None:
        rt = table({**NEW, "long_context": LONG_NEW}, long_context=LONG, long_context_threshold=100_000)
        assert rt.cost("m", 150_000, 0, 0, 0, 0, ts("2026-12-31")) == pytest.approx((1.5, 0, 0, 0, 0))
        assert rt.cost("m", 150_000, 0, 0, 0, 0, ts("2027-01-01")) == pytest.approx((3.0, 0, 0, 0, 0))
        assert rt.cost("m", 100_000, 0, 0, 0, 0, ts("2027-01-01")) == pytest.approx((0.2, 0, 0, 0, 0))

    def test_change_can_move_the_threshold_or_drop_the_premium(self) -> None:
        moved = {**NEW, "long_context": LONG_NEW, "long_context_threshold": 300_000}
        rt = table(moved, long_context=LONG, long_context_threshold=100_000)
        before, after = ts("2026-12-31"), ts("2027-01-01")
        assert (rt.is_long("m", 150_000, before), rt.is_long("m", 150_000, after)) == (True, False)
        dropped = table({**NEW, "long_context": "same"}, long_context=LONG)
        assert dropped.cost("m", 300_000, 0, 0, 0, 0, after) == pytest.approx((0.6, 0, 0, 0, 0))

    def test_forgetting_long_context_is_an_error(self) -> None:
        with pytest.raises(RatesError, match=r"price_changes 第 1 段 缺少 long_context"):
            table(NEW, long_context=LONG)


# ---------------------------------------------------------------- 報表、稽核、監控


USAGES = [
    usage("2026-12-31T15:00:00"),  # 台灣 12-31 23:00：舊價 1
    usage("2026-12-31T23:59:59"),  # 台灣 01-01 07:59:59：舊價 1
    usage("2027-01-01T00:00:00"),  # 台灣 01-01 08:00：新價 2
    usage("2027-01-02T00:00:00", out=100_000),  # 新價 2 ＋ 輸出 0.1 × 20 ＝ 4
]


class TestAcrossTheChange:
    def test_report_uses_each_price_for_its_own_period(self) -> None:
        rep = build_report(USAGES, table(NEW), ("date",), utc_offset=TWD_OFFSET)
        assert {k[0]: round(t.cost_total, 6) for k, t in rep.rows} == {
            "2026-12-31": 1,
            "2027-01-01": 3,  # 同一個台灣日期裡，早上 8 點前後價格不同
            "2027-01-02": 4,
        }
        assert rep.total.cost_total == pytest.approx(8)
        assert rep.sessions[0].totals.cost_total == pytest.approx(8)

    @pytest.mark.parametrize("hours", [-12, 0, 8, 14])
    def test_report_time_zone_never_changes_the_total(self, hours: int) -> None:
        rep = build_report(USAGES, table(NEW), ("date",), utc_offset=timedelta(hours=hours))
        assert rep.total.cost_total == pytest.approx(8)

    def test_audit_and_request_cost_agree_with_the_report(self) -> None:
        rt = table(NEW)
        assert [request_cost(rt, u) for u in USAGES] == pytest.approx([1, 1, 2, 4])
        assert audit(USAGES, rt).cost_total == pytest.approx(8)

    def test_watch_uses_the_price_at_request_time(self) -> None:
        status = compute_status(USAGES[1:3], table(NEW), now=ts("2027-01-01T00:30:00"), window=3600, mode=ROLLING)
        assert status.totals.cost_total == pytest.approx(3)

    def test_cli_report_with_bundled_prices(self, run: Callable[..., Any], write: Writer) -> None:
        path = write(
            "usage.csv",
            [
                "timestamp,model,input_tokens,output_tokens,cache_read_tokens",
                "2026-12-31T23:59:59Z,gemini-3.8-flash,1000000,100000,1000000",  # 0.75 ＋ 0.375 ＋ 0.075 ＝ 1.2
                "2027-01-01T00:00:00Z,gemini-3.8-flash,1000000,100000,1000000",  # 全部加倍 ＝ 2.4
                "2027-01-01T00:00:01Z,gemini-3.6-flash,1000000,100000,1000000",  # 2.4
            ],
        )
        data = json.loads(run("report", "--input", str(path), "--by", "model", "--format", "json"))
        assert {r["model"]: r["cost_total"] for r in data["rows"]} == pytest.approx(
            {"gemini-3.8-flash": 3.6, "gemini-3.6-flash": 2.4}
        )
        assert data["total"]["cost_total"] == pytest.approx(6.0)


# ---------------------------------------------------------------- 沒有時間的用量


class TestWithoutTime:
    def test_calling_without_a_time_uses_the_earliest_price(self) -> None:
        rt = table(NEW)
        assert rt.cost("m", MILLION, 0, 0, 0, 0) == pytest.approx((1, 0, 0, 0, 0))
        assert found(rt, "m").base.input == 1

    @pytest.mark.parametrize(
        ("name", "lines"),
        [
            (
                "claude.jsonl",
                [
                    claude_line(mid="a", rid="a", inp=MILLION, out=0, cw5=0, cw1h=0, cr=0, model="m"),
                    claude_line(mid="b", rid="b", inp=MILLION, out=0, cw5=0, cw1h=0, cr=0, model="m", ts=None),
                ],
            ),
            (
                "api.jsonl",
                [
                    '{"id":"a","model":"m","created":1796083200,"usage":{"prompt_tokens":1000000}}',  # 2026-12-01
                    '{"id":"b","model":"m","usage":{"prompt_tokens":1000000}}',
                ],
            ),
            ("usage.csv", ["timestamp,model,input_tokens", "2026-12-01T00:00:00Z,m,1000000", ",m,1000000"]),
        ],
    )
    def test_records_without_time_are_reported_not_priced(
        self, run: Callable[..., Any], write: Writer, tmp_path: Path, name: str, lines: list[str]
    ) -> None:
        rates = tmp_path / "rates.toml"
        rates.write_text(
            '[models."m"]\ninput = 1\noutput = 10\ncache_write = 1\ncache_read = 0.1\n'
            '[[models."m".price_changes]]\neffective_from = 2027-01-01\n'
            "input = 2\noutput = 20\ncache_write = 2\ncache_read = 0.2\n",
            encoding="utf-8",
        )
        out = run("report", "--input", str(write(name, lines)), "--rates", str(rates), "--format", "json")
        data = json.loads(out)
        assert (data["total"]["requests"], data["scan"]["bad_lines"]) == (1, 1)
        assert data["total"]["cost_total"] == pytest.approx(1)

    def test_csv_with_only_a_date_uses_that_days_price(self, run: Callable[..., Any], write: Writer) -> None:
        header = "date,model,input_tokens"
        path = write("d.csv", [header, "2026-12-31,gemini-3.8-flash,1000000", "2027-01-01,gemini-3.8-flash,1000000"])
        data = json.loads(run("report", "--input", str(path), "--by", "date", "--format", "json"))
        assert {r["date"]: r["cost_total"] for r in data["rows"]} == pytest.approx(
            {"2026-12-31": 0.75, "2027-01-01": 1.5}
        )


# ---------------------------------------------------------------- 舊格式費率檔


class TestOldFormat:
    @pytest.mark.parametrize("text", [TEST_RATES_TOML, SAMPLE_RATES_TOML])
    def test_prices_do_not_depend_on_time(self, text: str) -> None:
        rt = RateTable.from_toml(text)
        for m in rt.models:
            assert m.changes == ()
            args = (m.pattern, 250_000, 10_000, 2_000, 3_000, 4_000, 5_000)
            without = rt.price(*args)
            assert without[0] is not None
            assert [rt.price(*args, ts(t)) for t in ("1999-01-01", "2026-12-31", "2027-01-01", "2099-01-01")] == [
                without
            ] * 4

    def test_users_own_price_is_not_mixed_with_bundled_changes(self, run: Callable[..., Any], write: Writer) -> None:
        own = user_rates_path()
        own.parent.mkdir(parents=True)
        own.write_text(
            '[models."gemini-3.8-flash"]\ninput = 5\noutput = 5\ncache_write = 5\ncache_read = 5\n', encoding="utf-8"
        )
        path = write(
            "u.csv",
            [
                "timestamp,model,input_tokens",
                "2026-12-31T00:00:00Z,gemini-3.8-flash,1000000",
                "2027-02-01T00:00:00Z,gemini-3.8-flash,1000000",
            ],
        )
        data = json.loads(run("report", "--input", str(path), "--format", "json"))
        assert [r["cost_total"] for r in data["rows"]] == pytest.approx([5, 5])

    def test_init_rates_copy_keeps_the_changes(self, run: Callable[..., Any]) -> None:
        run("init-rates")
        rt = RateTable.load(user_rates_path())
        assert found(rt, "gemini-3.8-flash", ts("2027-01-01")).base.input == 1.5


# ---------------------------------------------------------------- 寫錯的設定


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        (NEW, r"兩層中括號"),  # 寫成單層中括號
        (["2027-01-01"], r"兩層中括號"),
        ([{k: v for k, v in NEW.items() if k != "effective_from"}], r"第 1 段 缺少欄位：effective_from"),
        ([{**NEW, "effective_from": "2027-01-01"}], r"不要加引號"),
        ([{**NEW, "effective_from": 20270101}], r"effective_from 必須是日期或時間"),
        ([NEW, {**NEW, "input": 3}], r"同一個時間"),
        ([NEW, {**NEW, "effective_from": datetime(2027, 1, 1, tzinfo=UTC)}], r"同一個時間"),
        ([{"effective_from": date(2027, 1, 1), "input": 2}], r"第 1 段 缺少欄位：output"),
        ([NEW, {**NEW, "effective_from": date(2028, 1, 1), "input": -1}], r"第 2 段\.input 必須是不小於 0"),
        ([{**NEW, "price_changes": []}], r"不認得的欄位：price_changes"),
        ([{**NEW, "from": 1}], r"不認得的欄位：from"),
    ],
)
def test_invalid_price_changes_are_rejected(changes: Any, message: str) -> None:
    with pytest.raises(RatesError, match=message) as e:
        RateTable.from_dict({"models": {"m": {**OLD, "price_changes": changes}}})
    assert 'models."m"' in str(e.value)  # 指得出是哪個模型


def test_effective_from_outside_price_changes_is_rejected() -> None:
    with pytest.raises(RatesError, match="不認得的欄位：effective_from"):
        RateTable.from_dict({"models": {"m": {**OLD, "effective_from": date(2027, 1, 1)}}})


# ---------------------------------------------------------------- 內建價格（各家公告與當時的官方價格頁，2027-01-01 查）


class TestBundledChanges:
    @pytest.mark.parametrize(
        ("model", "start", "before", "after"),
        [  # 輸入、輸出、快取寫入 5 分鐘、1 小時、快取讀取
            ("claude-sonnet-5-5", "2026-10-07", (2, 10, 2.5, 4, 0.2), (2, 10, 2.5, 4, 0.1)),
            ("gpt-5.6-sol", "2026-08-21", (5, 30, 6.25, 12.5, 0.5), (4, 20, 5, 10, 0.4)),
            ("gpt-5.6-sol", "2026-12-01", (4, 20, 5, 10, 0.4), (5, 30, 6.25, 12.5, 0.5)),
            ("gpt-5.6-terra", "2026-07-30", (2.5, 15, 3.125, 6.25, 0.25), (2, 12, 2.5, 5, 0.2)),
            ("gpt-5.6-luna", "2026-07-30", (1, 6, 1.25, 2.5, 0.1), (0.2, 1.2, 0.25, 0.5, 0.02)),
            ("gemini-4-carbon", "2026-12-01", (2, 10, 2, 2, 0.1), (4, 20, 4, 4, 0.2)),
            ("gemini-4-argon", "2026-12-01", (2, 10, 2, 2, 0.1), (4, 20, 4, 4, 0.2)),
            ("gemini-3.6-flash", "2026-08-13", (1.5, 7.5, 1.5, 1.5, 0.15), (0.75, 3.75, 0.75, 0.75, 0.075)),
            (
                "deepseek-v4-pro",
                "2026-08-16T16:00",
                (0.435, 0.87, 0.435, 0.435, 0.003625),
                (1.32, 3.96, 1.32, 1.32, 0.044),
            ),
            (
                "deepseek-v4-flash",
                "2026-08-16T16:00",
                (0.14, 0.28, 0.14, 0.14, 0.0028),
                (0.44, 1.32, 0.44, 0.44, 0.014),
            ),
            ("deepseek-v4-flash", "2026-09-10T04:00", (0.44, 1.32, 0.44, 0.44, 0.014), (0.3, 1.2, 0.3, 0.3, 0.006)),
        ],
    )
    def test_past_changes_start_at_the_published_time(
        self, model: str, start: str, before: tuple[float, ...], after: tuple[float, ...]
    ) -> None:
        """以前調過價的模型，舊用量要用當時的價格；只收錄現在的價格會靜靜算錯。"""
        rt = RateTable.bundled()
        assert prices(found(rt, model, ts(start) - 1)) == before
        assert prices(found(rt, model, ts(start))) == after

    @pytest.mark.parametrize(
        ("day", "short", "long"),
        [  # 每次 10 萬輸入、1 萬輸出；超過 272,000 的請求整筆改用長上下文價
            ("2026-08-20", 0.5 + 0.3, 3 + 0.45),
            ("2026-08-21", 0.4 + 0.2, 2.4 + 0.3),
            ("2026-11-30", 0.4 + 0.2, 2.4 + 0.3),
            ("2026-12-01", 0.5 + 0.3, 3 + 0.45),
        ],
    )
    def test_promotion_also_covers_long_requests(self, day: str, short: float, long: float) -> None:
        rt = RateTable.bundled()
        for inp, expected in ((100_000, short), (300_000, long)):
            cost = rt.cost("gpt-5.6-sol", inp, 10_000, 0, 0, 0, ts(day))
            assert cost is not None
            assert sum(cost) == pytest.approx(expected)

    @pytest.mark.parametrize("model", ["gemini-3.8-flash", "gemini-3.6-flash"])
    def test_gemini_flash_doubles_in_2027(self, model: str) -> None:
        rt = RateTable.bundled()
        assert prices(found(rt, model, ts("2026-12-31T23:59:59"))) == (0.75, 3.75, 0.75, 0.75, 0.075)
        assert prices(found(rt, model, ts("2027-01-01T00:00:00"))) == (1.5, 7.5, 1.5, 1.5, 0.15)

    def test_gemini_4_cache_writes_cost_a_quarter_more(self) -> None:
        rt = RateTable.bundled()
        models = [m for m in rt.models if m.pattern.startswith("gemini-4-")]
        assert len(models) == 4
        for m in models:
            old = found(rt, m.pattern, ts("2027-01-11T23:59:59")).base
            new = found(rt, m.pattern, ts("2027-01-12T00:00:00")).base
            assert old.cache_write_5m == old.input
            assert (new.cache_write_5m, new.cache_write_1h) == pytest.approx((old.input * 1.25, old.input * 1.25))
            assert (new.input, new.output, new.reasoning, new.cache_read) == (
                old.input,
                old.output,
                old.reasoning,
                old.cache_read,
            )

    def test_gemini_4_batch_keeps_free_cache_writes(self) -> None:
        """官方：Batch 不在 2027-01-12 的調整內，快取寫入仍照 Batch 的輸入價，不加價。"""
        rt = RateTable.bundled()
        models = [m.pattern for m in rt.models if m.pattern.startswith("gemini-4-")] + ["gemini-helium"]
        for model in models:
            m = found(rt, model, ts("2027-01-12"))
            batch, flex = (m.base.times(m.service_tiers[name]) for name in ("batch", "flex"))
            assert batch.input == pytest.approx(m.base.input / 2)
            assert batch.cache_write_5m == batch.cache_write_1h == pytest.approx(batch.input)
            assert flex.cache_write_5m == pytest.approx(flex.input * 1.25)

    def test_only_announced_models_change(self) -> None:
        changed = {m.pattern for m in RateTable.bundled().models if m.changes}
        assert changed == {
            "claude-sonnet-5-5",
            "gpt-6.2-astra",
            "gpt-6.2-sol",
            "gpt-5.6-sol",
            "gpt-5.6-terra",
            "gpt-5.6-luna",
            "deepseek-v4-flash*",
            "deepseek-v4-pro",
            "gemini-3.8-flash",
            "gemini-3.6-flash",
            "gemini-4-carbon",
            "gemini-4-argon",
            "gemini-4-neon",
            "gemini-4-hydrogen",
            "gemini-helium",
        }


class TestRatesCommand:
    def test_table_lists_each_change_under_its_model(self, run: Callable[..., Any]) -> None:
        lines = run("rates").splitlines()
        i = next(i for i, line in enumerate(lines) if line.startswith("gemini-3.8-flash"))
        assert lines[i].split()[1:3] == ["0.75", "3.75"]
        assert lines[i + 1].split()[:4] == ["2027-01-01", "起", "1.5", "7.5"]
        assert any("以 UTC 計" in line for line in lines)

    def test_json_has_changes_in_utc(self, run: Callable[..., Any], tmp_path: Path) -> None:
        extra = tmp_path / "extra.toml"
        extra.write_text(
            '[models."m"]\ninput = 1\noutput = 1\ncache_write = 1\ncache_read = 1\n'
            '[[models."m".price_changes]]\neffective_from = 2027-01-01T00:00:00-08:00\n'
            "input = 2\noutput = 2\ncache_write = 2\ncache_read = 2\n",
            encoding="utf-8",
        )
        models = {
            m["pattern"]: m for m in json.loads(run("rates", "--rates", str(extra), "--format", "json"))["models"]
        }
        change = models["m"]["price_changes"][0]
        assert (change["effective_from"], change["input"]) == ("2027-01-01T08:00:00+00:00", 2)
        assert models["claude-opus-5-5"]["price_changes"] == []
        assert "2027-01-01 08:00:00 起" in run("rates", "--rates", str(extra))
