"""命令列介面。

結束代碼：
    0    成功
    1    執行失敗（找不到任何紀錄檔、無法寫入輸出檔、init-rates 的目標已存在、內部錯誤）
    2    用法或設定錯誤（參數不合法、費率表有問題、指定的路徑不存在）
    3    超過上限（report／audit／compare 的 --fail-over、watch --once 的 --budget）
    4    有設定上限或預算、金額沒有超過，但資料不完整所以不能當作通過
    130  使用者按 Ctrl+C 中斷
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import errno
import json
import os
import re
import sys
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, NoReturn

from . import __version__
from .adapters import ADAPTERS, AUTO, LOCAL_TOOLS, NAMES
from .adapters.base import file_mtime
from .audit import AuditConfig, audit, audit_dict, render_audit_markdown, render_audit_table
from .cache import CACHE_ENV, ParseCache, cache_info, clear_cache
from .compare import compare_dict, currency_symbol, render_compare_markdown, render_compare_table
from .discovery import Discovery, discover_inputs, discover_local
from .doctor import FAIL, MARKS, WARN, run_checks
from .formatters import display_width, format_percent, money, render_json, render_table, write_csv
from .gate import EXCEEDED, PASS, UNRECOGNIZED, Gate, data_problems
from .html_compare import CompareContext, render_compare_html
from .html_report import SOURCE_LABELS, HtmlContext, render_html
from .metrics import Summary, summarize
from .output import open_atomic, write_atomic
from .rates import (
    BUNDLED_NAME,
    OLD_COPY_ADVICE,
    PRICE_FIELDS,
    RATES_ENV,
    STALE_AFTER_DAYS,
    ModelRates,
    Prices,
    RatesError,
    RateTable,
    bundled_rates_text,
    resolve_rates,
    user_rates_path,
)
from .redact import HIDDEN, KEY_ENV, Redactor
from .report import DEFAULT_GROUP_BY, DIMENSIONS, SORT_KEYS, Filters, Report, build_report, iter_filtered
from .scanner import ScanResult, default_jobs, scan
from .schemas import SCHEMA_VERSION, SCHEMAS
from .watch import (
    BLOCK,
    ROLLING,
    Alerter,
    WindowStatus,
    alert_environment,
    compute_status,
    enable_ansi,
    lookback_seconds,
    render_status,
    run_alert,
    run_watch,
    status_dict,
)
from .zstd import BACKEND_ENV, HOW_TO_ENABLE, detect_backend

EXIT_OK = 0
EXIT_FAILURE = 1
EXIT_USAGE = 2
EXIT_INTERRUPTED = 130

COMMANDS = (
    "report", "html", "compare", "audit", "watch", "rates", "formats", "init-rates", "doctor", "cache", "schema",
)  # fmt: skip
FORMATS = ("table", "json", "csv")
DEFAULT_UTC_OFFSET = "+08:00"
DEFAULT_HTML = "tokencost-report.html"
DEFAULT_COMPARE_HTML = "tokencost-compare.html"
DEBUG_ENV = "TOKENCOST_DEBUG"
MAX_LISTED = 5


class CliError(Exception):
    """要顯示給使用者的錯誤（不印 traceback）。"""

    def __init__(self, message: str, code: int = EXIT_USAGE) -> None:
        super().__init__(message)
        self.code = code


class HelpFormatter(argparse.RawDescriptionHelpFormatter):
    """保留說明文字裡的換行，並把「usage:」換成中文。"""

    def add_usage(
        self, usage: str | None, actions: Iterable[Any], groups: Iterable[Any], prefix: str | None = None
    ) -> None:
        super().add_usage(usage, actions, groups, "用法：" if prefix is None else prefix)


class Parser(argparse.ArgumentParser):
    """說明與錯誤訊息改成中文，錯誤時提示怎麼看說明。"""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("formatter_class", HelpFormatter)
        kwargs["add_help"] = False
        super().__init__(*args, **kwargs)
        self._positionals.title = "參數"
        self._optionals.title = "選項"
        self.add_argument("-h", "--help", action="help", help="顯示這份說明後結束")

    def error(self, message: str) -> NoReturn:
        self.exit(EXIT_USAGE, f"{self.prog}: 錯誤：{message}\n（用 {self.prog} --help 看完整說明）\n")


# ---------------------------------------------------------------- 參數型別


def parse_date_arg(value: str) -> date:
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value.strip()):
        raise argparse.ArgumentTypeError(f"日期要寫成 YYYY-MM-DD，收到 {value!r}")
    try:
        return date.fromisoformat(value.strip())
    except ValueError:
        raise argparse.ArgumentTypeError(f"不存在的日期：{value}") from None


def parse_group_by(value: str) -> tuple[str, ...]:
    parts = tuple(p.strip().lower() for p in value.split(",") if p.strip())
    bad = [p for p in parts if p not in DIMENSIONS]
    if not parts or bad:
        raise argparse.ArgumentTypeError(f"只能是 {', '.join(DIMENSIONS)} 用逗號組合，收到 {value!r}")
    if len(set(parts)) != len(parts):
        raise argparse.ArgumentTypeError(f"欄位不可重複，收到 {value!r}")
    return parts


def parse_positive_int(value: str) -> int:
    try:
        n = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"要是正整數，收到 {value!r}") from None
    if n < 1:
        raise argparse.ArgumentTypeError(f"要是正整數，收到 {value!r}")
    return n


def parse_positive_float(value: str) -> float:
    try:
        n = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"要是大於 0 的數字，收到 {value!r}") from None
    if not n > 0 or n == float("inf"):
        raise argparse.ArgumentTypeError(f"要是大於 0 的數字，收到 {value!r}")
    return n


def parse_limit(value: str) -> float:
    try:
        n = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"要是不小於 0 的數字，收到 {value!r}") from None
    if not 0 <= n < float("inf"):
        raise argparse.ArgumentTypeError(f"要是不小於 0 的數字，收到 {value!r}")
    return n


def parse_ratio(value: str) -> float:
    try:
        n = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"要是 0 到 1 之間的數字，收到 {value!r}") from None
    if not 0 < n < 1:
        raise argparse.ArgumentTypeError(f"要是 0 到 1 之間的數字（不含 0 與 1），收到 {value!r}")
    return n


def parse_duration(value: str, default_unit: str = "h") -> float:
    """「5h」「90m」「30s」「2.5h」→ 秒數；沒寫單位時用 default_unit。"""
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([hms]?)\s*", value.lower())
    if not m:
        raise argparse.ArgumentTypeError(f"時間要寫成 5h、90m、30s 這樣的格式，收到 {value!r}")
    unit = m.group(2) or default_unit
    seconds = float(m.group(1)) * {"h": 3600, "m": 60, "s": 1}[unit]
    if seconds <= 0:
        raise argparse.ArgumentTypeError(f"時間要大於 0，收到 {value!r}")
    return seconds


def parse_window(value: str) -> float:
    seconds = parse_duration(value, "h")
    if not 60 <= seconds <= 30 * 86400:
        raise argparse.ArgumentTypeError(f"視窗要在 1 分鐘到 30 天之間，收到 {value!r}")
    return seconds


def parse_interval(value: str) -> float:
    seconds = parse_duration(value, "s")
    if seconds < 1:
        raise argparse.ArgumentTypeError(f"更新間隔至少 1 秒，收到 {value!r}")
    return seconds


def parse_datetime_arg(value: str) -> datetime:
    """ISO 8601 時間；沒有時區時依 --utc-offset 解讀（在命令執行時套用）。"""
    try:
        return datetime.fromisoformat(value.strip())
    except ValueError:
        raise argparse.ArgumentTypeError(f"時間要寫成 2026-12-13T18:00 這樣的格式，收到 {value!r}") from None


def parse_currency(value: str) -> str:
    code = value.strip().upper()
    if not re.fullmatch(r"[A-Z]{3}", code):
        raise argparse.ArgumentTypeError(f"幣別要是三個英文字母（例如 USD、TWD），收到 {value!r}")
    return code


def parse_utc_offset(value: str) -> timedelta:
    """接受 +08:00、+8、-5、+05:30、0、UTC+8 這類寫法。範圍 -14:00 到 +14:00。"""
    s = value.strip()
    if s.upper().startswith("UTC"):
        s = s[3:]
    m = re.fullmatch(r"([+-]?)(\d{1,2})(?::?(\d{2}))?", s)
    if not m:
        raise argparse.ArgumentTypeError(f"時差要寫成 +08:00、-5 這樣的格式，收到 {value!r}")
    hours, minutes = int(m.group(2)), int(m.group(3) or 0)
    if minutes >= 60:
        raise argparse.ArgumentTypeError(f"分鐘要小於 60，收到 {value!r}")
    offset = timedelta(hours=hours, minutes=minutes)
    if m.group(1) == "-":
        offset = -offset
    if abs(offset) > timedelta(hours=14):
        raise argparse.ArgumentTypeError(f"時差要在 -14:00 到 +14:00 之間，收到 {value!r}")
    return offset


def format_utc_offset(offset: timedelta) -> str:
    total = int(offset.total_seconds()) // 60
    sign = "-" if total < 0 else "+"
    hours, minutes = divmod(abs(total), 60)
    return f"{sign}{hours:02d}:{minutes:02d}"


# ---------------------------------------------------------------- 參數定義

REPORT_EPILOG = """\
範例：
  tokencost                                   依 日期 × 專案 × 模型 統計本機全部紀錄
  tokencost --by model --sort cost            依模型，花最多的排前面
  tokencost --by month,source --currency TWD  每月各工具花多少（新台幣）
  tokencost --since 2026-12-01 --project MyApp
  tokencost --input D:\\logs --by model        統計指定資料夾裡的紀錄（自動偵測格式）
  tokencost --format json --output usage.json 匯出 JSON
  tokencost --by date,project --csv usage.csv 印表格之外，另存 CSV（Excel 可直接開）
  tokencost --since 2026-12-01 --fail-over 50  超過 50 美元時結束代碼為 3（給排程與 CI 判斷）
  tokencost --redact --format json             專案、session 與路徑換成代號，可以交給別人

日期一律以 --utc-offset（預設台灣時間 +08:00）切日。
表格與 JSON/CSV 印在標準輸出；掃描摘要與提醒印在標準錯誤（-q 可關掉）。
"""

HTML_EPILOG = """\
範例：
  tokencost html                                   產生 tokencost-report.html
  tokencost html -o 12月.html --since 2026-12-01 --currency TWD
  tokencost html --input D:\\logs --top 20

報表是單一 HTML 檔，不需要網路，可以直接用瀏覽器開啟或寄給別人。
"""

COMPARE_EPILOG = """\
範例：
  tokencost compare runs\\claude runs\\codex                       兩個資料夾並排比較（終端機表格）
  tokencost compare a.jsonl b.jsonl --label-a 舊設定 --label-b 新設定
  tokencost compare runs\\a runs\\b --format markdown -o 比較.md    Markdown 表格，可以直接貼進筆記
  tokencost compare runs\\a runs\\b --format html                   深色並排 HTML（預設 tokencost-compare.html）

  tokencost compare runs\\baseline runs\\new --fail-over 10      B 比 A 貴超過 10% 時結束代碼為 3

差額一律是 B − A；變化是 (B − A) ÷ A。每分鐘燃燒率＝總費用 ÷ 實際工作分鐘數（超過 --idle-gap 的停頓不算）。
"""

AUDIT_EPILOG = """\
範例：
  tokencost audit                                  稽核本機全部紀錄
  tokencost audit runs\\codex --since 2026-12-01    稽核指定資料夾
  tokencost audit --context-threshold 150000 --top 20
  tokencost audit --format markdown -o 稽核.md
  tokencost audit --since 2026-12-01 --fail-over 5   估算浪費超過 5 美元時結束代碼為 3

找三類問題：快取失效（快取讀取突然歸零或暴跌）、Context 膨脹（單次輸入超過門檻）、
疑似死循環（連續好幾次輸出完全相同，或短時間大量低產出的請求）。估算浪費是上限估計，見 README。
"""

WATCH_EPILOG = """\
範例：
  tokencost watch --budget 20                        本機紀錄，5 小時區塊、預算 20 美元，每 10 秒刷新
  tokencost watch --window 5h --budget 600 --currency TWD
  tokencost watch runs\\codex --mode rolling --window 1h
  tokencost watch --budget 20 --once                 只算一次就結束（超過預算時結束代碼為 3，資料不完整時為 4）
  tokencost watch --budget 20 --once --at 2026-12-13T18:00
  tokencost watch --budget 20 --on-alert "通知指令"    達到警告門檻與超過預算時各執行一次

block 模式：依請求切出固定長度的區塊（開始時間取整點），對齊訂閱制「每 5 小時重置」的額度；
rolling 模式：單純的最近 N 小時。按 Ctrl+C 結束。

--on-alert 的指令可以讀這些環境變數：TOKENCOST_LEVEL（warn 或 over）、TOKENCOST_COST、TOKENCOST_BUDGET、
TOKENCOST_CURRENCY、TOKENCOST_USED_PERCENT、TOKENCOST_REQUESTS、TOKENCOST_MODE、TOKENCOST_WINDOW_START、
TOKENCOST_WINDOW_END。
"""

TOP_EPILOG = """\
省略指令時等同 report，例如 `tokencost --by model` 就是 `tokencost report --by model`。
各指令的參數：tokencost <指令> --help
"""


def _add_gate_args(p: argparse.ArgumentParser, metavar: str, what: str) -> None:
    g = p.add_argument_group("上限（給排程與 CI 判斷）")
    g.add_argument(
        "--fail-over",
        type=parse_limit,
        metavar=metavar,
        help=f"{what}超過這個數字時，結束代碼為 3；沒超過但資料不完整時為 4",
    )
    g.add_argument(
        "--allow-incomplete",
        action="store_true",
        help="搭配 --fail-over：資料不完整（檔案讀不到、模型沒有費率等）也照算出來的金額判斷",
    )


def _add_tool_dirs(p: argparse._ArgumentGroup | argparse.ArgumentParser) -> None:
    for a in LOCAL_TOOLS:
        env = f"環境變數 {a.home_env} 或 " if a.home_env else " "
        p.add_argument(f"--{a.name}-dir", metavar="DIR", help=f"{a.label} 資料夾（預設{env}~/{a.home_name}）")


def _add_scope_args(p: argparse.ArgumentParser, inputs: bool = True, redact: bool = True) -> None:
    """report、html、compare、audit、watch 共用：資料來源、篩選、時區與幣別。

    inputs=False 時不加 --input 與各工具的資料夾參數（那些指令用位置參數指定路徑）。
    """
    if redact:
        p.add_argument_group("隱私").add_argument(
            "--redact",
            action="store_true",
            help=f"專案、session 與檔案路徑換成代號（設定環境變數 {KEY_ENV} 時每次的代號相同）",
        )
    s = p.add_argument_group("資料來源")
    if inputs:
        s.add_argument(
            "-i",
            "--input",
            action="append",
            type=Path,
            metavar="PATH",
            help="改統計這些檔案或資料夾（可重複；預設統計本機 Claude Code、Codex、Gemini CLI 的紀錄）",
        )
    s.add_argument(
        "--adapter",
        choices=(AUTO, *NAMES),
        default=AUTO,
        help="指定檔案的格式（預設 auto：自動偵測）。tokencost formats 看各格式說明",
    )
    if inputs:
        _add_tool_dirs(s)
    s.add_argument(
        "--rates",
        action="append",
        metavar="FILE",
        help=f"再疊一層費率表，覆寫同名模型（可重複；內建、~/.tokencost/rates.toml、{RATES_ENV} 之後套用）",
    )
    s.add_argument(
        "--jobs",
        type=parse_positive_int,
        default=default_jobs(),
        metavar="N",
        help="平行解析的行程數（預設 CPU 核心數，最多 8）",
    )
    s.add_argument(
        "--no-cache",
        action="store_true",
        help=f"不使用也不更新解析結果快取（快取位置可用環境變數 {CACHE_ENV} 指定）",
    )

    f = p.add_argument_group("篩選")
    f.add_argument("--since", type=parse_date_arg, metavar="DATE", help="從這天開始（含當天），YYYY-MM-DD")
    f.add_argument("--until", type=parse_date_arg, metavar="DATE", help="到這天為止（含當天），YYYY-MM-DD")
    f.add_argument("--project", metavar="TEXT", help="只算專案路徑包含這段文字的（不分大小寫）")
    f.add_argument("--model", metavar="TEXT", help="只算模型名稱包含這段文字的（不分大小寫）")
    f.add_argument("--source", choices=("all", *NAMES), default="all", help="只算其中一種紀錄來源（預設 all）")

    m = p.add_argument_group("時區與幣別")
    m.add_argument(
        "--utc-offset",
        type=parse_utc_offset,
        default=parse_utc_offset(DEFAULT_UTC_OFFSET),
        metavar="OFFSET",
        help=f"用哪個時區切日，例如 +08:00、-5（預設 {DEFAULT_UTC_OFFSET}，台灣時間）",
    )
    m.add_argument(
        "--currency",
        type=parse_currency,
        metavar="CODE",
        help="金額換成這個幣別顯示，例如 TWD（預設為費率表的幣別 USD）",
    )
    m.add_argument(
        "--exchange-rate",
        type=parse_positive_float,
        metavar="RATE",
        help="1 單位費率表幣別 = 多少 --currency（預設用費率表 [exchange_rates] 的設定）",
    )


def _add_report_args(p: argparse.ArgumentParser) -> None:
    g = p.add_argument_group("統計方式")
    g.add_argument(
        "--by",
        type=parse_group_by,
        default=DEFAULT_GROUP_BY,
        metavar="FIELDS",
        help=f"分組欄位，用逗號組合：{','.join(DIMENSIONS)}（預設 {','.join(DEFAULT_GROUP_BY)}）",
    )
    g.add_argument(
        "--sort",
        choices=SORT_KEYS,
        default="key",
        help="排序：key 依分組欄位由小到大（預設）；cost、tokens、requests 由大到小",
    )
    g.add_argument("--limit", type=parse_positive_int, metavar="N", help="只列出前 N 列（合計仍包含全部）")

    o = p.add_argument_group("輸出")
    o.add_argument("--format", choices=FORMATS, default="table", help="輸出格式（預設 table）")
    o.add_argument(
        "-o", "--output", metavar="FILE", help="把結果寫到檔案而不是印在畫面上（CSV 檔含 BOM，Excel 可直接開）"
    )
    o.add_argument("--csv", metavar="FILE", help="另外匯出一份 CSV（不影響畫面上的輸出）")
    o.add_argument("-q", "--quiet", action="store_true", help="不印掃描摘要與提醒")
    _add_gate_args(p, "AMOUNT", "總費用（以 --currency 計）")
    _add_scope_args(p)


def _add_html_args(p: argparse.ArgumentParser) -> None:
    o = p.add_argument_group("輸出")
    o.add_argument("-o", "--output", metavar="FILE", default=DEFAULT_HTML, help=f"報表檔名（預設 {DEFAULT_HTML}）")
    o.add_argument("--top", type=parse_positive_int, default=10, metavar="N", help="session 排行列出前幾名（預設 10）")
    o.add_argument("--title", metavar="TEXT", default="TokenCost 用量報表", help="報表標題")
    o.add_argument("-q", "--quiet", action="store_true", help="不印掃描摘要與提醒")
    _add_scope_args(p)


def _add_compare_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("path_a", type=Path, metavar="PATH_A", help="A：紀錄檔或資料夾（格式自動偵測）")
    p.add_argument("path_b", type=Path, metavar="PATH_B", help="B：紀錄檔或資料夾")
    o = p.add_argument_group("輸出")
    o.add_argument("--label-a", metavar="TEXT", help="A 的名稱（預設為路徑的名稱）")
    o.add_argument("--label-b", metavar="TEXT", help="B 的名稱（預設為路徑的名稱）")
    o.add_argument(
        "--format", choices=("table", "markdown", "json", "html"), default="table", help="輸出格式（預設 table）"
    )
    o.add_argument("-o", "--output", metavar="FILE", help=f"寫到檔案（html 沒指定時寫到 {DEFAULT_COMPARE_HTML}）")
    o.add_argument("--title", metavar="TEXT", default="TokenCost 比較報表", help="HTML 報表標題")
    o.add_argument(
        "--idle-gap",
        type=parse_positive_float,
        default=5.0,
        metavar="MINUTES",
        help="兩筆請求相隔超過幾分鐘就當作停下來，不算進實際工作時間（預設 5）",
    )
    o.add_argument("-q", "--quiet", action="store_true", help="不印掃描摘要與提醒")
    _add_gate_args(p, "PERCENT", "B 的總費用比 A 多出的百分比")
    _add_scope_args(p, inputs=False)


def _add_audit_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("paths", nargs="*", type=Path, metavar="PATH", help="紀錄檔或資料夾（預設為本機工具的紀錄）")
    d = p.add_argument_group("偵測門檻")
    d.add_argument(
        "--context-threshold",
        type=parse_positive_int,
        default=AuditConfig.context_threshold,
        metavar="TOKENS",
        help=f"單次輸入（含快取）超過多少算 Context 膨脹（預設 {AuditConfig.context_threshold:,}）",
    )
    d.add_argument(
        "--cache-min",
        type=parse_positive_int,
        default=AuditConfig.cache_min_tokens,
        metavar="TOKENS",
        help=f"上一回合至少快取多少 token 才判斷快取失效（預設 {AuditConfig.cache_min_tokens:,}）",
    )
    d.add_argument(
        "--cache-drop",
        type=parse_ratio,
        default=AuditConfig.cache_drop_ratio,
        metavar="RATIO",
        help=f"快取讀取低於預期的多少比例算失效（0～1，預設 {AuditConfig.cache_drop_ratio}）",
    )
    d.add_argument(
        "--loop-window",
        type=parse_positive_float,
        default=AuditConfig.loop_window,
        metavar="SECONDS",
        help=f"疑似死循環：多少秒內（預設 {AuditConfig.loop_window:g}）",
    )
    d.add_argument(
        "--loop-requests",
        type=parse_positive_int,
        default=AuditConfig.loop_min_requests,
        metavar="N",
        help=f"疑似死循環：至少幾次請求（預設 {AuditConfig.loop_min_requests}）",
    )
    d.add_argument(
        "--loop-max-output",
        type=parse_positive_int,
        default=AuditConfig.loop_max_output,
        metavar="TOKENS",
        help=f"疑似死循環：平均輸出不超過多少 token 算低產出（預設 {AuditConfig.loop_max_output}）",
    )
    d.add_argument(
        "--repeat",
        type=parse_positive_int,
        default=AuditConfig.repeat_min,
        metavar="N",
        help=f"輸出完全相同的請求連續幾次算疑似死循環（預設 {AuditConfig.repeat_min}）",
    )
    o = p.add_argument_group("輸出")
    o.add_argument("--format", choices=("table", "markdown", "json"), default="table", help="輸出格式（預設 table）")
    o.add_argument("-o", "--output", metavar="FILE", help="寫到檔案而不是印在畫面上")
    o.add_argument("--top", type=parse_positive_int, default=10, metavar="N", help="每一類列出前幾件（預設 10）")
    o.add_argument("-q", "--quiet", action="store_true", help="不印掃描摘要與提醒")
    _add_gate_args(p, "AMOUNT", "估算浪費的合計（以 --currency 計）")
    _add_scope_args(p, inputs=False)


def _add_watch_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("paths", nargs="*", type=Path, metavar="PATH", help="紀錄檔或資料夾（預設為本機工具的紀錄）")
    w = p.add_argument_group("視窗與預算")
    w.add_argument("--window", type=parse_window, default=5 * 3600.0, metavar="DURATION", help="視窗長度（預設 5h）")
    w.add_argument(
        "--mode",
        choices=(BLOCK, ROLLING),
        default=BLOCK,
        help="block：對齊訂閱額度重置的區塊（預設）；rolling：最近 N 小時",
    )
    w.add_argument("--budget", type=parse_positive_float, metavar="AMOUNT", help="這個視窗的預算（以 --currency 計）")
    w.add_argument(
        "--warn",
        type=parse_ratio,
        default=0.8,
        metavar="RATIO",
        help="用掉預算的多少比例開始警告（0～1，預設 0.8）",
    )
    o = p.add_argument_group("更新")
    o.add_argument("--interval", type=parse_interval, default=10.0, metavar="DURATION", help="多久更新一次（預設 10s）")
    o.add_argument(
        "--once",
        action="store_true",
        help="只算一次就結束，適合自動化；超過 --budget 時結束代碼為 3，沒超過但資料不完整時為 4",
    )
    o.add_argument(
        "--allow-incomplete",
        action="store_true",
        help="搭配 --once 與 --budget：資料不完整（檔案讀不到、模型沒有費率等）也照算出來的金額判斷",
    )
    o.add_argument(
        "--format", choices=("table", "json"), default="table", help="輸出格式；json 只能和 --once 一起用（預設 table）"
    )
    o.add_argument(
        "--on-alert",
        metavar="COMMAND",
        help="達到警告門檻、超過預算時各執行一次這個指令（需要 --budget；狀態放在 TOKENCOST_ 開頭的環境變數）",
    )
    o.add_argument("--at", type=parse_datetime_arg, metavar="DATETIME", help="改看這個時間點的狀態（預設現在）")
    o.add_argument("--no-color", action="store_true", help="不使用顏色（也可以設定環境變數 NO_COLOR）")
    _add_scope_args(p, inputs=False, redact=False)


def build_parser() -> Parser:
    p = Parser(
        prog="tokencost",
        description="把 Claude Code、Codex、Gemini CLI 等 AI 工具的執行紀錄，換算成「改用 API 付費要花多少錢」。",
        epilog=TOP_EPILOG,
    )
    p.add_argument("--version", action="version", version=f"tokencost {__version__}", help="顯示版本後結束")
    sub = p.add_subparsers(title="指令", dest="command", metavar="<指令>", parser_class=Parser)

    report = sub.add_parser(
        "report",
        help="統計 token 用量並換算費用（預設指令）",
        description="依日期、專案、模型等欄位統計 token 用量、快取命中率，並依費率表換算費用。",
        epilog=REPORT_EPILOG,
    )
    _add_report_args(report)
    report.set_defaults(handler=cmd_report)

    page = sub.add_parser(
        "html",
        help="產生離線的 HTML 報表（KPI、趨勢圖、長條圖、session 排行）",
        description="產生單一檔案的深色主題 HTML 報表，不需要網路、不載入任何外部資源。",
        epilog=HTML_EPILOG,
    )
    _add_html_args(page)
    page.set_defaults(handler=cmd_html)

    compare = sub.add_parser(
        "compare",
        help="並排比較兩份紀錄（例如兩個 AI 工具跑同一個任務）",
        description="比較兩個檔案或資料夾的費用、Token、快取命中率、燃燒率與高消耗分佈。",
        epilog=COMPARE_EPILOG,
    )
    _add_compare_args(compare)
    compare.set_defaults(handler=cmd_compare)

    auditp = sub.add_parser(
        "audit",
        help="找出 Token 浪費與異常（快取失效、Context 膨脹、疑似死循環）",
        description="掃描紀錄，找出常見的額度殺手，列出時間點、估算浪費的金額與優化建議。",
        epilog=AUDIT_EPILOG,
    )
    _add_audit_args(auditp)
    auditp.set_defaults(handler=cmd_audit)

    watchp = sub.add_parser(
        "watch",
        help="即時監控目前視窗的消耗與預算（對齊訂閱額度重置）",
        description="定時刷新目前視窗（預設 5 小時區塊）內的累積消耗、燃燒率與預估達到預算的時間。",
        epilog=WATCH_EPILOG,
    )
    _add_watch_args(watchp)
    watchp.set_defaults(handler=cmd_watch)

    rates = sub.add_parser(
        "rates",
        help="顯示目前套用的費率表（同時檢查格式）",
        description="顯示疊好之後的費率表：每個模型的價格與它來自哪一層；費率表有問題時指出是哪一項。",
    )
    rates.add_argument("--rates", action="append", metavar="FILE", help="再疊一層費率表（可重複）")
    rates.add_argument("--format", choices=("table", "json"), default="table", help="輸出格式（預設 table）")
    rates.set_defaults(handler=cmd_rates)

    formats = sub.add_parser("formats", help="列出支援的紀錄格式", description="列出支援的紀錄格式與預設位置。")
    formats.set_defaults(handler=cmd_formats)

    init = sub.add_parser(
        "init-rates",
        help="產生一份可以自己修改的費率表",
        description="把內建的費率表複製一份出來，之後改那一份就會生效（只留要改的模型也可以）。",
    )
    init.add_argument("path", nargs="?", metavar="FILE", help="寫到哪裡（預設 ~/.tokencost/rates.toml）")
    init.add_argument("--force", action="store_true", help="檔案已經存在時覆蓋")
    init.set_defaults(handler=cmd_init_rates)

    doctor = sub.add_parser(
        "doctor",
        help="檢查安裝、費率表、紀錄檔與快取是否正常",
        description="檢查這台電腦能不能正常統計，指出要處理的事。有錯誤時結束代碼為 1。",
    )
    doctor.add_argument("--rates", action="append", metavar="FILE", help="再疊一層費率表（可重複）")
    doctor.add_argument("--format", choices=("table", "json"), default="table", help="輸出格式（預設 table）")
    _add_tool_dirs(doctor)
    doctor.set_defaults(handler=cmd_doctor)

    cache = sub.add_parser(
        "cache",
        help="顯示或清除解析結果快取",
        description="顯示解析結果快取的位置與大小。快取只存用量數字、模型、專案路徑與 session，不存對話內容。",
    )
    cache.add_argument("--clear", action="store_true", help="刪除快取（下次執行會重新解析，不影響紀錄檔）")
    cache.set_defaults(handler=cmd_cache)

    schema = sub.add_parser(
        "schema",
        help="輸出 JSON 格式的正式定義（JSON Schema）",
        description=f"輸出各指令 --format json 的 JSON Schema。目前是第 {SCHEMA_VERSION} 版；只新增欄位時版本不變。",
    )
    schema.add_argument("name", choices=tuple(SCHEMAS), metavar="NAME", help=f"哪一個指令：{'、'.join(SCHEMAS)}")
    schema.set_defaults(handler=cmd_schema)
    return p


# ---------------------------------------------------------------- 共用流程：找檔、解析


@dataclass
class Collected:
    rates: RateTable
    currency: str
    factor: float
    found: Discovery
    result: ScanResult
    filters: Filters
    homes: dict[str, Path]
    explicit_homes: set[str]
    elapsed: float
    cache: ParseCache
    redactor: Redactor | None = None

    def shown_path(self, path: object) -> str:
        """要寫進輸出的路徑；有 --redact 時換成代號。"""
        return self.redactor.file(str(path)) if self.redactor else str(path)

    @property
    def rate_sources(self) -> list[str]:
        return [s if s == BUNDLED_NAME else self.shown_path(s) for s in self.rates.sources]

    @property
    def rate_source(self) -> str:
        return " → ".join(self.rate_sources)


def _load_rates(paths: list[str] | None) -> RateTable:
    try:
        return resolve_rates(paths or [])
    except RatesError as e:
        raise CliError(str(e)) from None


def _check_dir(path: Path, flag: str) -> Path:
    if not path.exists():
        raise CliError(f"{flag} 指定的資料夾不存在：{path}")
    if not path.is_dir():
        raise CliError(f"{flag} 指定的不是資料夾：{path}")
    return path


def _money(args: argparse.Namespace) -> tuple[RateTable, str, float]:
    """費率表、顯示幣別、匯率。"""
    rates = _load_rates(args.rates)
    currency = args.currency or rates.currency
    try:
        factor = rates.exchange_rate(currency, args.exchange_rate)
    except RatesError as e:
        raise CliError(str(e)) from None
    return rates, currency, factor


def _filters(args: argparse.Namespace) -> Filters:
    if args.since and args.until and args.since > args.until:
        raise CliError(f"--since（{args.since}）不可以晚於 --until（{args.until}）")
    return Filters(
        since=args.since,
        until=args.until,
        project=args.project,
        model=args.model,
        source=None if args.source == "all" else args.source,
    )


def _discover(
    args: argparse.Namespace, inputs: list[Path] | None, can_zst: bool
) -> tuple[Discovery, dict[str, Path], set[str]]:
    """找紀錄檔：有指定路徑時只看那些路徑（自動偵測格式），否則看本機工具的預設資料夾。"""
    dir_flags = {a.name: getattr(args, f"{a.name}_dir", None) for a in LOCAL_TOOLS}
    homes: dict[str, Path] = {}
    explicit: set[str] = set()
    if inputs:
        given = [f"--{name}-dir" for name, value in dir_flags.items() if value]
        if given:
            raise CliError(f"--input 不能和 {'、'.join(given)} 一起使用")
        for path in inputs:
            if not path.expanduser().exists():
                raise CliError(f"指定的路徑不存在：{path}")
        return discover_inputs([p.expanduser() for p in inputs], args.adapter, can_zst), homes, explicit
    if args.adapter != AUTO:
        raise CliError("--adapter 只能在指定檔案或資料夾時使用（例如 --input）")
    for a in LOCAL_TOOLS:
        if args.source not in ("all", a.name):
            continue
        value = dir_flags[a.name]
        if value:
            homes[a.name] = _check_dir(Path(value).expanduser(), f"--{a.name}-dir")
            explicit.add(a.name)
        else:
            home = a.default_home()
            assert home is not None
            homes[a.name] = home
    return discover_local(homes, can_zst), homes, explicit


def _no_logs(args: argparse.Namespace, inputs: list[Path] | None, homes: dict[str, Path]) -> CliError:
    if inputs:
        where = "、".join(str(p) for p in inputs)
    elif homes:
        where = "、".join(str(p) for p in homes.values())
    else:
        how = "用 --input " if hasattr(args, "input") else ""
        where = f"--source {args.source} 沒有預設資料夾，請{how}指定檔案"
    return CliError(f"找不到任何紀錄檔（找過：{where}）。", EXIT_FAILURE)


def _untouched(path: str, start: float) -> bool:
    """確定在 start 之前就沒再動過。讀不到修改時間的檔案（路徑太長、剛被搬走、網路磁碟斷線）不能當作沒動過。"""
    modified = file_mtime(path)
    return modified is not None and modified < start


def _forgive_old_files(result: ScanResult, start: float) -> None:
    """確定在統計範圍開始前就沒再動過的檔案：它們的壞行、錯誤、認不出格式都不影響這次的金額。"""
    troubled = {p for p, _ in [*result.bad_line_files, *result.file_errors]} | set(result.unrecognized)
    result.harmless |= {p for p in troubled if _untouched(p, start)}


def _collect(args: argparse.Namespace, inputs: list[Path] | None = None) -> Collected:
    """完整流程：費率表 → 找檔 → 解析（含快取）→ 篩選條件。inputs 為 None 時用 --input。"""
    filters = _filters(args)
    rates, currency, factor = _money(args)
    if inputs is None:
        inputs = getattr(args, "input", None)
    started = time.perf_counter()
    found, homes, explicit = _discover(args, inputs, detect_backend() is not None)
    if not (found.files or found.skipped_zst or found.unreadable):
        raise _no_logs(args, inputs, homes)
    cache = ParseCache.disabled() if args.no_cache else ParseCache.open()
    result = scan(found.files, args.jobs, cache)
    if args.since:
        start = datetime.combine(args.since, datetime.min.time(), timezone(args.utc_offset)).timestamp()
        _forgive_old_files(result, start)
    redactor: Redactor | None = getattr(args, "redactor", None)
    if redactor is not None:
        if filters.project:  # 要用原本的專案名稱篩選，之後才換成代號
            only = Filters(project=filters.project)
            result.usages = [u for u, _ in iter_filtered(result.usages, only, args.utc_offset)]
            filters = dataclasses.replace(filters, project=None)
        redactor.scan(result)
        redactor.discovery(found)
    elapsed = time.perf_counter() - started
    return Collected(rates, currency, factor, found, result, filters, homes, explicit, elapsed, cache, redactor)


def _label(source: str) -> str:
    return SOURCE_LABELS.get(source, source)


def _tier_note(unknown: Mapping[tuple[str, str], int]) -> str:
    items = sorted(unknown.items(), key=lambda x: (-x[1], x[0]))
    shown = "、".join(f"{model} 的 {tier}（{n:,} 次）" for (model, tier), n in items[:MAX_LISTED])
    more = f"，另有 {len(items) - MAX_LISTED} 種" if len(items) > MAX_LISTED else ""
    return f"注意：以下計價方案在費率表沒有倍率（service_tiers），先以牌價計：{shown}{more}"


def _rates_age_notes(c: Collected) -> list[str]:
    today = datetime.now(UTC).date()
    return [
        f"注意：{source if source == BUNDLED_NAME else c.shown_path(source)} 的查價日期是 {day}，"
        f"已經超過 {STALE_AFTER_DAYS} 天，價格可能不是最新的。"
        for source, day in c.rates.stale_sources(today)
    ] + [
        f"注意：{c.shown_path(source)} {why}，內建的調價與門檻更正會被它蓋掉。{OLD_COPY_ADVICE}。"
        for source, why in c.rates.old_copies
    ]


def _coverage_notes(c: Collected) -> list[str]:
    """紀錄本身缺少的資訊：不是讀取錯誤，但會影響金額或日期。"""
    notes = []
    if c.result.undated:
        notes.append(f"注意：{c.result.undated:,} 筆批次結果沒有時間，改用檔案的修改時間。")
    if c.result.unmetered:
        notes.append(
            f"掃描到的 Claude Code 紀錄裡有 {c.result.unmetered:,} 次對話壓縮沒有留下用量，"
            "這些請求的費用沒有算進去（紀錄格式的限制）。"
        )
    return notes


def _missing_notes(found: Discovery) -> list[str]:
    """指定了好幾個資料夾，其中有的沒有任何紀錄檔：可能是路徑寫錯，或還沒同步過來。"""
    return [f"注意：在 {p} 沒有找到紀錄檔。" for p in found.without_logs]


def _listed(title: str, items: list[tuple[str, str]]) -> list[str]:
    """一行說明，下面逐一列出路徑與原因。"""
    notes = [title, *(f"  {p}：{e}" for p, e in items[:MAX_LISTED])]
    if len(items) > MAX_LISTED:
        notes.append(f"  …另有 {len(items) - MAX_LISTED:,} 個（--format json 可看完整清單）")
    return notes


def _notes(args: argparse.Namespace, c: Collected, report: Report) -> list[str]:
    result, found, rates = c.result, c.found, c.rates
    by_source = "、".join(f"{_label(s)} {n:,}" for s, n in sorted(result.files_by_source.items()))
    line = f"掃描 {result.files_scanned:,} 個檔案（{by_source or '無'}），{len(result.usages):,} 次請求"
    if result.duplicates:
        line += f"（已合併 {result.duplicates:,} 筆重複紀錄）"
    if report.total.requests != len(result.usages):
        line += f"，篩選後 {report.total.requests:,} 次"
    notes = [line + f"，耗時 {c.elapsed:.1f} 秒。"]
    if c.cache.enabled and c.cache.hits:
        notes[0] += f"快取沿用 {c.cache.hits:,} 個檔案、重新解析 {c.cache.misses:,} 個（--no-cache 可停用）。"
    money_note = f"金額以 {c.currency} 計"
    if c.factor != 1:
        money_note += f"（1 {rates.currency} = {c.factor:g} {c.currency}）"
    notes.append(
        f"費率表：{c.rate_source}；{money_note}；長上下文門檻：單次輸入（含快取讀寫）> {rates.threshold:,} token"
        f"（模型另有設定者除外）；日期以 UTC{format_utc_offset(args.utc_offset)} 切日。"
    )
    for name in sorted(c.explicit_homes | ({args.source} & set(c.homes))):
        if not any(f.adapter == name for f in found.files) and not (name == "codex" and found.skipped_zst):
            notes.append(f"在 {c.shown_path(c.homes[name])} 沒有找到 {_label(name)} 的紀錄檔。")
    if report.unpriced_models:
        models = "、".join(
            f"{m}（{n:,} 次）" for m, n in sorted(report.unpriced_models.items(), key=lambda x: (-x[1], x[0]))
        )
        notes.append(f"注意：以下模型在費率表找不到費率，金額沒有算進去（標「未定價」或 *）：{models}")
    if report.unknown_tiers:
        notes.append(_tier_note(report.unknown_tiers))
    notes += _rates_age_notes(c) + _missing_notes(found)
    if result.bad_lines:
        examples = "、".join(f"{p}（{n:,} 行）" for p, n in result.bad_line_files[:3])
        files = len(result.bad_line_files)
        notes.append(f"注意：略過 {result.bad_lines:,} 行無法解析的紀錄（{files:,} 個檔案，例如 {examples}）。")
    if found.unreadable:
        title = f"注意：{len(found.unreadable):,} 個資料夾列不出內容，裡面的紀錄沒有計入："
        notes += _listed(title, found.unreadable)
    if result.file_errors:
        title = f"注意：{len(result.file_errors):,} 個檔案讀取失敗或不完整（讀得到的部分已計入）："
        notes += _listed(title, result.file_errors)
    if result.unrecognized:
        examples = "、".join(result.unrecognized[:3])
        notes.append(
            f"注意：{len(result.unrecognized):,} 個檔案{UNRECOGNIZED}，沒有計入（例如 {examples}）。"
            + ("可用 --adapter 指定格式，tokencost formats 看支援哪些格式。" if getattr(args, "input", None) else "")
        )
    if found.skipped_zst:
        notes.append(
            f"注意：略過 {len(found.skipped_zst):,} 個壓縮紀錄（.zst），因為找不到 zstd 解壓方式"
            f"（環境變數 {BACKEND_ENV}={os.environ.get(BACKEND_ENV, '') or '未設定'}）。要一併統計：{HOW_TO_ENABLE}。"
        )
    if found.shadowed:
        notes.append(f"同一份紀錄有 {len(found.shadowed):,} 個重複副本（例如 .jsonl 與 .jsonl.zst），只算一次。")
    return notes + _coverage_notes(c)


def _scan_meta(c: Collected) -> dict[str, Any]:
    result, found = c.result, c.found
    return {
        "files": result.files_scanned,
        "files_by_source": dict(sorted(result.files_by_source.items())),
        "requests": len(result.usages),
        "duplicates_merged": result.duplicates,
        "undated": result.undated,
        "unmetered_compactions": result.unmetered,
        "bad_lines": result.bad_lines,
        "bad_line_files": [{"path": p, "bad_lines": n} for p, n in result.bad_line_files],
        "file_errors": [{"path": p, "error": e} for p, e in [*found.unreadable, *result.file_errors]],
        "unrecognized_files": result.unrecognized,
        "skipped_zst": found.skipped_zst,
        "shadowed_copies": found.shadowed,
        "elapsed_seconds": round(c.elapsed, 3),
        "cache": {
            "enabled": c.cache.enabled,
            "hits": c.cache.hits,
            "misses": c.cache.misses,
        },
    }


def _build(c: Collected, args: argparse.Namespace, group_by: tuple[str, ...], **kwargs: Any) -> Report:
    return build_report(
        c.result.usages,
        c.rates,
        group_by,
        filters=c.filters,
        utc_offset=args.utc_offset,
        currency_factor=c.factor,
        **kwargs,
    )


# ---------------------------------------------------------------- report


@contextlib.contextmanager
def _output_errors(path: str) -> Iterator[None]:
    try:
        yield
    except OSError as e:
        hint = "（檔案可能正被其他程式開啟）" if isinstance(e, PermissionError) else ""
        raise CliError(f"無法寫入 {path}：{e.strerror or e}{hint}", EXIT_FAILURE) from None


def _write_text(path: str, text: str) -> None:
    with _output_errors(path):
        write_atomic(path, text if text.endswith("\n") else text + "\n")


def _write_csv_file(path: str, report: Report) -> None:
    # utf-8-sig：Excel 直接開也不會亂碼
    with _output_errors(path), open_atomic(path, encoding="utf-8-sig", newline="") as fh:
        write_csv(report, fh)


def _render(fmt: str, report: Report, meta: dict[str, Any], currency: str) -> str:
    if fmt == "json":
        return render_json(report, meta)
    return render_table(report, currency)


def _emit(args: argparse.Namespace, report: Report, meta: dict[str, Any], currency: str) -> None:
    if args.output:
        if args.format == "csv":
            _write_csv_file(args.output, report)
        else:
            _write_text(args.output, _render(args.format, report, meta, currency))
    elif args.format == "csv":
        write_csv(report, sys.stdout, lineterminator="\n")
    else:
        print(_render(args.format, report, meta, currency))
    sys.stdout.flush()
    if args.csv:
        _write_csv_file(args.csv, report)


def _check_gate(gate: Gate | None, describe: Callable[[float], str], quiet: bool) -> int:
    """印出上限的判斷結果（通過而且 -q 時不印），回傳結束代碼。"""
    if gate is None:
        return EXIT_OK
    limit = describe(gate.limit)
    actual = "" if gate.actual is None else describe(gate.actual)
    if gate.status == PASS:
        if not quiet:
            print(f"上限檢查：通過（{actual}，上限 {limit}）", file=sys.stderr)
    elif gate.status == EXCEEDED:
        print(f"上限檢查：超過（{actual}，上限 {limit}）", file=sys.stderr)
    elif gate.actual is None:  # 只有 compare 會發生；加上 --allow-incomplete 也算不出來，不要那樣建議
        reasons = f"。另外，資料不完整：{'；'.join(gate.problems)}" if gate.problems else ""
        print(f"上限檢查：無法判定（A 的金額是 0，算不出增減百分比；上限 {limit}）{reasons}。", file=sys.stderr)
    else:
        print(
            f"上限檢查：無法判定（{actual}，上限 {limit}）。資料不完整，實際金額可能更高：{'；'.join(gate.problems)}。"
            "確定可以接受時加上 --allow-incomplete。",
            file=sys.stderr,
        )
    return gate.exit_code


def _meta_base(
    command: str, args: argparse.Namespace, rates: RateTable, currency: str, factor: float
) -> dict[str, Any]:
    return {
        "tool": "tokencost",
        "version": __version__,
        "schema_version": SCHEMA_VERSION,
        "command": command,
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "currency": currency,
        "rates_currency": rates.currency,
        "exchange_rate": factor,
        "rates_sources": rates.sources,
        "rates_fingerprint": rates.fingerprint,
        "long_context_threshold": rates.threshold,
        "utc_offset": format_utc_offset(args.utc_offset),
        "filters": {
            "since": args.since.isoformat() if args.since else None,
            "until": args.until.isoformat() if args.until else None,
            "project": HIDDEN if args.project and getattr(args, "redact", False) else args.project,
            "model": args.model,
            "source": args.source,
        },
    }


def _meta(command: str, args: argparse.Namespace, c: Collected) -> dict[str, Any]:
    meta = _meta_base(command, args, c.rates, c.currency, c.factor)
    meta["rates_sources"] = c.rate_sources
    meta["redacted"] = c.redactor is not None
    return meta


def cmd_report(args: argparse.Namespace) -> int:
    c = _collect(args)
    report = _build(c, args, args.by, sort=args.sort, limit=args.limit)
    gate = None
    if args.fail_over is not None:
        problems = data_problems(c.result, c.found, report.unpriced_models, report.unknown_tiers)
        gate = Gate("cost_total", args.fail_over, report.total.cost_total, args.allow_incomplete, problems)
    meta = _meta("report", args, c)
    meta.update(
        {
            "inputs": [c.shown_path(p) for p in args.input] if args.input else None,
            "scan": _scan_meta(c),
            "sort": args.sort,
            "limit": args.limit,
            "gate": gate.as_dict() if gate else None,
        }
    )
    _emit(args, report, meta, c.currency)
    if not args.quiet:
        for note in _notes(args, c, report):
            print(note, file=sys.stderr)
        if args.output:
            print(f"已寫入：{args.output}", file=sys.stderr)
        if args.csv:
            print(f"已匯出 CSV：{args.csv}", file=sys.stderr)
    return _check_gate(gate, lambda v: money(v, c.currency), args.quiet)


# ---------------------------------------------------------------- html


def cmd_html(args: argparse.Namespace) -> int:
    c = _collect(args)
    by_date = _build(c, args, ("date",))
    by_model = _build(c, args, ("model",), sort="cost")
    by_project = _build(c, args, ("project",), sort="cost")
    by_source = _build(c, args, ("source",), sort="cost")
    notes = [n.removeprefix("注意：") for n in _notes(args, c, by_date)[2:] if not n.startswith("  ")]
    footer = [
        f"由 tokencost {__version__} 產生。費率表：{c.rate_source}（指紋 {c.rates.fingerprint}）。"
        f"日期以 UTC{format_utc_offset(args.utc_offset)} 切日。",
        f"掃描 {c.result.files_scanned:,} 個檔案、{len(c.result.usages):,} 次請求"
        f"（已合併 {c.result.duplicates:,} 筆重複紀錄）。"
        + (f"金額以 {c.currency} 計（1 {c.rates.currency} = {c.factor:g} {c.currency}）。" if c.factor != 1 else ""),
        "快取命中率＝快取讀取 ÷ 全部輸入（輸入＋快取寫入＋快取讀取）；"
        "快取節省率＝因快取省下的金額 ÷ 完全不用快取時的金額。",
    ]
    ctx = HtmlContext(
        title=args.title,
        currency=c.currency,
        utc_offset=args.utc_offset,
        total=by_date.total,
        by_date=[(k[0], t) for k, t in by_date.rows],
        by_model=[(k[0], t) for k, t in by_model.rows],
        by_project=[(k[0], t) for k, t in by_project.rows],
        by_source=[(k[0], t) for k, t in by_source.rows],
        sessions=by_date.sessions,
        top_sessions=args.top,
        first_ts=by_date.first_ts,
        last_ts=by_date.last_ts,
        footer=footer,
        notes=notes,
    )
    _write_text(args.output, render_html(ctx))
    if not args.quiet:
        for note in _notes(args, c, by_date):
            print(note, file=sys.stderr)
        total = by_date.total
        print(
            f"已產生 HTML 報表：{args.output}（總費用 {money(total.cost_total, c.currency)}，"
            f"快取命中率 {format_percent(total.cache_hit_rate)}）",
            file=sys.stderr,
        )
    return EXIT_OK


# ---------------------------------------------------------------- compare


def _path_label(path: Path) -> str:
    resolved = path.expanduser().resolve()
    return resolved.name or str(resolved)


def _side_notes(
    side: str, label: str, c: Collected, unpriced: Mapping[str, int], unknown: Mapping[tuple[str, str], int]
) -> list[str]:
    """compare／audit 每份資料的簡短摘要與提醒。"""
    r = c.result
    notes = [f"{side}（{label}）：掃描 {r.files_scanned:,} 個檔案、{len(r.usages):,} 次請求，耗時 {c.elapsed:.1f} 秒。"]
    if r.bad_lines:
        notes.append(f"注意：{side} 略過 {r.bad_lines:,} 行無法解析的紀錄。")
    if c.found.unreadable:
        notes.append(f"注意：{side} 有 {len(c.found.unreadable):,} 個資料夾列不出內容，裡面的紀錄沒有計入。")
    if r.file_errors:
        notes.append(f"注意：{side} 有 {len(r.file_errors):,} 個檔案讀取失敗或不完整（讀得到的部分已計入）。")
    if r.unrecognized:
        notes.append(f"注意：{side} 有 {len(r.unrecognized):,} 個檔案{UNRECOGNIZED}，沒有計入。")
    if c.found.skipped_zst:
        notes.append(f"注意：{side} 略過 {len(c.found.skipped_zst):,} 個壓縮紀錄（.zst），因為找不到 zstd 解壓方式。")
    if unpriced:
        notes.append(f"注意：{side} 有 {sum(unpriced.values()):,} 次請求的模型沒有費率：{'、'.join(sorted(unpriced))}")
    general = ([_tier_note(unknown)] if unknown else []) + _coverage_notes(c) + _missing_notes(c.found)
    return notes + [f"注意：{side}：{n.removeprefix('注意：')}" for n in general]


def _change_percent(a: Summary, b: Summary) -> float | None:
    """B 的總費用比 A 多百分之幾；A 是 0 而 B 不是時沒有意義，回傳 None。"""
    before, after = a.totals.cost_total, b.totals.cost_total
    if before == 0:
        return 0.0 if after == 0 else None
    return (after - before) / before * 100


def cmd_compare(args: argparse.Namespace) -> int:
    label_a = args.label_a or ("資料 A" if args.redact else _path_label(args.path_a))
    label_b = args.label_b or ("資料 B" if args.redact else _path_label(args.path_b))
    if label_a == label_b:
        label_a, label_b = f"{label_a}（A）", f"{label_b}（B）"
    sides: list[tuple[Collected, Summary]] = []
    for path, label in ((args.path_a, label_a), (args.path_b, label_b)):
        c = _collect(args, [path])
        summary = summarize(
            c.result.usages,
            c.rates,
            label=label,
            filters=c.filters,
            utc_offset=args.utc_offset,
            currency_factor=c.factor,
            idle_gap=args.idle_gap * 60,
            bucket_symbol=currency_symbol(c.currency),
        )
        sides.append((c, summary))
    (ca, a), (cb, b) = sides
    currency = ca.currency
    rate_note = f"（1 {ca.rates.currency} = {ca.factor:g} {currency}）" if ca.factor != 1 else ""
    note = (
        f"費率表：{ca.rate_source}；金額以 {currency} 計{rate_note}；"
        f"實際工作時間不含超過 {args.idle_gap:g} 分鐘的停頓；日期以 UTC{format_utc_offset(args.utc_offset)} 切日。"
    )

    side_notes = _side_notes("A", label_a, ca, a.unpriced_models, a.unknown_tiers)
    side_notes += _side_notes("B", label_b, cb, b.unpriced_models, b.unknown_tiers)
    side_notes += _rates_age_notes(ca)
    gate = None
    if args.fail_over is not None:
        problems = [
            f"{side}：{problem}"
            for side, c, summary in (("A", ca, a), ("B", cb, b))
            for problem in data_problems(c.result, c.found, summary.unpriced_models, summary.unknown_tiers)
        ]
        gate = Gate("cost_change_percent", args.fail_over, _change_percent(a, b), args.allow_incomplete, problems)

    if args.format == "html":
        target = args.output or DEFAULT_COMPARE_HTML
        ctx = CompareContext(
            a=a,
            b=b,
            title=args.title,
            currency=currency,
            utc_offset=args.utc_offset,
            footer=[f"由 tokencost {__version__} 產生。{note}"],
            notes=[n.removeprefix("注意：") for n in side_notes],
        )
        _write_text(target, render_compare_html(ctx))
    else:
        if args.format == "json":
            meta = _meta("compare", args, ca)
            meta.update(
                {
                    "idle_gap_minutes": args.idle_gap,
                    "paths": {"a": ca.shown_path(args.path_a), "b": cb.shown_path(args.path_b)},
                    "scan": {"a": _scan_meta(ca), "b": _scan_meta(cb)},
                    "gate": gate.as_dict() if gate else None,
                }
            )
            text = json.dumps(compare_dict(a, b, meta), ensure_ascii=False, indent=2)
        elif args.format == "markdown":
            text = render_compare_markdown(a, b, currency, note)
        else:
            text = render_compare_table(a, b, currency)
        if args.output:
            _write_text(args.output, text)
        else:
            print(text.rstrip("\n"))
        target = args.output
    sys.stdout.flush()  # 導向管線時確保結果先出現、提醒在後
    if not args.quiet:
        for line in side_notes:
            print(line, file=sys.stderr)
        if args.format != "markdown":
            print(note, file=sys.stderr)
        if target:
            print(f"已寫入：{target}", file=sys.stderr)
    return _check_gate(gate, lambda v: f"{v:+.1f}%", args.quiet)


# ---------------------------------------------------------------- audit


def cmd_audit(args: argparse.Namespace) -> int:
    c = _collect(args, list(args.paths) or None)
    config = AuditConfig(
        context_threshold=args.context_threshold,
        cache_min_tokens=args.cache_min,
        cache_drop_ratio=args.cache_drop,
        loop_window=args.loop_window,
        loop_min_requests=args.loop_requests,
        loop_max_output=args.loop_max_output,
        repeat_min=args.repeat,
    )
    result = audit(
        c.result.usages,
        c.rates,
        filters=c.filters,
        utc_offset=args.utc_offset,
        currency_factor=c.factor,
        config=config,
    )
    gate = None
    if args.fail_over is not None:
        problems = data_problems(c.result, c.found, result.unpriced_models, result.unknown_tiers)
        gate = Gate("waste_total", args.fail_over, result.waste_total, args.allow_incomplete, problems)
    if args.format == "json":
        meta = _meta("audit", args, c)
        meta.update(
            {
                "paths": [c.shown_path(p) for p in args.paths] or None,
                "scan": _scan_meta(c),
                "gate": gate.as_dict() if gate else None,
            }
        )
        text = json.dumps(audit_dict(result, meta, args.utc_offset), ensure_ascii=False, indent=2)
    elif args.format == "markdown":
        text = render_audit_markdown(result, c.currency, args.utc_offset, args.top)
    else:
        text = render_audit_table(result, c.currency, args.utc_offset, args.top)
    if args.output:
        _write_text(args.output, text)
    else:
        print(text.rstrip("\n"))
    sys.stdout.flush()
    if not args.quiet:
        label = "、".join(c.shown_path(p) for p in args.paths) or "本機紀錄"
        notes = _side_notes("資料", label, c, result.unpriced_models, result.unknown_tiers)
        for line in notes + _rates_age_notes(c):
            print(line, file=sys.stderr)
        rate_note = f"（1 {c.rates.currency} = {c.factor:g} {c.currency}）" if c.factor != 1 else ""
        print(f"費率表：{c.rate_source}；金額以 {c.currency} 計{rate_note}。估算浪費是上限估計。", file=sys.stderr)
        if args.output:
            print(f"已寫入：{args.output}", file=sys.stderr)
    return _check_gate(gate, lambda v: money(v, c.currency), args.quiet)


# ---------------------------------------------------------------- watch


def cmd_watch(args: argparse.Namespace) -> int:
    if args.format == "json" and not args.once:
        raise CliError("watch 的 --format json 要和 --once 一起使用")
    if args.on_alert and not args.budget:
        raise CliError("--on-alert 需要 --budget：沒有預算就不知道什麼時候要通知")
    filters = _filters(args)
    rates, currency, factor = _money(args)
    inputs = list(args.paths) or None
    can_zst = detect_backend() is not None
    _discover(args, inputs, can_zst)  # 先檢查參數與路徑，有錯就在進入迴圈前停下
    cache = ParseCache.disabled() if args.no_cache else ParseCache.open()
    lookback = lookback_seconds(args.mode, args.window)
    fixed_now = None
    if args.at is not None:
        at = args.at if args.at.tzinfo else args.at.replace(tzinfo=timezone(args.utc_offset))
        fixed_now = at.timestamp()

    def snapshot(clock_now: float) -> WindowStatus:
        now = fixed_now if fixed_now is not None else clock_now
        try:
            found, homes, _ = _discover(args, inputs, can_zst)
        except CliError as e:  # 開始時還在的資料夾不見了（例如網路磁碟斷線）：交給迴圈決定要不要重試
            raise OSError(str(e)) from None
        # 一個紀錄檔都沒有（例如排程用錯帳號）：不能當作沒花錢
        some = found.files or found.skipped_zst or found.unreadable
        lost = [] if some else [str(_no_logs(args, inputs, homes)).rstrip("。")]
        # 最後修改時間早於回溯範圍的檔案不可能有視窗內的紀錄，不用解析；讀不到修改時間的照樣掃描，才會回報錯誤
        since = now - lookback - 60
        recent = {f for f in found.files if not _untouched(f.path, since)}
        found.skipped_zst = [p for p in found.skipped_zst if not _untouched(p, since)]
        result = scan([f for f in found.files if f in recent], args.jobs, cache, persist=False)
        missing = result.missing_parents
        # 分叉來源很久沒動：要一起讀，複製過來的歷史才不會算成現在的用量。Codex 的檔名含有 session id，只讀缺的那幾個
        while more := {
            f for f in found.files if f not in recent and any(s in Path(f.path).name for s in result.missing_parents)
        }:
            recent |= more
            result = scan([f for f in found.files if f in recent], args.jobs, cache, persist=False)
            _forgive_old_files(result, since)
        missing = missing & result.missing_parents
        status = compute_status(
            result.usages,
            rates,
            now=now,
            window=args.window,
            mode=args.mode,
            budget=args.budget,
            warn_ratio=args.warn,
            filters=filters,
            utc_offset=args.utc_offset,
            currency_factor=factor,
        )
        status.allow_incomplete = args.allow_incomplete
        status.problems = lost + data_problems(result, found, status.unpriced, status.unknown_tiers)
        # 沒有費率的請求，畫面本來就會提醒（標 *），這裡不重複
        status.notes += [f"注意：{p}。" for p in lost + data_problems(result, found, {}, status.unknown_tiers)]
        if not lost:
            status.notes += _missing_notes(found)
        if missing:
            status.notes.append(
                f"注意：{len(missing):,} 個分叉來源的工作階段找不到，複製過來的舊用量可能算進這個視窗，金額可能偏高。"
            )
        return status

    live = not args.once
    ansi = live and enable_ansi(sys.stdout)
    color = ansi and not args.no_color and not os.environ.get("NO_COLOR")

    def render(status: WindowStatus) -> str:
        if args.format == "json":
            meta = _meta_base("watch", args, rates, currency, factor)
            meta["paths"] = [str(p) for p in args.paths] or None
            return json.dumps(status_dict(status, meta), ensure_ascii=False, indent=2)
        return render_status(status, currency, args.utc_offset, color=color, interval=args.interval if live else None)

    alert = None
    if args.on_alert:
        alert = Alerter(lambda status: run_alert(args.on_alert, alert_environment(status, currency)))
    try:
        return run_watch(snapshot, render, interval=args.interval, once=args.once, clear=ansi, alert=alert)
    except OSError as e:
        if _reader_closed(e):
            raise
        raise CliError(f"讀不到紀錄：{e}", EXIT_FAILURE) from None  # 只有 --once 會走到這裡
    finally:
        cache.save()


# ---------------------------------------------------------------- rates / formats / init-rates


def _price(v: float) -> str:
    return f"{v:g}"


def _table(header: list[str], rows: list[list[str]], left: set[int]) -> list[str]:
    widths = [max(display_width(r[i]) for r in [header, *rows]) for i in range(len(header))]

    def fmt(r: list[str]) -> str:
        cells = [
            c + " " * (w - display_width(c)) if i in left else " " * (w - display_width(c)) + c
            for i, (c, w) in enumerate(zip(r, widths, strict=True))
        ]
        return "  ".join(cells).rstrip()

    return [fmt(header), "  ".join("-" * w for w in widths), *(fmt(r) for r in rows)]


def _effective(rates: ModelRates) -> datetime:
    """這段調價的生效時間（UTC）。用加法換算：Windows 的 fromtimestamp 不接受 1970 年以前的時間。"""
    return datetime(1970, 1, 1, tzinfo=UTC) + timedelta(seconds=rates.effective_from)


def _tiers_text(m: ModelRates) -> str:
    """方案倍率的簡短寫法；快取讀取的倍率不同時另外標出來。"""
    parts = []
    for name, p in m.service_tiers.items():
        note = f"（讀取 {p.cache_read:.4g}）" if p.cache_read != p.input else ""
        parts.append(f"{name} {p.input:.4g}{note}")
    return "、".join(parts) or "—"


def cmd_rates(args: argparse.Namespace) -> int:
    rates = _load_rates(args.rates)

    def segment(m: ModelRates) -> dict[str, Any]:
        def prices(p: Prices) -> dict[str, float]:
            return {f: getattr(p, f) for f in PRICE_FIELDS}

        return {
            **prices(m.base),
            "long_context": prices(m.long_context) if m.long_context else "same",
            "long_context_threshold": rates.threshold_for(m),
            "service_tiers": {name: prices(p) for name, p in sorted(m.service_tiers.items())},
        }

    if args.format == "json":
        data = {
            "tool": "tokencost",
            "version": __version__,
            "schema_version": SCHEMA_VERSION,
            "command": "rates",
            "sources": rates.sources,
            "fingerprint": rates.fingerprint,
            "prices_checked": {source: day.isoformat() for source, day in rates.prices_checked.items()},
            "currency": rates.currency,
            "long_context_threshold": rates.threshold,
            "exchange_rates": rates.exchange_rates,
            "models": [
                {
                    "pattern": m.pattern,
                    **segment(m),
                    "price_changes": [{"effective_from": _effective(c).isoformat(), **segment(c)} for c in m.changes],
                    "source": m.source,
                }
                for m in rates.models
            ],
        }
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return EXIT_OK

    header = ["模型", "輸入", "輸出", "推理", "寫5m", "寫1h", "讀取", "長上下文", "門檻", "方案倍率", "來源"]
    rows = []
    for m in rates.models:
        source = "內建" if m.source == rates.sources[0] and len(rates.sources) == 1 else m.source
        for s in (m, *m.changes):
            long_ctx = "不加價"
            if s.long_context:
                long_ctx = "/".join(_price(getattr(s.long_context, f)) for f in PRICE_FIELDS)
            label = m.pattern
            if s is not m:  # 調價接在原價下面，各佔一列
                start = _effective(s)
                midnight = start.hour == start.minute == start.second == 0
                label = f"  {start:{'%Y-%m-%d' if midnight else '%Y-%m-%d %H:%M:%S'}} 起"
            rows.append(
                [
                    label,
                    *(_price(getattr(s.base, f)) for f in PRICE_FIELDS),
                    long_ctx,
                    f"{rates.threshold_for(s):,}",
                    _tiers_text(s),
                    source,
                ]
            )
    checked = "、".join(f"{source} {day}" for source, day in rates.prices_checked.items())
    print(f"費率表：{rates.source}（指紋 {rates.fingerprint}）")
    if checked:
        print(f"查價日期：{checked}")
    print(f"單位：{rates.currency} / 每 100 萬 token；長上下文欄位順序同左（輸入/輸出/推理/寫5m/寫1h/讀取）")
    if rates.exchange_rates:
        fx = "、".join(f"1 {rates.currency} = {v:g} {k}" for k, v in sorted(rates.exchange_rates.items()))
        print(f"匯率：{fx}")
    if any(m.changes for m in rates.models):
        print("調價：標「起」的列是調價後的價格，依每筆用量的時間選價；生效時間以 UTC 計")
    print()
    for line in _table(header, rows, left={0, 7, 9, 10}):
        print(line)
    return EXIT_OK


def cmd_formats(args: argparse.Namespace) -> int:
    rows = []
    for a in ADAPTERS:
        home = f"~/{a.home_name}" if a.home_name else "（用 --input 指定）"
        rows.append([a.name, a.label, a.formats, home])
    for line in _table(["名稱", "說明", "格式", "預設位置"], rows, left={0, 1, 2, 3}):
        print(line)
    print()
    print("--input 的檔案會自動偵測格式；偵測不到時可用 --adapter 名稱 指定。")
    return EXIT_OK


def cmd_init_rates(args: argparse.Namespace) -> int:
    target = Path(args.path).expanduser() if args.path else user_rates_path()
    if target.is_dir():
        raise CliError(f"{target} 是資料夾，請指定檔案路徑")
    if target.exists() and not args.force:
        raise CliError(f"{target} 已經存在，沒有覆蓋（要覆蓋請加 --force）", EXIT_FAILURE)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        write_atomic(target, bundled_rates_text())
    except OSError as e:
        raise CliError(f"無法寫入 {target}：{e.strerror or e}", EXIT_FAILURE) from None
    print(f"已寫入費率表：{target}")
    if target.resolve() == user_rates_path().resolve():
        print("之後執行 tokencost 會自動疊上這份費率表；可以只留下要修改的模型。")
    else:
        print(f"使用時加上 --rates {target}，或設定環境變數 {RATES_ENV}。")
    return EXIT_OK


# ---------------------------------------------------------------- doctor / cache / schema


def cmd_doctor(args: argparse.Namespace) -> int:
    homes: dict[str, Path] = {}
    for tool in LOCAL_TOOLS:
        given = getattr(args, f"{tool.name}_dir")
        home = Path(given).expanduser() if given else tool.default_home()
        assert home is not None
        homes[tool.name] = home
    checks = run_checks(homes, args.rates or [], datetime.now(UTC).date())
    failed = any(c.status == FAIL for c in checks)
    if args.format == "json":
        data = {
            "tool": "tokencost",
            "version": __version__,
            "schema_version": SCHEMA_VERSION,
            "command": "doctor",
            "ok": not failed,
            "checks": [dataclasses.asdict(c) for c in checks],
        }
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        for c in checks:
            print(f"{MARKS[c.status]} {c.message}")
            if c.advice:
                print(f"       → {c.advice}")
        print()
        warnings = sum(c.status == WARN for c in checks)
        if failed:
            print("有錯誤要先處理，否則金額會不準或無法統計。")
        elif warnings:
            print(f"可以統計，但有 {warnings} 項注意，請看上面的說明。")
        else:
            print("可以正常統計。")
    return EXIT_FAILURE if failed else EXIT_OK


def cmd_cache(args: argparse.Namespace) -> int:
    if args.clear:
        try:
            removed = clear_cache()
        except OSError as e:
            raise CliError(f"無法刪除快取：{e.strerror or e}（{e.filename}）", EXIT_FAILURE) from None
        print("已清除快取，下次執行會重新解析紀錄檔。" if removed else "沒有快取可以清除。")
        return EXIT_OK
    info = cache_info()
    print(f"位置：{info.path}")
    if not info.size:
        print("狀態：還沒有快取")
    elif info.usable:
        print(f"狀態：{info.size / 2**20:.1f} MB，存了 {info.files:,} 個紀錄檔的解析結果")
    else:
        print(f"狀態：{info.size / 2**20:.1f} MB，由其他版本產生或已損壞，下次執行會重建")
    print("內容：用量數字、模型、專案路徑與 session，不含對話內容。清除：tokencost cache --clear")
    return EXIT_OK


def cmd_schema(args: argparse.Namespace) -> int:
    print(json.dumps(SCHEMAS[args.name], ensure_ascii=False, indent=2))
    return EXIT_OK


# ---------------------------------------------------------------- 進入點


def _setup_streams() -> None:
    # 輸出一律用 UTF-8：導向檔案或管線（Git Bash、jq、其他程式）時才不會變成系統碼頁的亂碼；
    # 真正的 Windows 主控台 Python 會改用寬字元 API 輸出，不受影響。
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            with contextlib.suppress(ValueError, OSError):
                reconfigure(encoding="utf-8", errors="replace")


def _with_default_command(argv: Sequence[str]) -> list[str]:
    args: list[str] = []
    for arg in argv:
        if args and args[-1] == "--utc-offset" and re.match(r"-\d", arg):
            args[-1] += f"={arg}"  # argparse 會把 -05:00 當成另一個參數，合併成等號的寫法
        else:
            args.append(arg)
    if not args or (args[0] not in COMMANDS and args[0] not in ("-h", "--help", "--version")):
        args.insert(0, "report")
    return args


def _reader_closed(e: Exception) -> bool:
    """讀的那一端先關了，例如 tokencost | head。Windows 丟出的是 EINVAL，不是 BrokenPipeError。"""
    return isinstance(e, BrokenPipeError) or (
        os.name == "nt" and isinstance(e, OSError) and e.errno == errno.EINVAL and e.filename is None
    )


def _run(argv: Sequence[str]) -> int:
    try:
        args = build_parser().parse_args(_with_default_command(argv))
        args.redactor = Redactor() if getattr(args, "redact", False) else None
        handler: Callable[[argparse.Namespace], int] = args.handler
        return handler(args)
    except SystemExit as e:  # argparse 的 --help、--version 與參數錯誤
        return e.code if isinstance(e.code, int) else (EXIT_OK if e.code is None else EXIT_USAGE)


def main(argv: Sequence[str] | None = None) -> int:
    _setup_streams()
    try:
        code = _run(sys.argv[1:] if argv is None else argv)
        sys.stdout.flush()  # 寫不出去的話在這裡處理，不要等到 Python 結束時才顯示錯誤
        return code
    except CliError as e:
        print(f"tokencost: 錯誤：{e}", file=sys.stderr)
        return e.code
    except KeyboardInterrupt:
        print("\ntokencost: 已中斷", file=sys.stderr)
        return EXIT_INTERRUPTED
    except Exception as e:
        if _reader_closed(e):  # 不是錯誤訊息要處理的事
            with contextlib.suppress(OSError, ValueError):
                os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
            return EXIT_FAILURE
        if os.environ.get(DEBUG_ENV):
            raise
        print(
            f"tokencost: 內部錯誤：{type(e).__name__}: {e}\n（設定環境變數 {DEBUG_ENV}=1 可以看完整錯誤訊息）",
            file=sys.stderr,
        )
        return EXIT_FAILURE
