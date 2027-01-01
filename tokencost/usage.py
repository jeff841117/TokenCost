"""單次請求用量的資料結構，與各解析器共用的小工具。"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, NamedTuple

UNKNOWN_MODEL = "(未知模型)"
UNKNOWN_PROJECT = "(未知專案)"
STANDARD = "standard"
EXTRA_MARK = "#"  # 識別碼裡有這個字元：同一則回應附帶的用量（Codex 的識別碼另有用途，不看）


class Usage(NamedTuple):
    """單次 API 請求的用量（已正規化成同一套欄位）。

    - ``input``：沒有命中快取、也不是快取寫入的輸入
    - ``output``：全部輸出，**包含**推理（thinking）token
    - ``reasoning``：``output`` 裡屬於推理的部分（紀錄沒有分開記時為 0）
    - ``tier``：計價方案。``standard`` 是牌價；其他例如 ``batch``、``flex``、``fast``、``us``（指定美國區），
      同時適用時用 ``+`` 接起來（``fast+us``）。倍率寫在費率表的 ``service_tiers``
    """

    key: str | None  # 跨檔去重用的識別碼；None 表示不需要去重
    source: str  # 解析器名稱：claude、codex、gemini、api、csv
    ts: float  # UTC epoch 秒
    project: str
    model: str
    session: str
    input: int
    output: int
    reasoning: int
    cache_write_5m: int
    cache_write_1h: int
    cache_read: int
    tier: str = STANDARD

    @property
    def total_input(self) -> int:
        """判斷長上下文用的「單次輸入總量」：輸入 + 快取寫入 + 快取讀取。"""
        return self.input + self.cache_write_5m + self.cache_write_1h + self.cache_read

    @property
    def is_extra(self) -> bool:
        """同一則回應附帶的用量（伺服器自動壓縮、顧問模型、改由其他模型回答前的嘗試），不是對話的下一個回合。"""
        return self.source != "codex" and self.key is not None and EXTRA_MARK in self.key


def merge_max(a: Usage, b: Usage) -> Usage:
    """合併同一請求的兩筆紀錄：各 token 欄位取最大值（串流途中寫下的行數字較小）。"""
    return a._replace(
        input=max(a.input, b.input),
        output=max(a.output, b.output),
        reasoning=max(a.reasoning, b.reasoning),
        cache_write_5m=max(a.cache_write_5m, b.cache_write_5m),
        cache_write_1h=max(a.cache_write_1h, b.cache_write_1h),
        cache_read=max(a.cache_read, b.cache_read),
        tier=a.tier if a.tier != STANDARD else b.tier,
    )


@dataclass(slots=True)
class FileResult:
    path: str
    source: str
    records: list[Usage] = field(default_factory=list)
    bad_lines: int = 0
    duplicates: int = 0
    error: str | None = None
    unrecognized: bool = False  # 自動偵測認不出格式
    # Codex：這個檔案的 session，以及它從哪個 session 分叉出來（分叉時會複製一份歷史，彙整時要去重）
    session_id: str | None = None
    parent_id: str | None = None
    # 有發生、但紀錄沒有留下用量的請求（目前只有 Claude Code 的對話壓縮）：事件的識別碼，用來跨檔去重
    unmetered: list[str] = field(default_factory=list)
    # 紀錄沒有時間、改用檔案修改時間的筆數（批次 API 的結果檔）
    undated: int = 0


# ---------------------------------------------------------------- 共用解析工具

# 單行解析可能遇到的所有錯誤：數字溢位（inf）、太深的巢狀 JSON 也只算壞行，不能讓整個檔案中斷
PARSE_ERRORS = (ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError)
# 單次請求的 token 數上限：超過就是髒資料（目前最大的上下文是 100 萬 token）
MAX_TOKENS = 10_000_000_000

# 預先建好的解碼器：比 json.loads(bytes) 少了偵測編碼與參數處理的開銷（壓測熱點之一）
_decode = json.JSONDecoder().decode


def loads_line(line: bytes) -> Any:
    """解析一行 JSON。BOM 會被略過；不是 UTF-8 時丟出 ValueError（UnicodeDecodeError）。"""
    return _decode(line.decode("utf-8-sig"))


def text(value: str) -> str:
    """共用同一份字串物件（同一個專案、模型、session 名稱只存一份，大量紀錄時省記憶體）。"""
    return sys.intern(value)


# 各家用來表示「標準方案」的名稱：都照牌價計
_STANDARD_NAMES = frozenset(("", STANDARD, "default", "auto", "scale", "on_demand", "global", "not_available"))


def tier_name(*parts: object) -> str:
    """把各種方案名稱整理成統一寫法：小寫、去掉標準方案、多個方案依字母排序後用 + 接起來。"""
    names: set[str] = set()
    for part in parts:
        if isinstance(part, str):
            names.update(n.strip() for n in part.lower().split("+"))
    names -= _STANDARD_NAMES
    return text("+".join(sorted(names))) if names else STANDARD


def parse_timestamp(value: object) -> float:
    """時間轉 UTC epoch 秒：接受 ISO 8601 文字或 epoch 秒數。沒有時區的文字視為 UTC。"""
    if isinstance(value, bool):
        raise ValueError(f"時間欄位型別錯誤：{value!r}")
    if isinstance(value, (int, float)):
        seconds = float(value)
        if seconds > 1e11:  # 毫秒
            seconds /= 1000
        if not 0 < seconds < 1e10:
            raise ValueError(f"時間超出範圍：{value!r}")
        return seconds
    if not isinstance(value, str):
        raise ValueError(f"時間欄位不是文字：{value!r}")
    try:
        dt = datetime.fromisoformat(value.strip())
    except ValueError:
        raise ValueError(f"無法解析的時間：{value!r}") from None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.timestamp()


def token_count(value: object) -> int:
    """把用量欄位轉成非負整數。缺值（None）視為 0；型別或數值不合理時丟出例外。"""
    if type(value) is int:  # 最常見的情況走捷徑（壓測熱點之一）
        if value < 0:
            raise ValueError("token 數不可為負")
        if value > MAX_TOKENS:
            raise ValueError("token 數大得不合理")
        return value
    if value is None:
        return 0
    if isinstance(value, bool):
        raise TypeError("布林值不是 token 數")
    if not isinstance(value, (int, float, str)):
        raise TypeError("token 數型別錯誤")
    n = int(value.replace(",", "").strip()) if isinstance(value, str) else int(value)
    if isinstance(value, float) and n != value:
        raise ValueError("token 數不是整數")
    if n < 0:
        raise ValueError("token 數不可為負")
    if n > MAX_TOKENS:
        raise ValueError("token 數大得不合理")
    return n


def clamp_reasoning(reasoning: int, output: int) -> int:
    """推理 token 是輸出的一部分，不能比輸出多。"""
    return reasoning if reasoning <= output else output
