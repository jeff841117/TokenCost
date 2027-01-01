"""浪費與異常診斷：三種規則的判斷、估算浪費的算法、去重、輸出格式。"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from tokencost.audit import (
    CACHE_BREAK,
    CONTEXT_BLOAT,
    LOOP,
    AuditConfig,
    audit,
    audit_dict,
    render_audit_markdown,
    render_audit_table,
)
from tokencost.rates import RateTable
from tokencost.usage import Usage

# 數字好算的費率：輸入 1、輸出 10、快取寫入 1.25、快取讀取 0.1（每百萬），門檻 1000 萬（不會碰到長上下文）
RT = RateTable.from_dict(
    {
        "long_context_threshold": 10_000_000,
        "models": {"m": {"input": 1, "output": 10, "cache_write": 1.25, "cache_read": 0.1}},
    }
)


def at(seconds: float) -> float:
    return datetime(2026, 12, 1, 1, 0, tzinfo=UTC).timestamp() + seconds


def u(
    t: float,
    inp: int = 100,
    out: int = 500,
    cw: int = 0,
    cr: int = 0,
    session: str = "s1",
    model: str = "m",
    cw1h: int = 0,
) -> Usage:
    return Usage(None, "claude", at(t), "D:\\p\\demo", model, session, inp, out, 0, cw, cw1h, cr)


def kinds(result: object) -> list[str]:
    return [f.kind for f in result.findings]  # type: ignore[attr-defined]


# ---------------------------------------------------------------- 快取失效


class TestCacheBreak:
    def test_drop_to_zero_after_idle(self) -> None:
        data = [u(0, cw=50_000), u(30, cr=50_000, cw=1_000), u(30 + 600, inp=100, cw=51_000)]  # 停了 10 分鐘
        result = audit(data, RT)
        breaks = result.of(CACHE_BREAK)
        assert len(breaks) == 1
        f = breaks[0]
        assert f.data["previous_cache_tokens"] == 51_000
        assert f.data["cache_read_tokens"] == 0
        assert f.data["rebuilt_tokens"] == 51_000
        assert "閒置 10 分鐘" in f.detail
        # 51,000 個 token 以快取寫入 1.25 計價，若命中快取只要 0.1
        assert f.waste == pytest.approx(51_000 * (1.25 - 0.1) / 1e6)

    def test_rebuilt_without_idle_says_content_changed(self) -> None:
        data = [u(0, cw=50_000), u(10, cr=50_000), u(20, inp=50_100)]
        f = audit(data, RT).of(CACHE_BREAK)[0]
        assert "前面的內容" in f.detail
        assert f.waste == pytest.approx(50_000 * (1 - 0.1) / 1e6)

    def test_one_hour_cache_uses_one_hour_ttl(self) -> None:
        data = [u(0, cw1h=50_000), u(600, cw1h=50_000)]  # 停 10 分鐘，但寫的是 1 小時快取
        assert "前面的內容" in audit(data, RT).of(CACHE_BREAK)[0].detail

    @pytest.mark.parametrize(
        ("source", "model", "long_cache", "lifetime"),
        [
            ("claude", "m", False, 5 * 60),
            ("claude", "m", True, 60 * 60),
            ("codex", "m", False, 30 * 60),
            ("codex", "m", True, 12 * 60 * 60),
            ("api", "gpt-x", False, 30 * 60),  # API 回應紀錄看模型名稱判斷是哪一家
            ("api", "openai/gpt-x", True, 12 * 60 * 60),
            ("api", "claude-x", False, 5 * 60),
        ],
    )
    def test_idle_reason_depends_on_the_cache_lifetime_of_each_provider(
        self, source: str, model: str, long_cache: bool, lifetime: int
    ) -> None:
        rates = RateTable.from_dict({"models": {model: {"input": 1, "output": 1, "cache_write": 1, "cache_read": 0.1}}})
        first = u(0, cw1h=50_000) if long_cache else u(0, cw=50_000)
        for gap, reason in ((lifetime, "前面的內容"), (lifetime + 1, "閒置")):
            data = [x._replace(source=source, model=model) for x in (first, u(gap, inp=50_100))]
            assert reason in audit(data, rates).of(CACHE_BREAK)[0].detail

    @pytest.mark.parametrize(
        "data",
        [
            [u(0, cw=50_000), u(10, cr=50_000, cw=500)],  # 正常命中
            [u(0, cw=50_000), u(10, cr=30_000)],  # 下降，但沒有低於一半
            [u(0, cw=5_000), u(10, inp=5_000)],  # 快取太小，不判斷
            [u(0, cw=50_000), u(10, inp=2_000)],  # 內容變短（壓縮或清除），不是快取問題
        ],
    )
    def test_not_flagged(self, data: list[Usage]) -> None:
        assert audit(data, RT).of(CACHE_BREAK) == []

    def test_sessions_are_independent(self) -> None:
        data = [u(0, cw=50_000, session="a"), u(10, inp=50_100, session="b")]
        assert audit(data, RT).of(CACHE_BREAK) == []


# ---------------------------------------------------------------- Context 膨脹


class TestContextBloat:
    def test_grouped_per_session_with_capped_waste(self) -> None:
        data = [u(0, inp=50_000), u(10, inp=150_000), u(20, inp=0, cr=300_000), u(30, inp=200_000, session="other")]
        result = audit(data, RT, config=AuditConfig(context_threshold=100_000))
        bloat = sorted(result.of(CONTEXT_BLOAT), key=lambda f: f.session)
        assert [(f.session, f.requests) for f in bloat] == [("other", 1), ("s1", 2)]
        s1 = bloat[1]
        assert s1.data["peak_input_tokens"] == 300_000
        # 150,000 輸入壓到 100,000：省 50,000 × 1；300,000 快取讀取壓到 100,000：省 200,000 × 0.1
        assert s1.waste == pytest.approx((50_000 * 1 + 200_000 * 0.1) / 1e6)
        assert "2 次請求的輸入超過 100,000" in s1.detail

    def test_threshold_is_configurable(self) -> None:
        data = [u(0, inp=150_000)]
        assert audit(data, RT, config=AuditConfig(context_threshold=200_000)).of(CONTEXT_BLOAT) == []
        assert len(audit(data, RT).of(CONTEXT_BLOAT)) == 1  # 預設 10 萬


# ---------------------------------------------------------------- 疑似死循環


class TestLoop:
    def test_identical_outputs_repeated(self) -> None:
        data = [u(0, out=800), u(60, out=432), u(120, out=432), u(180, out=432), u(240, out=900)]
        loops = audit(data, RT).of(LOOP)
        assert len(loops) == 1
        f = loops[0]
        assert f.requests == 3
        assert "輸出完全相同" in f.detail
        per = 100 * 1 / 1e6 + 432 * 10 / 1e6
        assert f.waste == pytest.approx(2 * per)  # 第一次不算浪費

    def test_short_identical_outputs_ignored(self) -> None:
        data = [u(t * 60, out=5) for t in range(5)]  # 輸出太短，本來就容易一樣
        assert audit(data, RT).of(LOOP) == []

    def test_rapid_low_output_burst(self) -> None:
        normal = [u(t * 30, out=1_000 + t) for t in range(5)]
        burst = [u(1_000 + t * 3, out=50 + t) for t in range(20)]  # 60 秒內 20 次、輸出很短
        loops = audit(normal + burst, RT).of(LOOP)
        assert len(loops) == 1
        assert loops[0].requests == 20
        assert "20 次請求集中在" in loops[0].detail

    def test_rapid_but_productive_is_fine(self) -> None:
        data = [u(t * 3, out=2_000 + t) for t in range(20)]
        assert audit(data, RT).of(LOOP) == []

    def test_custom_loop_thresholds(self) -> None:
        data = [u(t * 10, out=100 + t) for t in range(6)]
        cfg = AuditConfig(loop_window=60, loop_min_requests=5, loop_max_output=200)
        assert len(audit(data, RT, config=cfg).of(LOOP)) == 1


# ---------------------------------------------------------------- 合計與輸出


def _mixed() -> list[Usage]:
    return [
        u(0, cw=150_000),
        u(700, inp=150_100),  # 快取失效（閒置）＋ Context 膨脹
        *[u(1_000 + t * 60, out=432) for t in range(3)],  # 重複輸出
        u(5_000, model="unknown", inp=10),
    ]


def test_total_waste_counts_each_request_once_and_never_exceeds_its_cost() -> None:
    result = audit(_mixed(), RT)
    assert set(kinds(result)) == {CACHE_BREAK, CONTEXT_BLOAT, LOOP}
    by_kind = {k: w for k, _, _, w in result.kind_summary()}
    assert result.waste_total <= sum(by_kind.values()) + 1e-12
    assert result.waste_total <= result.cost_total
    assert result.unpriced_requests == 1
    assert result.requests == 6
    assert result.sessions == 1


def test_currency_factor_and_filters() -> None:
    usd = audit(_mixed(), RT)
    twd = audit(_mixed(), RT, currency_factor=33)
    assert twd.waste_total == pytest.approx(usd.waste_total * 33)
    from tokencost.report import Filters

    assert audit(_mixed(), RT, filters=Filters(model="unknown")).requests == 1


def test_no_findings() -> None:
    result = audit([u(0), u(60, out=700)], RT)
    assert result.findings == []
    assert "沒有發現" in render_audit_table(result, "USD", timedelta(hours=8))
    assert "沒有發現" in render_audit_markdown(result, "USD", timedelta(hours=8))


def test_renderers() -> None:
    result = audit(_mixed(), RT)
    table = render_audit_table(result, "USD", timedelta(hours=8), top=5)
    for word in ("稽核範圍", "快取失效", "Context 膨脹", "疑似死循環", "合計（同一次請求只算一次）", "建議："):
        assert word in table
    assert "2026-12-01 09:11" in table  # 以 UTC+8 顯示時間
    md = render_audit_markdown(result, "USD", timedelta(hours=8))
    assert md.startswith("## TokenCost 稽核報告")
    assert "**建議**" in md
    data = audit_dict(result, {"tool": "tokencost"}, timedelta(hours=8))
    assert data["config"]["context_threshold"] == 100_000
    assert {s["kind"] for s in data["summary"]} == {CACHE_BREAK, CONTEXT_BLOAT, LOOP}
    assert data["findings"][0]["waste"] >= data["findings"][-1]["waste"]
    assert set(data["advice"]) == {CACHE_BREAK, CONTEXT_BLOAT, LOOP}
    json.dumps(data)
