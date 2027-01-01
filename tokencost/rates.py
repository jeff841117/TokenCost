"""費率表：讀取並驗證 TOML 費率表、分層覆寫、依模型名稱找費率、計價、幣別換算。

費率單位一律是「每百萬 token 的金額」，幣別由 ``currency`` 決定（預設 USD）。

費率表是分層疊起來的，後面的覆寫前面的（以模型名稱為單位）：

1. 套件內建的預設費率表
2. 使用者自己的費率表 ``~/.tokencost/rates.toml``（``tokencost init-rates`` 產生）
3. 環境變數 ``TOKENCOST_RATES`` 指定的檔案
4. 命令列 ``--rates 檔案``（可以重複指定，依序疊上去）

某一層寫了 ``replace_defaults = true`` 時，捨棄前面所有層的模型，只用這一層以後的。

同一個模型可以有多段價格：模型區段本身是最早的一段，之後每次調價加一個
``[[models."模型".price_changes]]``，用 ``effective_from`` 寫生效時間。計價時依該筆用量的時間選價，
剛好等於生效時間就用新價；沒寫時區的日期一律以 UTC 為準，和報表用哪個時區切日無關。

計價方案（Batch、Flex、Fast、指定美國區…）寫在模型的 ``service_tiers``，值是相對於牌價的倍率。
紀錄用了費率表沒寫倍率的方案時，那一部分以牌價計，並由 :meth:`RateTable.unknown_tiers` 回報，不會悄悄略過。
"""

from __future__ import annotations

import dataclasses
import fnmatch
import hashlib
import json
import math
import os
import re
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from importlib import resources
from pathlib import Path

from .usage import STANDARD

PRICE_FIELDS = ("input", "output", "reasoning", "cache_write_5m", "cache_write_1h", "cache_read")
PRICE_KEYS = frozenset((*PRICE_FIELDS, "cache_write"))
SEGMENT_KEYS = PRICE_KEYS | {"long_context", "long_context_threshold", "service_tiers"}
MODEL_KEYS = SEGMENT_KEYS | {"price_changes"}
CHANGE_KEYS = SEGMENT_KEYS | {"effective_from"}
TIER_KEYS = PRICE_KEYS | {"default"}
TOP_LEVEL_KEYS = frozenset(
    ("currency", "long_context_threshold", "models", "exchange_rates", "replace_defaults", "prices_checked")
)
STALE_AFTER_DAYS = 90  # 查價日期超過這麼久就提醒：各家大約每季都有調價或新模型
OLD_COPY_MODELS = 10  # 至少這麼多模型的價格和內建一樣，才算是整份複本
OLD_COPY_ADVICE = (
    "沒有自己改過任何內容（包括匯率），就把這個檔案改名，直接用內建價格；"
    "有改過，用 tokencost init-rates 新檔名 產生新的範本，只留自己改的模型與匯率，"
    "並保留範本裡那些模型的 long_context_threshold、service_tiers、price_changes"
)
DEFAULT_THRESHOLD = 200_000
DEFAULT_CURRENCY = "USD"
SAME = "same"
RATES_ENV = "TOKENCOST_RATES"
BUNDLED_NAME = "(內建預設費率表)"
PER_TOKENS = 1_000_000
CURRENCY_RE = re.compile(r"[A-Z]{3}")
# API 回應裡的模型名稱常帶日期（gpt-5.1-2025-11-13、claude-opus-4-5-20251101），價格和不帶日期的相同
DATE_SUFFIX = re.compile(r"-(?:\d{4}-\d{2}-\d{2}|\d{8})$")
TIER_RE = re.compile(r"[a-z0-9][a-z0-9_.-]*")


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

    def times(self, other: Prices) -> Prices:
        """逐項相乘（套用方案倍率）。"""
        return Prices(*(getattr(self, f) * getattr(other, f) for f in PRICE_FIELDS))


@dataclass(frozen=True)
class ModelRates:
    pattern: str
    base: Prices
    long_context: Prices | None  # None：長上下文不加價，沿用一般費率
    threshold: int | None  # None：使用費率表最上層的門檻
    source: str = BUNDLED_NAME  # 這個模型的價格來自哪一層
    effective_from: float = -math.inf  # 這一段價格的生效時間（UTC epoch 秒）；最早的一段沒有起點
    service_tiers: Mapping[str, Prices] = field(default_factory=dict)  # 方案名稱 → 各項價格的倍率
    changes: tuple[ModelRates, ...] = ()  # 之後的調價，依生效時間由早到晚；只有最早的一段會有

    def at(self, ts: float | None) -> ModelRates:
        """時間 ts（UTC epoch 秒）適用的那一段價格；剛好等於生效時間就用新價。

        沒給時間時用最早的一段，不用「現在的價格」：同樣的輸入不能因為哪天執行而算出不同的金額。
        """
        current = self
        if ts is not None:
            for change in self.changes:
                if ts < change.effective_from:
                    break
                current = change
        return current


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


def _check_effective_from(value: object, where: str) -> float:
    """生效時間 → UTC epoch 秒。只寫日期時是那一天的 00:00；沒寫時區時以 UTC 為準。"""
    if isinstance(value, datetime):  # datetime 也是 date，要先判斷
        moment = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    elif isinstance(value, date):
        moment = datetime(value.year, value.month, value.day, tzinfo=UTC)
    else:
        raise RatesError(
            f"{where} 必須是日期或時間，例如 2027-01-01 或 2027-01-01T00:00:00-08:00（不要加引號），目前是 {value!r}"
        )
    return moment.timestamp()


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
    first = _parse_segment(pattern, raw, where, MODEL_KEYS, source)
    return dataclasses.replace(first, changes=_parse_changes(first, raw.get("price_changes", []), where))


def _parse_changes(first: ModelRates, raw: object, where: str) -> tuple[ModelRates, ...]:
    if not isinstance(raw, list) or not all(isinstance(item, dict) for item in raw):
        raise RatesError(f"{where}.price_changes 要寫成 [[{where}.price_changes]] 區段（兩層中括號），每次調價一段")
    changes: list[ModelRates] = []
    for n, item in enumerate(raw, start=1):
        at = f"{where}.price_changes 第 {n} 段"
        if "effective_from" not in item:
            raise RatesError(f"{at} 缺少欄位：effective_from（生效日期，例如 2027-01-01）")
        start = _check_effective_from(item["effective_from"], f"{at}的 effective_from")
        change = _parse_segment(first.pattern, item, at, CHANGE_KEYS, first.source)
        # 漏寫長上下文費率會讓調價後的長請求悄悄變便宜，所以要求明確寫出來
        if first.long_context is not None and "long_context" not in item:
            raise RatesError(f'{at} 缺少 long_context：這個模型原本有長上下文加價，請寫出調價後的費率，或寫 "same"')
        threshold = change.threshold if change.threshold is not None else first.threshold
        tiers = change.service_tiers if "service_tiers" in item else first.service_tiers
        changes.append(dataclasses.replace(change, effective_from=start, threshold=threshold, service_tiers=tiers))
    changes.sort(key=lambda c: c.effective_from)
    if len({c.effective_from for c in changes}) != len(changes):
        raise RatesError(f"{where}.price_changes 有兩段的 effective_from 是同一個時間，請只留一段")
    return tuple(changes)


def _parse_segment(
    pattern: str, raw: dict[str, object], where: str, allowed: frozenset[str], source: str
) -> ModelRates:
    base = _parse_prices(raw, where, allowed)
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
    tiers = _parse_tiers(raw.get("service_tiers", {}), f"{where}.service_tiers")
    return ModelRates(pattern, base, long_context, threshold, source, service_tiers=tiers)


def _parse_tiers(raw: object, where: str) -> dict[str, Prices]:
    """方案倍率。值可以是一個數字（所有價格同一個倍率），或 ``{ default = 0.5, cache_read = 1 }`` 逐項指定。"""
    if not isinstance(raw, dict):
        raise RatesError(f"{where} 要寫成 {{ batch = 0.5, fast = 2 }} 這樣的格式")
    tiers: dict[str, Prices] = {}
    for name, value in raw.items():
        at = f"{where}.{name}"
        if not TIER_RE.fullmatch(name) or name == STANDARD:
            raise RatesError(f"{at}：方案名稱只能用小寫英文、數字與 _ . -，而且不能是 {STANDARD}（牌價就是標準方案）")
        if not isinstance(value, dict):
            tiers[name] = Prices(*[_check_number(value, at)] * len(PRICE_FIELDS))
            continue
        unknown = sorted(set(value) - TIER_KEYS)
        if unknown:
            raise RatesError(f"{at} 有不認得的欄位：{', '.join(unknown)}（可用的欄位：{', '.join(sorted(TIER_KEYS))}）")
        if "default" not in value:
            raise RatesError(f"{at} 缺少欄位：default（沒有逐項指定的價格用的倍率）")
        numbers = {k: _check_number(v, f"{at}.{k}") for k, v in value.items()}
        default = numbers["default"]
        output = numbers.get("output", default)
        cache_write = numbers.get("cache_write", default)
        tiers[name] = Prices(
            input=numbers.get("input", default),
            output=output,
            reasoning=numbers.get("reasoning", output),
            cache_write_5m=numbers.get("cache_write_5m", cache_write),
            cache_write_1h=numbers.get("cache_write_1h", cache_write),
            cache_read=numbers.get("cache_read", default),
        )
    return tiers


@dataclass
class RateLayer:
    """一份費率表檔案的內容（還沒和其他層合併）。"""

    source: str
    models: list[ModelRates] = field(default_factory=list)
    currency: str | None = None
    threshold: int | None = None
    exchange_rates: dict[str, float] = field(default_factory=dict)
    replace_defaults: bool = False
    prices_checked: date | None = None  # 這份價格是哪一天查的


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
    checked = data.get("prices_checked")
    if checked is not None:
        if isinstance(checked, datetime) or not isinstance(checked, date):
            raise RatesError(f"prices_checked 必須是日期，例如 2026-12-24（不要加引號），目前是 {checked!r}")
        layer.prices_checked = checked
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
        prices_checked: dict[str, date] | None = None,
        old_copies: list[tuple[str, str]] | None = None,
    ) -> None:
        self.models = models
        self.threshold = threshold
        self.currency = currency
        self.sources = list(sources)
        self.exchange_rates = dict(exchange_rates or {})
        self._exact = {m.pattern: m for m in models if not _is_glob(m.pattern)}
        # 萬用字元規則：越長（越具體）越優先；同長度依費率表裡的順序
        self._globs = sorted((m for m in models if _is_glob(m.pattern)), key=lambda m: -len(m.pattern))
        self.prices_checked = dict(prices_checked or {})  # 來源 → 查價日期（沒寫的來源不在裡面）
        self.old_copies = list(old_copies or [])  # 像是整份舊價目表的來源 → 說明
        self._cache: dict[str, tuple[ModelRates | None, int]] = {}
        self._tier_cache: dict[tuple[str, float, str], tuple[Prices, Prices | None]] = {}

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
        checked: dict[str, date] = {}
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
            if layer.prices_checked is not None:
                checked[layer.source] = layer.prices_checked
        if not models:
            names = "、".join(layer.source for layer in layers) or "費率表"
            raise RatesError(f'{names}：至少要有一個 [models."模型名稱"] 區段')
        used = {m.source for m in models.values()}
        bundled = (
            {m.pattern: {s.base for s in (m, *m.changes)} for m in layers[0].models}
            if sources[0] == BUNDLED_NAME
            else {}
        )
        # 很多模型的價格和內建一樣、查價日又比較舊：以前用 init-rates 產生的整份複本，會蓋掉內建後來的更正
        old_copies = []
        for layer in layers[1:] if bundled else []:
            same = sum(m.source == layer.source and m.base in bundled.get(m.pattern, ()) for m in models.values())
            day, latest = layer.prices_checked, layers[0].prices_checked
            if same >= OLD_COPY_MODELS and (day is None or (latest is not None and day < latest)):
                why = f"查價日期 {day} 比內建的舊" if day else "沒有寫查價日期"
                old_copies.append((layer.source, f"有 {same} 個模型的價格和內建價目表一樣，而且{why}"))
        return cls(
            list(models.values()),
            threshold,
            currency,
            sources,
            exchange,
            {source: day for source, day in checked.items() if source in used},
            old_copies,
        )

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

    def lookup(self, model: str, ts: float | None = None) -> ModelRates | None:
        """完全相同的名稱優先，其次是最長（最具體）的萬用字元規則；都沒有時去掉名稱尾端的日期再找一次。找不到回傳 None。

        有調價的模型回傳時間 ts 適用的那一段；沒給時間時回傳最早的一段（``changes`` 是之後的調價）。
        """
        return self._resolve(model, ts)[0]

    def _match(self, model: str) -> ModelRates | None:
        exact = self._exact.get(model)
        if exact is not None:
            return exact
        return next((m for m in self._globs if fnmatch.fnmatchcase(model, m.pattern)), None)

    def _resolve(self, model: str, ts: float | None) -> tuple[ModelRates | None, int]:
        hit = self._cache.get(model)
        if hit is None:
            found = self._match(model)
            if found is None:
                undated = DATE_SUFFIX.sub("", model)
                found = self._match(undated) if undated != model else None
            hit = self._cache[model] = (found, self.threshold_for(found))
        rates = hit[0]
        if rates is not None and rates.changes:  # 只有調過價的模型才需要看時間
            rates = rates.at(ts)
            return rates, self.threshold_for(rates)
        return hit

    def stale_sources(self, today: date) -> list[tuple[str, date]]:
        """查價日期超過 :data:`STALE_AFTER_DAYS` 天的來源。"""
        return [(s, day) for s, day in self.prices_checked.items() if (today - day).days > STALE_AFTER_DAYS]

    @property
    def fingerprint(self) -> str:
        """會影響金額的內容（價格、門檻、倍率、幣別）的摘要：兩次的指紋相同，同一筆用量算出來的金額就相同。"""

        def segment(m: ModelRates) -> list[object]:
            return [
                dataclasses.astuple(m.base),
                dataclasses.astuple(m.long_context) if m.long_context else None,
                self.threshold_for(m),
                None if m.effective_from == -math.inf else m.effective_from,
                sorted((name, dataclasses.astuple(p)) for name, p in m.service_tiers.items()),
            ]

        # 同長度的萬用字元依先後順序比對，所以順序也算在內
        content = [
            self.currency,
            self.threshold,
            [[m.pattern, segment(m), [segment(c) for c in m.changes]] for m in self.models],
        ]
        return hashlib.sha256(json.dumps(content, separators=(",", ":")).encode("utf-8")).hexdigest()[:16]

    def unknown_tiers(self, model: str, tier: str, ts: float | None = None) -> list[str]:
        """這個方案裡，費率表沒有寫倍率的部分（那一部分以牌價計）。模型本身沒有費率時回傳空清單。"""
        rates = self.lookup(model, ts)
        if rates is None or tier == STANDARD:
            return []
        return [part for part in tier.split("+") if part not in rates.service_tiers]

    def _tier_prices(self, rates: ModelRates, tier: str) -> tuple[Prices, Prices | None]:
        key = (rates.pattern, rates.effective_from, tier)
        hit = self._tier_cache.get(key)
        if hit is None:
            base, long = rates.base, rates.long_context
            for part in tier.split("+"):
                factor = rates.service_tiers.get(part)
                if factor is not None:
                    base = base.times(factor)
                    long = long.times(factor) if long is not None else None
            hit = self._tier_cache[key] = (base, long)
        return hit

    def threshold_for(self, rates: ModelRates | None) -> int:
        if rates is not None and rates.threshold is not None:
            return rates.threshold
        return self.threshold

    def is_long(self, model: str, total_input: int, ts: float | None = None) -> bool:
        """單次請求的輸入（含快取讀寫）「超過」門檻才算長上下文；剛好等於不算。"""
        return total_input > self._resolve(model, ts)[1]

    def price(
        self,
        model: str,
        inp: int,
        out: int,
        reasoning: int,
        cw5: int,
        cw1h: int,
        cr: int,
        ts: float | None = None,
        tier: str = STANDARD,
    ) -> tuple[Priced | None, bool]:
        """回傳（各項金額, 是否長上下文）。找不到模型費率時金額為 None。

        - ``ts`` 是這筆用量的時間（UTC epoch 秒），用來選當時的價格；見 :meth:`ModelRates.at`。
        - 長上下文時整筆請求（含輸出）改用 long_context 費率；沒有 long_context 時沿用一般費率。
        - ``tier`` 是計價方案，用 ``+`` 連接的每一個都乘上費率表 ``service_tiers`` 的倍率；沒有寫倍率的以牌價計。
        - 推理 token 是輸出的一部分：輸出裡的推理部分改用 reasoning 價格。
        - 「因快取省下」＝ 快取讀寫的 token 若都當一般輸入計價的金額 − 實際金額（快取寫入加價時可能是負的）。
        """
        rates, limit = self._resolve(model, ts)
        is_long = inp + cw5 + cw1h + cr > limit
        if rates is None:
            return None, is_long
        base, long = (rates.base, rates.long_context) if tier == STANDARD else self._tier_prices(rates, tier)
        p = long if (is_long and long is not None) else base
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

    def cost(
        self, model: str, inp: int, out: int, cw5: int, cw1h: int, cr: int, ts: float | None = None
    ) -> tuple[float, ...] | None:
        """簡化版：沒有推理 token 時的五項金額（輸入、輸出、寫 5m、寫 1h、讀）。"""
        priced, _ = self.price(model, inp, out, 0, cw5, cw1h, cr, ts)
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
