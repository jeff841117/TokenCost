"""費率表：格式驗證、模型比對、計價、長上下文、預設檔案與優先順序。"""

from __future__ import annotations

import copy
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from tests.conftest import TEST_RATES_TOML
from tokencost.rates import (
    BUNDLED_NAME,
    ModelRates,
    RateLayer,
    RatesError,
    RateTable,
    bundled_rates_text,
    parse_layer,
    resolve_rates,
    user_rates_path,
)

BASE_MODEL = {"input": 1.0, "output": 2.0, "cache_write_5m": 3.0, "cache_write_1h": 4.0, "cache_read": 0.5}
CHECKED = datetime(2027, 1, 1, 12, tzinfo=UTC).timestamp()  # 下面的官方價是這一天查的


OPUS_1 = '[models."claude-opus-5-5"]\ninput = 1\noutput = 1\ncache_write = 1\ncache_read = 1\n'
OPUS_2 = '[models."claude-opus-5-5"]\ninput = 2\noutput = 2\ncache_write = 2\ncache_read = 2\n'
OPUS_4 = '[models."claude-opus-5-5"]\ninput = 4\noutput = 4\ncache_write = 4\ncache_read = 4\n'
MY_MODEL = '[models."my-model"]\ninput = 3\noutput = 3\ncache_write = 3\ncache_read = 3\n'


def found(rt: RateTable, model: str, ts: float | None = None) -> ModelRates:
    rates = rt.lookup(model, ts)
    assert rates is not None, model
    return rates


def table(**models: Any) -> dict[str, Any]:
    return {"models": models or {"m": dict(BASE_MODEL)}}


@pytest.fixture
def rt() -> RateTable:
    return RateTable.from_toml(TEST_RATES_TOML)


# ---------------------------------------------------------------- 驗證


def _with(field: str, value: Any) -> dict[str, Any]:
    model = dict(BASE_MODEL)
    model[field] = value
    return table(m=model)


@pytest.mark.parametrize(
    ("data", "message"),
    [
        (table(m={"input": 1.0}), "缺少欄位：output"),
        (_with("cache_rea", 1.0), "不認得的欄位：cache_rea"),
        (_with("input", -1), "不小於 0"),
        (_with("input", float("nan")), "有限數字"),
        (_with("input", float("inf")), "有限數字"),
        (_with("output", True), "必須是數字"),
        (_with("output", "ten"), "必須是數字"),
        (_with("long_context", "double"), "long_context"),
        (_with("long_context", {"input": 1}), "long_context 缺少欄位"),
        (_with("long_context", {**BASE_MODEL, "extra": 1}), "long_context 有不認得的欄位：extra"),
        (_with("long_context_threshold", 0), "long_context_threshold 必須是正整數"),
        (_with("long_context_threshold", 1.5), "long_context_threshold 必須是正整數"),
        ({**table(), "long_context_threshold": True}, "long_context_threshold 必須是正整數"),
        ({**table(), "long_context_threshold": -5}, "long_context_threshold 必須是正整數"),
        ({**table(), "currency": ""}, "currency"),
        ({**table(), "currency": 3}, "currency"),
        ({**table(), "treshold": 1}, "最上層有不認得的設定：treshold"),
        ({"models": {}}, "至少要有一個"),
        ({"models": "x"}, "models 應該寫成"),
        ({**table(), "replace_defaults": "yes"}, "replace_defaults"),
        ({**table(), "exchange_rates": {"TWD": 0}}, "exchange_rates.TWD 必須大於 0"),
        ({**table(), "exchange_rates": {"TWD": "33"}}, "exchange_rates.TWD 必須是數字"),
        ({**table(), "exchange_rates": {"taiwan": 33}}, "三個英文字母"),
        ({**table(), "exchange_rates": 33}, "exchange_rates 應該是一個區段"),
        ({**table(), "currency": "dollar"}, "三個英文字母"),
        (_with("reasoning", -1), "reasoning"),
        ({}, "至少要有一個"),
        ({"models": {"m": 3}}, "應該是一個區段"),
        ({"models": {" ": dict(BASE_MODEL)}}, "模型名稱不可以是空白"),
    ],
)
def test_invalid_tables_rejected_with_specific_message(data: dict[str, Any], message: str) -> None:
    with pytest.raises(RatesError, match=message):
        RateTable.from_dict(copy.deepcopy(data))


def test_error_message_names_the_model() -> None:
    with pytest.raises(RatesError, match=r'models\."claude-x"\.output'):
        RateTable.from_dict({"models": {"claude-x": {**BASE_MODEL, "output": -1}}})


def test_long_context_same_and_omitted_mean_no_premium() -> None:
    rt = RateTable.from_dict({"models": {"a": {**BASE_MODEL, "long_context": "same"}, "b": dict(BASE_MODEL)}})
    assert found(rt, "a").long_context is None
    assert found(rt, "b").long_context is None


def test_defaults_for_optional_settings() -> None:
    rt = RateTable.from_dict(table())
    assert (rt.currency, rt.threshold) == ("USD", 200_000)


def test_toml_syntax_error() -> None:
    with pytest.raises(RatesError, match="不是正確的 TOML"):
        RateTable.from_toml("[models.x\ninput = 1")


class TestLoad:
    def test_missing_file(self, tmp_path: Path) -> None:
        with pytest.raises(RatesError, match="找不到費率表"):
            RateTable.load(tmp_path / "nope.toml")

    def test_directory(self, tmp_path: Path) -> None:
        with pytest.raises(RatesError, match="資料夾"):
            RateTable.load(tmp_path)

    def test_not_utf8(self, tmp_path: Path) -> None:
        p = tmp_path / "big5.toml"
        p.write_bytes('# 費率\n[models."m"]\n'.encode("big5"))
        with pytest.raises(RatesError, match="UTF-8"):
            RateTable.load(p)

    def test_utf8_bom_accepted(self, tmp_path: Path) -> None:
        p = tmp_path / "bom.toml"
        p.write_text(TEST_RATES_TOML, encoding="utf-8-sig")
        rt = RateTable.load(p)
        assert rt.source == str(p)
        assert len(rt.models) == 3


# ---------------------------------------------------------------- 比對與計價


class TestLookup:
    def test_exact_beats_glob_and_longest_glob_wins(self, rt: RateTable) -> None:
        assert found(rt, "m-exact").pattern == "m-exact"
        assert found(rt, "m-extra").pattern == "m-ex*"
        assert found(rt, "m-other").pattern == "m-*"

    def test_unknown_model(self, rt: RateTable) -> None:
        assert rt.lookup("unknown") is None
        assert rt.cost("unknown", 1, 1, 1, 1, 1) is None

    def test_glob_is_case_sensitive(self, rt: RateTable) -> None:
        assert rt.lookup("M-EXACT") is None


class TestCost:
    def test_each_token_type_priced_separately(self, rt: RateTable) -> None:
        cost = rt.cost("m-exact", 100_000, 1_000_000, 10_000, 20_000, 40_000)
        assert cost == pytest.approx((0.1, 10.0, 0.02, 0.06, 0.02))

    def test_exactly_at_threshold_is_not_long(self, rt: RateTable) -> None:
        cost = rt.cost("m-exact", 50_000, 1_000_000, 50_000, 50_000, 50_000)
        assert cost is not None
        assert cost[1] == pytest.approx(10.0)
        assert not rt.is_long("m-exact", 200_000)

    def test_one_over_threshold_reprices_whole_request_including_output(self, rt: RateTable) -> None:
        cost = rt.cost("m-exact", 50_000, 1_000_000, 50_000, 50_000, 50_001)
        assert cost == pytest.approx((5.0, 1000.0, 10.0, 15.0, 2.50005))
        assert rt.is_long("m-exact", 200_001)

    def test_long_request_without_long_rates_uses_base(self, rt: RateTable) -> None:
        cost = rt.cost("m-other", 300_000, 0, 0, 0, 0)
        assert cost is not None
        assert cost[0] == pytest.approx(2.1)

    def test_per_model_threshold_overrides_global(self) -> None:
        long_rates = {k: v * 10 for k, v in BASE_MODEL.items()}
        rt = RateTable.from_dict(
            {
                "long_context_threshold": 200_000,
                "models": {
                    "small": {**BASE_MODEL, "long_context_threshold": 100_000, "long_context": long_rates},
                    "big": {**BASE_MODEL, "long_context": long_rates},
                },
            }
        )
        assert rt.is_long("small", 150_000)
        assert not rt.is_long("big", 150_000)
        assert rt.cost("small", 150_000, 0, 0, 0, 0) == pytest.approx((1.5, 0, 0, 0, 0))
        assert rt.cost("big", 150_000, 0, 0, 0, 0) == pytest.approx((0.15, 0, 0, 0, 0))

    def test_unknown_model_uses_global_threshold_for_long_flag(self, rt: RateTable) -> None:
        assert rt.is_long("nobody", 200_001)


# ---------------------------------------------------------------- 內建費率表與優先順序


class TestBundled:
    def test_loads_and_has_expected_settings(self) -> None:
        rt = RateTable.bundled()
        assert rt.source == BUNDLED_NAME
        assert (rt.currency, rt.threshold) == ("USD", 200_000)

    @pytest.mark.parametrize(
        ("model", "prices"),
        [
            # 官方公開牌價（2027-01-01）：輸入、輸出、快取寫入 5m、1h、快取讀取
            ("claude-opus-5-6", (4, 20, 5, 8, 0.20)),
            ("claude-sonnet-5-6", (2, 10, 2.5, 4, 0.10)),
            ("claude-opus-4-5-20251101", (5, 25, 6.25, 10, 0.50)),
            ("claude-opus-5-5", (4, 20, 5, 8, 0.20)),
            ("claude-fable-5-2", (8, 40, 10, 16, 0.20)),
            ("claude-sonnet-5-5", (2, 10, 2.5, 4, 0.10)),
            ("claude-opus-4-8", (5, 25, 6.25, 10, 0.50)),
            ("claude-haiku-4-5-20251001", (1, 5, 1.25, 2, 0.10)),
        ],
    )
    def test_official_claude_prices(self, model: str, prices: tuple[float, ...]) -> None:
        b = found(RateTable.bundled(), model, CHECKED).base
        assert (b.input, b.output, b.cache_write_5m, b.cache_write_1h, b.cache_read) == pytest.approx(prices)

    def test_claude_4_6_and_later_have_no_long_context_premium_except_haiku_5_5(self) -> None:
        rt = RateTable.bundled()
        for model in ("claude-opus-5-5", "claude-fable-5-2", "claude-sonnet-5-5", "claude-opus-4-6"):
            assert found(rt, model).long_context is None, model
        assert found(rt, "claude-haiku-5-5").long_context is not None

    @pytest.mark.parametrize(
        ("model", "threshold", "base_input", "long_input"),
        [("claude-haiku-5-5", 100_000, 0.10, 0.50), ("gpt-6.2-sol", 272_000, 2.0, 4.0)],
    )
    def test_official_threshold_boundary(
        self, model: str, threshold: int, base_input: float, long_input: float
    ) -> None:
        rt = RateTable.bundled()
        at, over = rt.cost(model, threshold, 0, 0, 0, 0), rt.cost(model, threshold + 1, 0, 0, 0, 0)
        assert at is not None
        assert over is not None
        assert at[0] == pytest.approx(threshold * base_input / 1e6)  # 剛好等於門檻不加價
        assert over[0] == pytest.approx((threshold + 1) * long_input / 1e6)
        assert (rt.is_long(model, threshold), rt.is_long(model, threshold + 1)) == (False, True)

    @pytest.mark.parametrize(
        ("model", "inp", "expected"),
        [
            ("claude-haiku-5-5", 150_000, 0.0775),  # 超過 10 萬：150,000 × 0.50 ＋ 1,000 × 2.50（每百萬）
            ("gpt-6.2-sol", 250_000, 0.51),  # 未超過 27.2 萬：250,000 × 2 ＋ 1,000 × 10
        ],
    )
    def test_cost_between_official_and_global_threshold(self, model: str, inp: int, expected: float) -> None:
        cost = RateTable.bundled().cost(model, inp, 1_000, 0, 0, 0)
        assert cost is not None
        assert sum(cost) == pytest.approx(expected)

    def test_every_gpt_model_with_long_rates_uses_openai_threshold(self) -> None:
        rt = RateTable.bundled()
        premium = [m for m in rt.models if m.pattern.startswith("gpt-") and m.long_context is not None]
        assert premium
        assert {m.pattern: rt.threshold_for(m) for m in premium} == {m.pattern: 272_000 for m in premium}

    def test_bundled_text_is_valid_toml_with_comments(self) -> None:
        text = bundled_rates_text()
        assert text.lstrip().startswith("#")
        RateTable.from_toml(text)


class TestResolve:
    def _write(self, path: Path, body: str) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
        return path

    def test_layers_stack_in_order(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        assert resolve_rates(None).sources == [BUNDLED_NAME]
        user = self._write(user_rates_path(), OPUS_1)
        env = self._write(tmp_path / "env.toml", OPUS_2)
        cli1 = self._write(tmp_path / "a.toml", MY_MODEL)
        cli2 = self._write(tmp_path / "b.toml", OPUS_4)
        monkeypatch.setenv("TOKENCOST_RATES", str(env))
        rt = resolve_rates([str(cli1), str(cli2)])
        assert rt.sources == [BUNDLED_NAME, str(user), str(env), str(cli1), str(cli2)]
        opus = found(rt, "claude-opus-5-5")
        assert (opus.base.input, opus.source) == (4, str(cli2))  # 最後一層勝出
        assert found(rt, "my-model").source == str(cli1)
        assert found(rt, "claude-sonnet-5-5").source == BUNDLED_NAME  # 沒覆寫的照用內建
        assert resolve_rates(str(cli1)).sources[-1] == str(cli1)  # 也接受單一路徑

    def test_replace_defaults_drops_earlier_layers(self, tmp_path: Path) -> None:
        only = self._write(tmp_path / "only.toml", "replace_defaults = true\n" + MY_MODEL)
        rt = resolve_rates([str(only)])
        assert [m.pattern for m in rt.models] == ["my-model"]
        assert rt.sources == [str(only)]
        assert rt.lookup("claude-opus-5-5") is None

    def test_user_path_is_under_home(self, tmp_path: Path) -> None:
        assert user_rates_path() == tmp_path / "home" / ".tokencost" / "rates.toml"

    def test_explicit_but_missing_file_is_an_error_not_a_silent_fallback(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("TOKENCOST_RATES", str(tmp_path / "missing.toml"))
        with pytest.raises(RatesError, match="找不到費率表"):
            resolve_rates(None)


# ---------------------------------------------------------------- 推理、快取寫入簡寫、分層、匯率


class TestNewFields:
    def test_reasoning_defaults_to_output_and_can_differ(self) -> None:
        rt = RateTable.from_dict({"models": {"a": dict(BASE_MODEL), "b": {**BASE_MODEL, "reasoning": 9.0}}})
        assert found(rt, "a").base.reasoning == 2.0
        assert found(rt, "b").base.reasoning == 9.0
        # 輸出 1,000,000 其中推理 400,000：600,000 × 2 與 400,000 × 9（每百萬）
        priced, _ = rt.price("b", 0, 1_000_000, 400_000, 0, 0, 0)
        assert priced is not None
        assert (priced[1], priced[2]) == pytest.approx((1.2, 3.6))

    def test_cache_write_shorthand(self) -> None:
        model = {"input": 1, "output": 2, "cache_read": 0.1, "cache_write": 1.5}
        rt = RateTable.from_dict({"models": {"a": model, "b": {**model, "cache_write_1h": 4}}})
        assert (found(rt, "a").base.cache_write_5m, found(rt, "a").base.cache_write_1h) == (1.5, 1.5)
        assert (found(rt, "b").base.cache_write_5m, found(rt, "b").base.cache_write_1h) == (1.5, 4)

    def test_missing_cache_write_explains_shorthand(self) -> None:
        with pytest.raises(RatesError, match="cache_write"):
            RateTable.from_dict({"models": {"a": {"input": 1, "output": 2, "cache_read": 0.1, "cache_write_5m": 1}}})

    def test_savings_are_cache_tokens_at_input_price_minus_actual(self) -> None:
        rt = RateTable.from_toml(TEST_RATES_TOML)
        # m-exact：輸入 1、寫 5m 2、寫 1h 3、讀 0.5（每百萬）
        priced, _ = rt.price("m-exact", 0, 0, 0, 10_000, 0, 100_000)  # 低於 20 萬，一般費率
        assert priced is not None
        assert priced[6] == pytest.approx((110_000 * 1 - 10_000 * 2 - 100_000 * 0.5) / 1e6)
        priced, _ = rt.price("m-exact", 0, 0, 0, 1_000, 0, 0)  # 只有寫入：加價，省下的是負的
        assert priced is not None
        assert priced[6] < 0

    def test_unpriced_model_still_reports_long_context(self) -> None:
        rt = RateTable.from_toml(TEST_RATES_TOML)
        assert rt.price("nobody", 300_000, 0, 0, 0, 0, 0) == (None, True)


class TestLayers:
    def _layer(self, source: str, **data: Any) -> RateLayer:
        return parse_layer(data, source)

    def test_later_layer_overrides_threshold_and_exchange(self) -> None:
        base = self._layer("base", models={"a": dict(BASE_MODEL)}, exchange_rates={"TWD": 30, "JPY": 150})
        over = self._layer("over", long_context_threshold=100_000, exchange_rates={"TWD": 33})
        rt = RateTable.from_layers([base, over])
        assert rt.threshold == 100_000
        assert rt.exchange_rates == {"TWD": 33, "JPY": 150}
        assert rt.sources == ["base", "over"]

    def test_currency_conflict_requires_replace_defaults(self) -> None:
        base = self._layer("base", models={"a": dict(BASE_MODEL)}, exchange_rates={"TWD": 33})
        twd = self._layer("twd", currency="TWD", models={"b": dict(BASE_MODEL)})
        with pytest.raises(RatesError, match="replace_defaults"):
            RateTable.from_layers([base, twd])
        twd_only = self._layer("twd", currency="TWD", replace_defaults=True, models={"b": dict(BASE_MODEL)})
        rt = RateTable.from_layers([base, twd_only])
        assert (rt.currency, rt.exchange_rates, [m.pattern for m in rt.models]) == ("TWD", {}, ["b"])

    def test_empty_result_is_an_error(self) -> None:
        with pytest.raises(RatesError, match="至少要有一個"):
            RateTable.from_layers([self._layer("x", replace_defaults=True)])


class TestExchange:
    def test_rates(self) -> None:
        rt = RateTable.bundled()
        assert rt.exchange_rate("USD") == 1.0
        assert rt.exchange_rate("twd") == 33.0
        assert rt.exchange_rate("TWD", 31.5) == 31.5

    def test_same_currency_with_override_is_an_error(self) -> None:
        with pytest.raises(RatesError, match="不需要 --exchange-rate"):
            RateTable.bundled().exchange_rate("USD", 30)

    def test_missing_rate_explains_how_to_fix(self) -> None:
        with pytest.raises(RatesError, match="--exchange-rate"):
            RateTable.bundled().exchange_rate("JPY")


class TestBundledCoverage:
    @pytest.mark.parametrize(
        ("model", "prices"),
        [
            # OpenAI 官方價（2027-01-01）：輸入、輸出、寫 5m（30 分鐘）、寫 1h（12 小時）、讀
            ("gpt-6.3-astra", (8, 40, 10, 20, 0.40)),
            ("gpt-6.2-sol", (2, 10, 2.5, 5, 0.10)),
            ("gpt-5.6-sol", (5, 30, 6.25, 12.5, 0.50)),
            ("gpt-5.6-luna", (0.2, 1.2, 0.25, 0.5, 0.02)),
            ("gpt-5.4", (2.5, 15, 2.5, 2.5, 0.25)),
            # 帶日期的名稱通常和不帶日期的同價；第一版 gpt-4o 例外，官方單獨標價（2026-08-12 的價格頁）
            ("gpt-4o-2024-08-06", (2.5, 10, 2.5, 2.5, 1.25)),
            ("gpt-4o-2024-05-13", (5, 15, 5, 5, 5)),
            # Gemini 官方價（2027-01-01）：沒有寫入費，寫入照輸入價
            ("gemini-4-carbon", (4, 20, 4, 4, 0.20)),
            ("gemini-3.6-flash", (1.5, 7.5, 1.5, 1.5, 0.15)),
            ("gemini-3.1-pro-preview-customtools", (2, 12, 2, 2, 0.20)),
            # DeepSeek 官方價（尖峰，2027-01-01）
            ("deepseek-flash", (0.30, 1.20, 0.30, 0.30, 0.006)),
            ("deepseek-v4-flash-vision-exp", (0.30, 1.20, 0.30, 0.30, 0.006)),
            ("deepseek-v4-pro", (1.32, 3.96, 1.32, 1.32, 0.044)),
        ],
    )
    def test_official_prices(self, model: str, prices: tuple[float, ...]) -> None:
        b = found(RateTable.bundled(), model, CHECKED).base
        assert (b.input, b.output, b.cache_write_5m, b.cache_write_1h, b.cache_read) == pytest.approx(prices)
        assert b.reasoning == b.output

    def test_long_context_where_official(self) -> None:
        rt = RateTable.bundled()
        assert found(rt, "gemini-3.1-pro-preview").long_context is not None
        assert found(rt, "gpt-6.3-astra").long_context is not None
        assert found(rt, "gemini-4-carbon").long_context is None
        assert found(rt, "gpt-5.3-codex").long_context is None
