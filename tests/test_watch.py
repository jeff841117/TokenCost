"""即時監控：區塊與滾動視窗、預算等級、預估、畫面、迴圈（用假的時鐘與 sleep，不會卡住）。"""

from __future__ import annotations

import io
from datetime import UTC, datetime, timedelta

import pytest

from tokencost.gate import EXIT_INCOMPLETE
from tokencost.rates import RateTable
from tokencost.usage import Usage
from tokencost.watch import (
    BLOCK,
    EXIT_OVER_BUDGET,
    OK,
    OVER,
    ROLLING,
    WARN,
    WindowStatus,
    compute_status,
    current_block,
    enable_ansi,
    floor_hour,
    lookback_seconds,
    render_status,
    run_watch,
)

RT = RateTable.from_dict(
    {
        "long_context_threshold": 10_000_000,
        "models": {"m": {"input": 1, "output": 10, "cache_write": 1, "cache_read": 0.1}},
    }
)
H = 3600.0
T0 = datetime(2026, 12, 1, 1, 0, tzinfo=UTC).timestamp()  # 台灣時間 09:00
OFFSET = timedelta(hours=8)


def u(t: float, inp: int = 1_000_000, model: str = "m") -> Usage:
    """t：相對 T0 的秒數；預設每筆 1 美元（100 萬輸入 × 1）。"""
    return Usage(None, "claude", T0 + t, "p", model, "s", inp, 0, 0, 0, 0, 0)


class TestBlocks:
    def test_floor_hour(self) -> None:
        assert floor_hour(T0 + 1_799) == T0

    def test_block_starts_at_the_hour_of_first_request(self) -> None:
        start, last_end = current_block([T0 + 1_800, T0 + 2 * H], T0 + 3 * H, 5 * H)
        assert (start, last_end) == (T0, None)

    def test_new_block_after_window_expires(self) -> None:
        ts = [T0, T0 + 4 * H, T0 + 5.5 * H, T0 + 6 * H]
        start, last_end = current_block(ts, T0 + 7 * H, 5 * H)
        assert start == T0 + 5 * H  # 第二個區塊從 05:30 那一筆所在的整點開始
        assert last_end == T0 + 5 * H

    def test_no_active_block(self) -> None:
        start, last_end = current_block([T0, T0 + H], T0 + 6 * H, 5 * H)
        assert start is None
        assert last_end == T0 + 5 * H
        assert current_block([], T0, 5 * H) == (None, None)

    def test_future_requests_are_ignored(self) -> None:
        assert current_block([T0 + 10 * H], T0, 5 * H) == (None, None)

    def test_lookback(self) -> None:
        assert lookback_seconds(ROLLING, 2 * H) == 2 * H
        assert lookback_seconds(BLOCK, 5 * H) == 24 * H
        assert lookback_seconds(BLOCK, 10 * H) == 40 * H


class TestStatus:
    def test_block_status_with_projection(self) -> None:
        data = [u(0), u(30 * 60), u(60 * 60)]  # 09:00、09:30、10:00 各 1 美元
        s = compute_status(data, RT, now=T0 + H, window=5 * H, budget=10)
        assert (s.start, s.end) == (T0, T0 + 5 * H)
        assert s.totals.cost_total == pytest.approx(3)
        assert s.remaining == 4 * H
        assert s.burn_per_minute == pytest.approx(3 / 60)
        assert s.projected_at_end == pytest.approx(3 + 3 / 60 * 240)
        assert s.budget_hit_at == pytest.approx(T0 + H + 7 / (3 / 60) * 60)
        assert s.level == OK

    def test_budget_not_reached_before_reset(self) -> None:
        s = compute_status([u(0)], RT, now=T0 + H, window=5 * H, budget=100)
        assert s.budget_hit_at is None  # 照這個速度，重置前不會用完

    @pytest.mark.parametrize(("budget", "level"), [(10, OK), (3.5, WARN), (3, OVER), (None, OK)])
    def test_levels(self, budget: float | None, level: str) -> None:
        s = compute_status([u(0), u(60), u(120)], RT, now=T0 + 600, window=5 * H, budget=budget, warn_ratio=0.8)
        assert s.level == level

    def test_budget_used_up_exactly_counts_as_over(self) -> None:
        data = [u(i, inp=100_000) for i in range(10)]  # 10 次 0.1 元，浮點數加起來是 0.9999999999999999
        s = compute_status(data, RT, now=T0 + 60, window=5 * H, budget=1)
        assert s.totals.cost_total < 1
        assert (s.level, s.budget_hit_at) == (OVER, None)
        text = render_status(s, "USD", OFFSET)
        assert "⛔ 已超過預算！" in text
        assert "會達到預算" not in text

    def test_rolling_window(self) -> None:
        data = [u(0), u(2 * H), u(3 * H)]
        s = compute_status(data, RT, now=T0 + 3.5 * H, window=2 * H, mode=ROLLING)
        assert s.totals.requests == 2
        assert s.end is None
        assert s.remaining is None
        assert s.projected_at_end is None

    def test_no_active_block_has_zero_totals(self) -> None:
        s = compute_status([u(0)], RT, now=T0 + 6 * H, window=5 * H, budget=5)
        assert s.start is None
        assert s.totals.requests == 0
        assert s.last_block_end == T0 + 5 * H

    def test_currency_factor_and_unpriced(self) -> None:
        s = compute_status([u(0), u(10, model="nobody")], RT, now=T0 + 60, window=5 * H, currency_factor=33)
        assert s.totals.cost_total == pytest.approx(33)
        assert s.totals.unpriced_requests == 1

    def test_burn_rate_needs_spend(self) -> None:
        s = WindowStatus(BLOCK, 5 * H, T0, T0)
        assert (s.burn_per_minute, s.budget_hit_at, s.used_ratio) == (None, None, None)


class TestRender:
    def _status(self, budget: float | None = 3.5) -> WindowStatus:
        return compute_status([u(0), u(60), u(120)], RT, now=T0 + 600, window=5 * H, budget=budget)

    def test_text(self) -> None:
        text = render_status(self._status(), "USD", OFFSET, interval=10)
        assert "5 小時區塊（對齊訂閱額度重置）" in text
        assert "09:00 開始 → 14:00 重置" in text
        assert "$3.00 ／ 預算 $3.50" in text
        assert "⚠ 已用掉預算的 85.7%" in text
        assert "每 10 秒更新" in text
        assert "\x1b[" not in text

    def test_color_and_over_budget(self) -> None:
        text = render_status(self._status(budget=2), "USD", OFFSET, color=True)
        assert "⛔ 已超過預算！" in text
        assert "\x1b[1;31m" in text

    def test_without_budget_and_without_block(self) -> None:
        assert "沒有設定預算" in render_status(self._status(budget=None), "USD", OFFSET)
        idle = compute_status([u(0)], RT, now=T0 + 6 * H, window=5 * H)
        assert "目前沒有進行中的區塊" in render_status(idle, "USD", OFFSET)

    def test_rolling_header(self) -> None:
        s = compute_status([u(0)], RT, now=T0 + 60, window=2 * H, mode=ROLLING)
        assert "最近 2 小時（滾動視窗）" in render_status(s, "TWD", OFFSET)


class TestLoop:
    def test_once_returns_budget_status(self) -> None:
        over = compute_status([u(0)], RT, now=T0 + 60, window=5 * H, budget=0.5)
        out = io.StringIO()
        code = run_watch(lambda now: over, lambda s: "畫面", interval=10, once=True, out=out)
        assert code == EXIT_OVER_BUDGET
        assert out.getvalue() == "畫面\n"
        fine = compute_status([u(0)], RT, now=T0 + 60, window=5 * H, budget=50)
        assert run_watch(lambda now: fine, lambda s: "x", interval=10, once=True, out=io.StringIO()) == 0

    @pytest.mark.parametrize(
        ("budget", "problems", "allow", "code"),
        [
            (50, [], False, 0),
            (50, ["缺一"], False, EXIT_INCOMPLETE),
            (50, ["缺一"], True, 0),
            (0.5, ["缺一"], False, EXIT_OVER_BUDGET),  # 補齊資料只會更多
            (None, ["缺一"], False, 0),  # 沒有預算就沒有東西要判斷
        ],
    )
    def test_once_with_incomplete_data(
        self,
        capsys: pytest.CaptureFixture[str],
        budget: float | None,
        problems: list[str],
        allow: bool,
        code: int,
    ) -> None:
        status = compute_status([u(0)], RT, now=T0 + 60, window=5 * H, budget=budget)
        status.problems, status.allow_incomplete = problems, allow
        got = run_watch(lambda now: status, lambda s: "x", interval=10, once=True, out=io.StringIO())
        assert got == code
        assert ("缺一" in capsys.readouterr().err) is (code == EXIT_INCOMPLETE)

    def test_loop_refreshes_until_ctrl_c(self) -> None:
        calls: list[float] = []
        sleeps: list[float] = []
        clock = iter([100.0, 110.0, 120.0])

        def snapshot(now: float) -> WindowStatus:
            calls.append(now)
            return WindowStatus(BLOCK, 5 * H, now, None)

        def fake_sleep(seconds: float) -> None:
            sleeps.append(seconds)
            if len(sleeps) == 3:
                raise KeyboardInterrupt

        out = io.StringIO()
        code = run_watch(
            snapshot,
            lambda s: f"t={s.now:g}",
            interval=7,
            once=False,
            clear=True,
            out=out,
            sleep=fake_sleep,
            clock=lambda: next(clock),
        )
        assert code == 0
        assert calls == [100.0, 110.0, 120.0]
        assert sleeps == [7, 7, 7]
        text = out.getvalue()
        assert text.count("\x1b[H\x1b[2J") == 3
        assert "t=120" in text
        assert "已停止監控" in text

    def test_enable_ansi_is_false_for_non_terminals(self) -> None:
        assert enable_ansi(io.StringIO()) is False
