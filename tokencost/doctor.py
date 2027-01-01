"""``tokencost doctor``：檢查這台電腦能不能正常統計，指出要處理的事。

只讀不改；唯一的例外是快取資料夾不存在時會建立它。
"""

from __future__ import annotations

import os
import platform
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from . import __version__
from .adapters import LOCAL_TOOLS
from .cache import cache_info, default_cache_dir
from .discovery import discover_local
from .rates import OLD_COPY_ADVICE, STALE_AFTER_DAYS, RatesError, resolve_rates
from .scanner import can_spawn
from .zstd import BACKEND_ENV, HOW_TO_ENABLE, detect_backend

OK, WARN, FAIL = "ok", "warn", "fail"
MARKS = {OK: "[正常]", WARN: "[注意]", FAIL: "[錯誤]"}


@dataclass(frozen=True)
class Check:
    name: str
    status: str
    message: str
    advice: str = ""


def _rates(paths: Sequence[str], today: date) -> list[Check]:
    try:
        rates = resolve_rates(paths)
    except RatesError as e:
        return [Check("rates", FAIL, str(e), "修正後可用 tokencost rates 再檢查一次")]
    checks = [Check("rates", OK, f"費率表可用：{rates.source}；{len(rates.models)} 個模型，指紋 {rates.fingerprint}")]
    for source, day in rates.stale_sources(today):
        checks.append(
            Check(
                "rates_age",
                WARN,
                f"{source} 的查價日期是 {day}，已經超過 {STALE_AFTER_DAYS} 天",
                "更新 tokencost，或到官方價格頁核對後更新自己的費率表與 prices_checked",
            )
        )
    checks += [
        Check("rates_copy", WARN, f"{source} {why}，會蓋掉內建的調價與門檻更正", OLD_COPY_ADVICE)
        for source, why in rates.old_copies
    ]
    return checks


def _zstd(can_read: bool, skipped: int) -> Check:
    backend = detect_backend()
    if can_read and backend is not None:
        return Check("zstd", OK, f"可以讀 .zst 壓縮紀錄（使用 {backend.name}）")
    advice = HOW_TO_ENABLE
    if os.environ.get(BACKEND_ENV):
        advice = f"環境變數 {BACKEND_ENV} 目前設為 {os.environ[BACKEND_ENV]}；或 {advice}"
    if skipped:
        return Check("zstd", FAIL, f"有 {skipped:,} 個壓縮紀錄讀不到，金額會偏低", advice)
    return Check("zstd", WARN, "沒有辦法讀 .zst 壓縮紀錄（目前沒有這種檔案）", advice)


def _logs(homes: Mapping[str, Path]) -> tuple[list[Check], int]:
    can_read = detect_backend() is not None
    found = discover_local(dict(homes), can_read)
    checks = []
    for tool in LOCAL_TOOLS:
        if tool.name not in homes:
            continue
        home, count = homes[tool.name], found.count(tool.name)
        if count:
            checks.append(Check(f"logs_{tool.name}", OK, f"{tool.label}：{home} 有 {count:,} 個紀錄檔"))
        elif home.is_dir():
            checks.append(Check(f"logs_{tool.name}", WARN, f"{tool.label}：{home} 裡沒有紀錄檔", "沒有用過可以忽略"))
        else:
            checks.append(Check(f"logs_{tool.name}", OK, f"{tool.label}：沒有 {home}（沒有安裝或沒有用過）"))
    unreadable = [f.path for f in found.files if not os.access(f.path, os.R_OK)]
    if unreadable:
        checks.append(
            Check("logs_access", FAIL, f"{len(unreadable):,} 個紀錄檔沒有讀取權限", "用擁有這些檔案的帳號執行")
        )
    if found.unreadable:
        path, why = found.unreadable[0]
        message = f"{len(found.unreadable):,} 個資料夾列不出內容，裡面的紀錄不會算進去（例如 {path}：{why}）"
        checks.append(Check("logs_folders", FAIL, message, "沒有權限時，用擁有這些資料夾的帳號執行"))
    return checks, len(found.skipped_zst)


def _cache() -> Check:
    directory = default_cache_dir()
    try:
        directory.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryFile(dir=directory):
            pass
    except OSError as e:
        return Check(
            "cache",
            WARN,
            f"快取資料夾不能寫入：{directory}（{e.strerror or e}）；統計照常，但每次都要重新解析",
            "用環境變數 TOKENCOST_CACHE_DIR 指定別的資料夾",
        )
    info = cache_info(directory)
    return Check("cache", OK, f"快取：{directory}（{info.size / 2**20:.1f} MB，{info.files:,} 個檔案的解析結果）")


def _workers() -> Check:
    if can_spawn():
        return Check("workers", OK, "可以開子行程平行解析")
    return Check("workers", WARN, "不能開子行程，會改用單一行程（較慢）", "檢查執行環境的行程數或安全性限制")


def run_checks(homes: Mapping[str, Path], rates: Sequence[str], today: date) -> list[Check]:
    logs, skipped = _logs(homes)
    return [
        Check("version", OK, f"tokencost {__version__}，Python {platform.python_version()}，{platform.platform()}"),
        *_rates(rates, today),
        *logs,
        _zstd(detect_backend() is not None, skipped),
        _cache(),
        _workers(),
    ]
