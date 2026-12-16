"""費率表：讀取並驗證 TOML 費率表、分層覆寫、依模型名稱找費率、計價、幣別換算。

費率單位一律是「每百萬 token 的金額」，幣別由 ``currency`` 決定（預設 USD）。

費率表是分層疊起來的，後面的覆寫前面的（以模型名稱為單位）：

1. 套件內建的預設費率表
2. 使用者自己的費率表 ``~/.tokencost/rates.toml``（``tokencost init-rates`` 產生）
3. 環境變數 ``TOKENCOST_RATES`` 指定的檔案
4. 命令列 ``--rates 檔案``（可以重複指定，依序疊上去）

某一層寫了 ``replace_defaults = true`` 時，捨棄前面所有層的模型，只用這一層以後的。
"""

from __future__ import annotations

import fnmatch
import math
import os
import re
import tomllib
from collections.abc import Sequence
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path

PRICE_FIELDS = ("input", "output", "reasoning", "cache_write_5m", "cache_write_1h", "cache_read")
PRICE_KEYS = frozenset((*PRICE_FIELDS, "cache_write"))
MODEL_KEYS = PRICE_KEYS | {"long_context", "long_context_threshold"}
TOP_LEVEL_KEYS = frozenset(("currency", "long_context_threshold", "models", "exchange_rates", "replace_defaults"))
DEFAULT_THRESHOLD = 200_000
DEFAULT_CURRENCY = "USD"
SAME = "same"
RATES_ENV = "TOKENCOST_RATES"
BUNDLED_NAME = "(內建預設費率表)"
PER_TOKENS = 1_000_000
CURRENCY_RE = re.compile(r"[A-Z]{3}")


class RatesError(Exception):
    """費率表有問題。訊息會直接顯示給使用者，要指出是哪一個模型的哪一項。"""


@dataclass(frozen=True)
class Prices:
    input: float
    output: float
    reasoning: float  # 推理 token 的價格；沒寫時等於 output
    cache_write_5m: float
    cache_write_1h: float
    cache_read: float


@dataclass(frozen=True)
class ModelRates:
    pattern: str
    base: Prices
    long_context: Prices | None  # None：長上下文不加價，沿用一般費率
    threshold: int | None  # None：使用費率表最上層的門檻
    source: str = BUNDLED_NAME  # 這個模型的價格來自哪一層


Priced = tuple[float, float, float, float, float, float, float]
"""(輸入, 輸出（不含推理）, 推理, 快取寫入 5m, 快取寫入 1h, 快取讀取, 因快取省下) 的金額。"""


# ---------------------------------------------------------------- 驗證


def _is_glob(pattern: str) -> bool:
    return any(c in pattern for c in "*?[")


def _check_number(value: object, where: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RatesError(f"{where} 必須是數字，目前是 {value!r}")
    if not math.isfinite(value) or value < 0:
        raise RatesError(f"{where} 必須是不小於 0 的有限數字，目前是 {value!r}")
    return float(value)


def _check_threshold(value: object, where: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise RatesError(f"{where} 必須是正整數，目前是 {value!r}")
    return value


def _check_currency(value: object, where: str) -> str:
    if not isinstance(value, str) or not CURRENCY_RE.fullmatch(value.strip().upper()):
        raise RatesError(f'{where} 必須是三個英文字母的幣別代碼，例如 "USD"，目前是 {value!r}')
    return value.strip().upper()


def _parse_prices(raw: dict[str, object], where: str, allowed: frozenset[str]) -> Prices:
    unknown = sorted(set(raw) - allowed)
    if unknown:
        raise RatesError(f"{where} 有不認得的欄位：{', '.join(unknown)}（可用的欄位：{', '.join(sorted(allowed))}）")
    missing = [f for f in ("input", "output", "cache_read") if f not in raw]
    shared = raw.get("cache_write")
    cache_write: dict[str, object] = {}
    for f in ("cache_write_5m", "cache_write_1h"):
        if f in raw:
            cache_write[f] = raw[f]
        elif shared is not None:
            cache_write[f] = shared
        else:
            missing.append(f"{f}（或用 cache_write 同時設定 5m 與 1h）")
    if missing:
        raise RatesError(f"{where} 缺少欄位：{', '.join(missing)}")
    output = _check_number(raw["output"], f"{where}.output")
    return Prices(
        input=_check_number(raw["input"], f"{where}.input"),
        output=output,
        reasoning=_check_number(raw["reasoning"], f"{where}.reasoning") if "reasoning" in raw else output,
        cache_write_5m=_check_number(cache_write["cache_write_5m"], f"{where}.cache_write_5m"),
        cache_write_1h=_check_number(cache_write["cache_write_1h"], f"{where}.cache_write_1h"),
        cache_read=_check_number(raw["cache_read"], f"{where}.cache_read"),
    )


def _parse_model(pattern: str, raw: object, source: str) -> ModelRates:
    where = f'models."{pattern}"'
    if not pattern.strip():
        raise RatesError("模型名稱不可以是空白")
    if not isinstance(raw, dict):
        raise RatesError(f"{where} 應該是一個區段（例如 input = 3.0 這樣的欄位）")
    base = _parse_prices(raw, where, MODEL_KEYS)
    long_raw = raw.get("long_context", SAME)
    long_context: Prices | None
    if long_raw == SAME:
        long_context = None
    elif isinstance(long_raw, dict):
        long_context = _parse_prices(long_raw, f"{where}.long_context", PRICE_KEYS)
    else:
        raise RatesError(f'{where}.long_context 要寫 "same"（不加價），或另寫一個 [{where}.long_context] 區段')
    threshold = None
    if "long_context_threshold" in raw:
        threshold = _check_threshold(raw["long_context_threshold"], f"{where}.long_context_threshold")
    return ModelRates(pattern, base, long_context, threshold, source)


@dataclass
class RateLayer:
    """一份費率表檔案的內容（還沒和其他層合併）。"""

    source: str
    models: list[ModelRates] = field(default_factory=list)
    currency: str | None = None
    threshold: int | None = None
    exchange_rates: dict[str, float] = field(default_factory=dict)
    replace_defaults: bool = False


def parse_layer(data: dict[str, object], source: str) -> RateLayer:
    try:
        return _parse_layer(data, source)
    except RatesError as e:
        raise RatesError(f"{source}：{e}") from None


def _parse_layer(data: dict[str, object], source: str) -> RateLayer:
    unknown = sorted(set(data) - TOP_LEVEL_KEYS)
    if unknown:
        raise RatesError(
            f"最上層有不認得的設定：{', '.join(unknown)}（可用的設定：{', '.join(sorted(TOP_LEVEL_KEYS))}）"
        )
    layer = RateLayer(source)
    if "currency" in data:
        layer.currency = _check_currency(data["currency"], "currency")
    if "long_context_threshold" in data:
        layer.threshold = _check_threshold(data["long_context_threshold"], "long_context_threshold")
    replace = data.get("replace_defaults", False)
    if not isinstance(replace, bool):
        raise RatesError(f"replace_defaults 必須是 true 或 false，目前是 {replace!r}")
    layer.replace_defaults = replace
    rates = data.get("exchange_rates", {})
    if not isinstance(rates, dict):
        raise RatesError("exchange_rates 應該是一個區段，例如 [exchange_rates] 底下寫 TWD = 33.0")
    for code, value in rates.items():
        cur = _check_currency(code, f"exchange_rates.{code}")
        rate = _check_number(value, f"exchange_rates.{code}")
        if rate <= 0:
            raise RatesError(f"exchange_rates.{code} 必須大於 0，目前是 {value!r}")
        layer.exchange_rates[cur] = rate
    raw_models = data.get("models", {})
    if not isinstance(raw_models, dict):
        raise RatesError('models 應該寫成 [models."模型名稱"] 區段')
    layer.models = [_parse_model(str(pattern), raw, source) for pattern, raw in raw_models.items()]
    return layer


def _toml(text: str, source: str) -> dict[str, object]:
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise RatesError(f"{source} 不是正確的 TOML 格式：{e}") from None


def load_layer(path: str | Path) -> RateLayer:
    p = Path(path)
    # Windows 開資料夾會回報 Permission denied，先檢查才能給出正確的訊息
    if p.is_dir():
        raise RatesError(f"費率表路徑是資料夾，不是檔案：{p}")
    try:
        raw = p.read_bytes()
    except FileNotFoundError:
        raise RatesError(f"找不到費率表：{p}") from None
    except OSError as e:
        raise RatesError(f"無法讀取費率表 {p}：{e.strerror or e}") from None
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise RatesError(f"費率表 {p} 不是 UTF-8 編碼的文字檔") from None
    return parse_layer(_toml(text, str(p)), str(p))


def bundled_layer() -> RateLayer:
    return parse_layer(_toml(bundled_rates_text(), BUNDLED_NAME), BUNDLED_NAME)


# ---------------------------------------------------------------- 費率表


class RateTable:
    def __init__(
        self,
        models: list[ModelRates],
        threshold: int = DEFAULT_THRESHOLD,
        currency: str = DEFAULT_CURRENCY,
        sources: Sequence[str] = (BUNDLED_NAME,),
        exchange_rates: dict[str, float] | None = None,
    ) -> None:
        self.models = models
        self.threshold = threshold
        self.currency = currency
        self.sources = list(sources)
        self.exchange_rates = dict(exchange_rates or {})
        self._exact = {m.pattern: m for m in models if not _is_glob(m.pattern)}
        # 萬用字元規則：越長（越具體）越優先；同長度依費率表裡的順序
        self._globs = sorted((m for m in models if _is_glob(m.pattern)), key=lambda m: -len(m.pattern))
        self._cache: dict[str, tuple[ModelRates | None, int]] = {}

    @property
    def source(self) -> str:
        """顯示用：所有來源，依套用順序。"""
        return " → ".join(self.sources)

    # ---------------------------------------------------------------- 建立

    @classmethod
    def from_layers(cls, layers: Sequence[RateLayer]) -> RateTable:
        models: dict[str, ModelRates] = {}
        currency = DEFAULT_CURRENCY
        threshold = DEFAULT_THRESHOLD
        exchange: dict[str, float] = {}
        sources: list[str] = []
        for i, layer in enumerate(layers):
            if layer.replace_defaults:
                models.clear()
                sources.clear()
            if layer.currency and layer.currency != currency:
                if i > 0 and not layer.replace_defaults and models:
                    raise RatesError(
                        f"{layer.source}：幣別 {layer.currency} 和前面的費率表（{currency}）不同，不能混在一起；"
                        "要整份改用這個幣別，請加上 replace_defaults = true"
                    )
                currency = layer.currency
                exchange.clear()  # 匯率是相對於舊幣別的，換幣別後作廢
            if layer.threshold is not None:
                threshold = layer.threshold
            exchange.update(layer.exchange_rates)
            for m in layer.models:
                models.pop(m.pattern, None)  # 覆寫時移到最後，讓同長度萬用字元的優先順序跟著新的一層
                models[m.pattern] = m
            sources.append(layer.source)
        if not models:
            names = "、".join(layer.source for layer in layers) or "費率表"
            raise RatesError(f'{names}：至少要有一個 [models."模型名稱"] 區段')
        return cls(list(models.values()), threshold, currency, sources, exchange)

    @classmethod
    def from_dict(cls, data: dict[str, object], source: str = "費率表") -> RateTable:
        """只用這一份內容建立費率表（不疊內建預設值）。"""
        return cls.from_layers([parse_layer(data, source)])

    @classmethod
    def from_toml(cls, text: str, source: str = "費率表") -> RateTable:
        return cls.from_layers([parse_layer(_toml(text, source), source)])

    @classmethod
    def load(cls, path: str | Path) -> RateTable:
        """只用這一個檔案建立費率表（不疊內建預設值）。"""
        return cls.from_layers([load_layer(path)])

    @classmethod
    def bundled(cls) -> RateTable:
        return cls.from_layers([bundled_layer()])

    # ---------------------------------------------------------------- 查價

    def lookup(self, model: str) -> ModelRates | None:
        """完全相同的名稱優先，其次是最長（最具體）的萬用字元規則。找不到回傳 None。"""
        return self._resolve(model)[0]

    def _resolve(self, model: str) -> tuple[ModelRates | None, int]:
        hit = self._cache.get(model)
        if hit is None:
            found = self._exact.get(model)
            if found is None:
                found = next((m for m in self._globs if fnmatch.fnmatchcase(model, m.pattern)), None)
            limit = found.threshold if found is not None and found.threshold is not None else self.threshold
            hit = self._cache[model] = (found, limit)
        return hit

    def threshold_for(self, rates: ModelRates | None) -> int:
        if rates is not None and rates.threshold is not None:
            return rates.threshold
        return self.threshold

    def is_long(self, model: str, total_input: int) -> bool:
        """單次請求的輸入（含快取讀寫）「超過」門檻才算長上下文；剛好等於不算。"""
        return total_input > self._resolve(model)[1]

    def price(
        self, model: str, inp: int, out: int, reasoning: int, cw5: int, cw1h: int, cr: int
    ) -> tuple[Priced | None, bool]:
        """回傳（各項金額, 是否長上下文）。找不到模型費率時金額為 None。

        - 長上下文時整筆請求（含輸出）改用 long_context 費率；沒有 long_context 時沿用一般費率。
        - 推理 token 是輸出的一部分：輸出裡的推理部分改用 reasoning 價格。
        - 「因快取省下」＝ 快取讀寫的 token 若都當一般輸入計價的金額 − 實際金額（快取寫入加價時可能是負的）。
        """
        rates, limit = self._resolve(model)
        is_long = inp + cw5 + cw1h + cr > limit
        if rates is None:
            return None, is_long
        p = rates.long_context if (is_long and rates.long_context is not None) else rates.base
        m = PER_TOKENS
        c_cw5 = cw5 * p.cache_write_5m / m
        c_cw1h = cw1h * p.cache_write_1h / m
        c_cr = cr * p.cache_read / m
        savings = (cw5 + cw1h + cr) * p.input / m - c_cw5 - c_cw1h - c_cr
        return (
            inp * p.input / m,
            (out - reasoning) * p.output / m,
            reasoning * p.reasoning / m,
            c_cw5,
            c_cw1h,
            c_cr,
            savings,
        ), is_long

    def cost(self, model: str, inp: int, out: int, cw5: int, cw1h: int, cr: int) -> tuple[float, ...] | None:
        """簡化版：沒有推理 token 時的五項金額（輸入、輸出、寫 5m、寫 1h、讀）。"""
        priced, _ = self.price(model, inp, out, 0, cw5, cw1h, cr)
        if priced is None:
            return None
        return (priced[0], priced[1], priced[3], priced[4], priced[5])

    # ---------------------------------------------------------------- 幣別

    def exchange_rate(self, target: str, override: float | None = None) -> float:
        """費率表幣別 → target 的匯率（1 單位費率表幣別 = 多少 target）。"""
        target = _check_currency(target, "幣別")
        if target == self.currency:
            if override is not None and override != 1:
                raise RatesError(f"--currency {target} 和費率表的幣別相同，不需要 --exchange-rate")
            return 1.0
        if override is not None:
            return override
        rate = self.exchange_rates.get(target)
        if rate is None:
            raise RatesError(
                f"費率表沒有 {self.currency} → {target} 的匯率：請用 --exchange-rate 指定，"
                f"或在費率表 [exchange_rates] 加上 {target} = 匯率"
            )
        return rate


# ---------------------------------------------------------------- 預設檔案位置


def bundled_rates_text() -> str:
    return resources.files("tokencost").joinpath("data", "default_rates.toml").read_text(encoding="utf-8")


def user_rates_path() -> Path:
    return Path.home() / ".tokencost" / "rates.toml"


def resolve_rates(cli_paths: Sequence[str] | str | None = None) -> RateTable:
    """依分層順序疊出要用的費率表。指定了卻讀不到的檔案會直接報錯，不會悄悄略過。"""
    if isinstance(cli_paths, str):
        cli_paths = [cli_paths]
    layers = [bundled_layer()]
    user = user_rates_path()
    if user.is_file():
        layers.append(load_layer(user))
    env = os.environ.get(RATES_ENV, "").strip()
    if env:
        layers.append(load_layer(env))
    layers.extend(load_layer(p) for p in cli_paths or ())
    return RateTable.from_layers(layers)
