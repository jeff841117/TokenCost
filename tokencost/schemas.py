"""各指令 ``--format json`` 的正式定義（JSON Schema 2020-12），由 ``tokencost schema`` 印出。

約定：

- 新增欄位不改版本，讀取的程式要忽略不認得的欄位（所以這裡都允許額外的欄位）
- 刪除欄位、改名、改型別或改意思時，:data:`SCHEMA_VERSION` 加 1，並寫進變更紀錄
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from .audit import KINDS
from .doctor import FAIL, OK, WARN
from .gate import EXCEEDED, INCOMPLETE, PASS
from .rates import PRICE_FIELDS
from .report import COST_FIELDS, DIMENSIONS, TOKEN_FIELDS

SCHEMA_VERSION = 1
DIALECT = "https://json-schema.org/draft/2020-12/schema"

Schema = dict[str, Any]


def _type(name: str, description: str = "", **more: Any) -> Schema:
    return {"type": name, **({"description": description} if description else {}), **more}


def _text(description: str = "") -> Schema:
    return _type("string", description)


def _count(description: str = "") -> Schema:
    return _type("integer", description, minimum=0)


def _number(description: str = "") -> Schema:
    return _type("number", description)


def _flag(description: str = "") -> Schema:
    return _type("boolean", description)


def _time(description: str = "") -> Schema:
    return _type("string", description, format="date-time")


def _choice(values: Sequence[str], description: str = "") -> Schema:
    return {**_text(description), "enum": list(values)}


def _nullable(schema: Schema) -> Schema:
    if "$ref" in schema:
        return {"anyOf": [schema, {"type": "null"}]}
    more = {"enum": [*schema["enum"], None]} if "enum" in schema else {}
    return {**schema, "type": [schema["type"], "null"], **more}


def _list(items: Schema, description: str = "") -> Schema:
    return _type("array", description, items=items)


def _map(values: Schema, description: str = "") -> Schema:
    return _type("object", description, additionalProperties=values)


def _object(properties: Mapping[str, Schema], description: str = "", optional: Sequence[str] = ()) -> Schema:
    required = [k for k in properties if k not in optional]
    return _type("object", description, properties=dict(properties), required=required)


def _ref(name: str) -> Schema:
    return {"$ref": f"#/$defs/{name}"}


# ---------------------------------------------------------------- 共用的部分

_TOTALS: dict[str, Schema] = {
    "requests": _count("請求數；同一次請求重複出現時只算一次"),
    "long_context_requests": _count("以長上下文費率計價的請求數"),
    "unpriced_requests": _count("模型沒有費率、費用以 0 計的請求數"),
    **{f"{k}_tokens": _count() for k in TOKEN_FIELDS},
    **{k: _number() for k in COST_FIELDS},
    "cost_total": _number("總費用，以 currency 計"),
    "cache_hit_rate": _nullable(_number("快取命中率（0 到 1）；沒有輸入 token 時是 null")),
    "cache_savings": _number("快取省下的金額；負數表示寫入成本大於讀取省下的"),
    "cost_without_cache": _number("沒有快取時的總費用"),
}

_UNKNOWN_TIERS = _list(
    _object({"model": _text(), "tier": _text(), "requests": _count()}),
    "費率表沒有倍率、以牌價計的計價方案",
)
_UNPRICED = _map(_count(), "費率表沒有的模型與請求數")

_DEFS: dict[str, Schema] = {
    "totals": _object(_TOTALS),
    "scan": _object(
        {
            "files": _count("掃描的檔案數"),
            "files_by_source": _map(_count()),
            "requests": _count("篩選前的請求數"),
            "duplicates_merged": _count("合併掉的重複紀錄數"),
            "undated": _count("沒有時間、改用檔案修改時間的請求數"),
            "unmetered_compactions": _count("沒有留下用量的 Claude Code 對話壓縮次數"),
            "bad_lines": _count("無法解析而略過的行數"),
            "bad_line_files": _list(_object({"path": _text(), "bad_lines": _count()})),
            "file_errors": _list(_object({"path": _text(), "error": _text()})),
            "unrecognized_files": _list(_text(), "認不出格式、沒有計入的檔案"),
            "skipped_zst": _list(_text(), "沒有解壓方式而略過的壓縮紀錄"),
            "shadowed_copies": _list(_text(), "和原檔並存而略過的壓縮副本"),
            "elapsed_seconds": _number(),
            "cache": _object({"enabled": _flag(), "hits": _count(), "misses": _count()}),
        }
    ),
    "gate": _object(
        {
            "metric": _choice(["cost_total", "waste_total", "cost_change_percent"]),
            "limit": _number("--fail-over 指定的上限"),
            "actual": _nullable(_number("null：無法計算")),
            "status": _choice([PASS, EXCEEDED, INCOMPLETE], "結束代碼依序是 0、3、4"),
            "allow_incomplete": _flag(),
            "problems": _list(_text(), "資料不完整的原因"),
        }
    ),
}

_META: dict[str, Schema] = {
    "tool": {"const": "tokencost"},
    "version": _text("產生這份資料的 tokencost 版本"),
    "schema_version": {"const": SCHEMA_VERSION},
    "command": _text(),
    "generated_at": _time(),
    "currency": _text("所有金額的幣別"),
    "rates_currency": _text("費率表的幣別"),
    "exchange_rate": _number("1 單位費率表幣別等於多少 currency"),
    "rates_sources": _list(_text(), "疊加的費率表，後面的蓋掉前面的"),
    "rates_fingerprint": _text("費率內容的指紋；兩份資料相同時，計價方式完全一樣"),
    "long_context_threshold": _count(),
    "utc_offset": _text(),
    "filters": _object(
        {
            "since": _nullable(_type("string", format="date")),
            "until": _nullable(_type("string", format="date")),
            "project": _nullable(_text()),
            "model": _nullable(_text()),
            "source": _text(),
        }
    ),
}
_REDACTED: dict[str, Schema] = {"redacted": _flag("true：專案、session 與路徑是代號")}
_GATE: dict[str, Schema] = {"gate": _nullable(_ref("gate"))}


def _document(command: str, title: str, properties: Mapping[str, Schema], defs: Sequence[str] = ()) -> Schema:
    body = _object({**properties, "command": {"const": command}})
    more = {"$defs": {name: _DEFS[name] for name in defs}} if defs else {}
    return {"$schema": DIALECT, "title": title, **body, **more}


# ---------------------------------------------------------------- 各指令

_REPORT = _document(
    "report",
    "tokencost report --format json",
    {
        **_META,
        **_REDACTED,
        "inputs": _nullable(_list(_text(), "--input 的路徑；null 表示本機紀錄")),
        "scan": _ref("scan"),
        "sort": _text(),
        "limit": _nullable(_count()),
        **_GATE,
        "group_by": _list(_choice(DIMENSIONS)),
        "rows": _list(
            _object({**{d: _text() for d in DIMENSIONS}, **_TOTALS}, "只有 group_by 列出的分組欄位", DIMENSIONS)
        ),
        "omitted_rows": _count("因為 --limit 沒有列出的列數；合計仍包含它們"),
        "total": _ref("totals"),
        "savings_rate": _nullable(_number()),
        "unpriced_models": _UNPRICED,
        "unknown_tiers": _UNKNOWN_TIERS,
        "top_sessions": _list(
            _object(
                {
                    "source": _text(),
                    "session": _text(),
                    "project": _text(),
                    "models": _map(_count()),
                    "first_at": _time(),
                    "last_at": _time(),
                    "duration_seconds": _number(),
                    **_TOTALS,
                }
            )
        ),
    },
    ("totals", "scan", "gate"),
)

_SIDE = _object(
    {
        "label": _text(),
        "totals": _ref("totals"),
        "sessions": _count(),
        "first_ts": _nullable(_number("Unix 時間（秒）")),
        "last_ts": _nullable(_number("Unix 時間（秒）")),
        "active_seconds": _number(),
        "span_seconds": _number(),
        "cost_per_minute": _nullable(_number()),
        "cost_per_request": _nullable(_number()),
        "distribution": _object(
            {
                "priced_requests": _count(),
                "p50": _number(),
                "p90": _number(),
                "p99": _number(),
                "max": _number(),
                "top10_share": _nullable(_number()),
                "buckets": _list(_object({"range": _text(), "requests": _count(), "cost": _number()})),
            }
        ),
        "by_model": _list(_object({"model": _text(), **_TOTALS})),
        "top_sessions": _list(_object({"session": _text(), "project": _text(), **_TOTALS})),
        "unpriced_models": _UNPRICED,
        "unknown_tiers": _UNKNOWN_TIERS,
    }
)

_COMPARE = _document(
    "compare",
    "tokencost compare --format json",
    {
        **_META,
        **_REDACTED,
        "idle_gap_minutes": _number(),
        "paths": _object({"a": _text(), "b": _text()}),
        "scan": _object({"a": _ref("scan"), "b": _ref("scan")}),
        **_GATE,
        "headline": _text("一句話的結論（繁體中文，文字可能調整，不要用程式解析）"),
        "a": _ref("side"),
        "b": _ref("side"),
        "metrics": _list(
            _object(
                {
                    "key": _text(),
                    "label": _text(),
                    "kind": _text("數字的單位"),
                    "a": _nullable(_number()),
                    "b": _nullable(_number()),
                    "diff": _nullable(_number("B − A")),
                    "change": _nullable(_number("變化比例；0.1 是增加 10%")),
                }
            )
        ),
    },
    ("totals", "scan", "gate"),
)
_COMPARE["$defs"]["side"] = _SIDE

_AUDIT = _document(
    "audit",
    "tokencost audit --format json",
    {
        **_META,
        **_REDACTED,
        "paths": _nullable(_list(_text())),
        "scan": _ref("scan"),
        **_GATE,
        "config": _object(
            {
                "context_threshold": _count(),
                "cache_min_tokens": _count(),
                "cache_drop_ratio": _number(),
                "loop_window_seconds": _number(),
                "loop_min_requests": _count(),
                "loop_max_output": _count(),
                "repeat_min": _count(),
            }
        ),
        "scope": _object(
            {
                "requests": _count(),
                "sessions": _count(),
                "cost_total": _number(),
                "unpriced_requests": _count(),
                "unpriced_models": _UNPRICED,
                "unknown_tiers": _UNKNOWN_TIERS,
            }
        ),
        "summary": _list(
            _object(
                {
                    "kind": _choice(KINDS),
                    "label": _text(),
                    "findings": _count(),
                    "requests": _count(),
                    "waste": _number(),
                }
            )
        ),
        "waste_total": _number("估算浪費；同一次請求只算一次"),
        "waste_share": _nullable(_number()),
        "findings": _list(
            _object(
                {
                    "kind": _choice(KINDS),
                    "source": _text(),
                    "session": _text(),
                    "project": _text(),
                    "model": _text(),
                    "start": _text(),
                    "end": _text(),
                    "start_ts": _number(),
                    "end_ts": _number(),
                    "requests": _count(),
                    "cost": _number(),
                    "waste": _number(),
                    "detail": _text(),
                },
                "依 kind 另有細節欄位",
            )
        ),
        "advice": _map(_list(_text())),
    },
    ("scan", "gate"),
)

_WATCH = _document(
    "watch",
    "tokencost watch --once --format json",
    {
        **_META,
        "paths": _nullable(_list(_text())),
        "mode": _text(),
        "window_seconds": _number(),
        "now": _time(),
        "window_start": _nullable(_time()),
        "window_end": _nullable(_time()),
        "budget": _nullable(_number()),
        "warn_ratio": _number(),
        "level": _text("ok、warn 或 over"),
        "notes": _list(_text(), "讀取時遇到的問題"),
        "problems": _list(_text(), "資料不完整的原因；有設預算、沒有超過時，結束代碼會是 4"),
        "used_ratio": _nullable(_number()),
        "burn_per_minute": _nullable(_number()),
        "projected_at_end": _nullable(_number()),
        "budget_hit_at": _nullable(_time()),
        "totals": _ref("totals"),
        "by_model": _list(_object({"model": _text(), **_TOTALS})),
    },
    ("totals",),
)

_PRICES = {f: _number() for f in PRICE_FIELDS}
_SEGMENT: dict[str, Schema] = {
    **_PRICES,
    "long_context": {"anyOf": [{"const": "same"}, _object(_PRICES)]},
    "long_context_threshold": _count(),
    "service_tiers": _map(_object(_PRICES), "各計價方案的倍率（1 是牌價）"),
}
_RATES = _document(
    "rates",
    "tokencost rates --format json",
    {
        "tool": _META["tool"],
        "version": _META["version"],
        "schema_version": _META["schema_version"],
        "command": _text(),
        "sources": _META["rates_sources"],
        "fingerprint": _META["rates_fingerprint"],
        "prices_checked": _map(_type("string", format="date"), "各費率表最後一次核對價格的日期"),
        "currency": _text(),
        "long_context_threshold": _count(),
        "exchange_rates": _map(_number()),
        "models": _list(
            _object(
                {
                    "pattern": _text(),
                    **_SEGMENT,
                    "price_changes": _list(_object({"effective_from": _time(), **_SEGMENT})),
                    "source": _text(),
                },
                "單價是每 100 萬 token",
            )
        ),
    },
)

_DOCTOR = _document(
    "doctor",
    "tokencost doctor --format json",
    {
        "tool": _META["tool"],
        "version": _META["version"],
        "schema_version": _META["schema_version"],
        "command": _text(),
        "ok": _flag("false：有錯誤，結束代碼為 1"),
        "checks": _list(
            _object({"name": _text(), "status": _choice([OK, WARN, FAIL]), "message": _text(), "advice": _text()})
        ),
    },
)

SCHEMAS: dict[str, Schema] = {
    "report": _REPORT,
    "compare": _COMPARE,
    "audit": _AUDIT,
    "watch": _WATCH,
    "rates": _RATES,
    "doctor": _DOCTOR,
}
