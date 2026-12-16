"""命令列介面。

結束代碼：
    0    成功
    1    執行失敗（找不到任何紀錄檔、無法寫入輸出檔、init-rates 的目標已存在、內部錯誤）
    2    用法或設定錯誤（參數不合法、費率表有問題、指定的路徑不存在）
    130  使用者按 Ctrl+C 中斷
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import sys
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, NoReturn

from . import __version__
from .adapters import ADAPTERS, AUTO, LOCAL_TOOLS, NAMES
from .audit import AuditConfig, audit, audit_dict, render_audit_markdown, render_audit_table
from .cache import CACHE_ENV, ParseCache
from .compare import compare_dict, currency_symbol, render_compare_markdown, render_compare_table
from .discovery import Discovery, discover_inputs, discover_local
from .formatters import display_width, format_percent, money, render_json, render_table, write_csv
from .html_compare import CompareContext, render_compare_html
from .html_report import SOURCE_LABELS, HtmlContext, render_html
from .metrics import Summary, summarize
from .rates import (
    PRICE_FIELDS,
    RATES_ENV,
    RatesError,
    RateTable,
    bundled_rates_text,
    resolve_rates,
    user_rates_path,
)
from .report import DEFAULT_GROUP_BY, DIMENSIONS, SORT_KEYS, Filters, Report, build_report
from .scanner import ScanResult, default_jobs, scan
from .watch import BLOCK, ROLLING, compute_status, enable_ansi, lookback_seconds, render_status, run_watch
from .zstd import BACKEND_ENV, detect_backend

EXIT_OK = 0
EXIT_FAILURE = 1
EXIT_USAGE = 2
EXIT_INTERRUPTED = 130

COMMANDS = ("report", "html", "compare", "audit", "watch", "rates", "formats", "init-rates")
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

差額一律是 B − A；變化是 (B − A) ÷ A。每分鐘燃燒率＝總費用 ÷ 實際工作分鐘數（超過 --idle-gap 的停頓不算）。
"""

AUDIT_EPILOG = """\
範例：
  tokencost audit                                  稽核本機全部紀錄
  tokencost audit runs\\codex --since 2026-12-01    稽核指定資料夾
  tokencost audit --context-threshold 150000 --top 20
  tokencost audit --format markdown -o 稽核.md

找三類問題：快取失效（快取讀取突然歸零或暴跌）、Context 膨脹（單次輸入超過門檻）、
疑似死循環（連續好幾次輸出完全相同，或短時間大量低產出的請求）。估算浪費是上限估計，見 README。
"""

WATCH_EPILOG = """\
範例：
  tokencost watch --budget 20                        本機紀錄，5 小時區塊、預算 20 美元，每 10 秒刷新
  tokencost watch --window 5h --budget 600 --currency TWD
  tokencost watch runs\\codex --mode rolling --window 1h
  tokencost watch --budget 20 --once                 只算一次就結束（超過預算時結束代碼為 3）
  tokencost watch --budget 20 --once --at 2026-12-13T18:00

block 模式：依請求切出固定長度的區塊（開始時間取整點），對齊訂閱制「每 5 小時重置」的額度；
rolling 模式：單純的最近 N 小時。按 Ctrl+C 結束。
"""

TOP_EPILOG = """\
省略指令時等同 report，例如 `tokencost --by model` 就是 `tokencost report --by model`。
各指令的參數：tokencost <指令> --help
"""


def _add_scope_args(p: argparse.ArgumentParser, inputs: bool = True) -> None:
    """report、html、compare、audit、watch 共用：資料來源、篩選、時區與幣別。

    inputs=False 時不加 --input 與各工具的資料夾參數（那些指令用位置參數指定路徑）。
    """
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
        for a in LOCAL_TOOLS:
            env = f"環境變數 {a.home_env} 或 " if a.home_env else ""
            s.add_argument(f"--{a.name}-dir", metavar="DIR", help=f"{a.label} 資料夾（預設{env}~/{a.home_name}）")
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
    o.add_argument("--once", action="store_true", help="只算一次就結束（超過預算時結束代碼為 3），適合自動化")
    o.add_argument("--at", type=parse_datetime_arg, metavar="DATETIME", help="改看這個時間點的狀態（預設現在）")
    o.add_argument("--no-color", action="store_true", help="不使用顏色（也可以設定環境變數 NO_COLOR）")
    _add_scope_args(p, inputs=False)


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
        where = f"--source {args.source} 沒有預設資料夾，請用 --input 指定檔案"
    return CliError(f"找不到任何紀錄檔（找過：{where}）。", EXIT_FAILURE)


def _collect(args: argparse.Namespace, inputs: list[Path] | None = None) -> Collected:
    """完整流程：費率表 → 找檔 → 解析（含快取）→ 篩選條件。inputs 為 None 時用 --input。"""
    filters = _filters(args)
    rates, currency, factor = _money(args)
    if inputs is None:
        inputs = getattr(args, "input", None)
    started = time.perf_counter()
    found, homes, explicit = _discover(args, inputs, detect_backend() is not None)
    if not found.files and not found.skipped_zst:
        raise _no_logs(args, inputs, homes)
    cache = ParseCache.disabled() if args.no_cache else ParseCache.open()
    result = scan(found.files, args.jobs, cache)
    return Collected(
        rates, currency, factor, found, result, filters, homes, explicit, time.perf_counter() - started, cache
    )


def _label(source: str) -> str:
    return SOURCE_LABELS.get(source, source)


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
        f"費率表：{rates.source}；{money_note}；長上下文門檻：單次輸入（含快取讀寫）> {rates.threshold:,} token"
        f"（模型另有設定者除外）；日期以 UTC{format_utc_offset(args.utc_offset)} 切日。"
    )
    for name in sorted(c.explicit_homes | ({args.source} & set(c.homes))):
        if not result.files_by_source.get(name) and not (name == "codex" and found.skipped_zst):
            notes.append(f"在 {c.homes[name]} 沒有找到 {_label(name)} 的紀錄檔。")
    if report.unpriced_models:
        models = "、".join(
            f"{m}（{n:,} 次）" for m, n in sorted(report.unpriced_models.items(), key=lambda x: (-x[1], x[0]))
        )
        notes.append(f"注意：以下模型在費率表找不到費率，金額沒有算進去（標「未定價」或 *）：{models}")
    if result.bad_lines:
        examples = "、".join(f"{p}（{n:,} 行）" for p, n in result.bad_line_files[:3])
        files = len(result.bad_line_files)
        notes.append(f"注意：略過 {result.bad_lines:,} 行無法解析的紀錄（{files:,} 個檔案，例如 {examples}）。")
    if result.file_errors:
        notes.append(f"注意：{len(result.file_errors):,} 個檔案讀取失敗或不完整（讀得到的部分已計入）：")
        notes.extend(f"  {p}：{e}" for p, e in result.file_errors[:MAX_LISTED])
        if len(result.file_errors) > MAX_LISTED:
            notes.append(f"  …另有 {len(result.file_errors) - MAX_LISTED:,} 個（--format json 可看完整清單）")
    if result.unrecognized:
        examples = "、".join(result.unrecognized[:3])
        notes.append(
            f"注意：{len(result.unrecognized):,} 個檔案認不出格式，沒有計入（例如 {examples}）。"
            "可用 --adapter 指定格式，tokencost formats 看支援哪些格式。"
        )
    if found.skipped_zst:
        notes.append(
            f"注意：略過 {len(found.skipped_zst):,} 個壓縮紀錄（.zst），因為找不到 zstd 解壓方式"
            f"（環境變數 {BACKEND_ENV}={os.environ.get(BACKEND_ENV, '') or '未設定'}）。"
            "改用 Python 3.14 以上、pip install zstandard，或安裝 zstd 命令列工具即可一併統計。"
        )
    if found.shadowed:
        notes.append(f"同一份紀錄有 {len(found.shadowed):,} 個重複副本（例如 .jsonl 與 .jsonl.zst），只算一次。")
    return notes


def _scan_meta(c: Collected) -> dict[str, Any]:
    result, found = c.result, c.found
    return {
        "files": result.files_scanned,
        "files_by_source": dict(sorted(result.files_by_source.items())),
        "requests": len(result.usages),
        "duplicates_merged": result.duplicates,
        "bad_lines": result.bad_lines,
        "bad_line_files": [{"path": p, "bad_lines": n} for p, n in result.bad_line_files],
        "file_errors": [{"path": p, "error": e} for p, e in result.file_errors],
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


def _open_output(path: str, csv_file: bool) -> Any:
    try:
        if csv_file:
            # utf-8-sig：Excel 直接開也不會亂碼
            return open(path, "w", encoding="utf-8-sig", newline="")
        return open(path, "w", encoding="utf-8", newline="\n")
    except OSError as e:
        raise CliError(f"無法寫入 {path}：{e.strerror or e}", EXIT_FAILURE) from None


def _render(fmt: str, report: Report, meta: dict[str, Any], currency: str) -> str:
    if fmt == "json":
        return render_json(report, meta)
    return render_table(report, currency)


def _emit(args: argparse.Namespace, report: Report, meta: dict[str, Any], currency: str) -> None:
    if args.output:
        with _open_output(args.output, args.format == "csv") as fh:
            if args.format == "csv":
                write_csv(report, fh)
            else:
                fh.write(_render(args.format, report, meta, currency) + "\n")
    elif args.format == "csv":
        write_csv(report, sys.stdout, lineterminator="\n")
    else:
        print(_render(args.format, report, meta, currency))
    sys.stdout.flush()
    if args.csv:
        with _open_output(args.csv, True) as fh:
            write_csv(report, fh)


def _meta(args: argparse.Namespace, c: Collected) -> dict[str, Any]:
    return {
        "tool": "tokencost",
        "version": __version__,
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "currency": c.currency,
        "rates_currency": c.rates.currency,
        "exchange_rate": c.factor,
        "rates_sources": c.rates.sources,
        "long_context_threshold": c.rates.threshold,
        "utc_offset": format_utc_offset(args.utc_offset),
        "filters": {
            "since": args.since.isoformat() if args.since else None,
            "until": args.until.isoformat() if args.until else None,
            "project": args.project,
            "model": args.model,
            "source": args.source,
        },
        "inputs": [str(p) for p in args.input] if getattr(args, "input", None) else None,
        "scan": _scan_meta(c),
    }


def cmd_report(args: argparse.Namespace) -> int:
    c = _collect(args)
    report = _build(c, args, args.by, sort=args.sort, limit=args.limit)
    meta = _meta(args, c)
    meta.update({"sort": args.sort, "limit": args.limit})
    _emit(args, report, meta, c.currency)
    if not args.quiet:
        for note in _notes(args, c, report):
            print(note, file=sys.stderr)
        if args.output:
            print(f"已寫入：{args.output}", file=sys.stderr)
        if args.csv:
            print(f"已匯出 CSV：{args.csv}", file=sys.stderr)
    return EXIT_OK


# ---------------------------------------------------------------- html


def cmd_html(args: argparse.Namespace) -> int:
    c = _collect(args)
    by_date = _build(c, args, ("date",))
    by_model = _build(c, args, ("model",), sort="cost")
    by_project = _build(c, args, ("project",), sort="cost")
    by_source = _build(c, args, ("source",), sort="cost")
    notes = [n.removeprefix("注意：") for n in _notes(args, c, by_date)[2:] if not n.startswith("  ")]
    footer = [
        f"由 tokencost {__version__} 產生。費率表：{c.rates.source}。"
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
    page = render_html(ctx)
    try:
        Path(args.output).write_text(page, encoding="utf-8", newline="\n")
    except OSError as e:
        raise CliError(f"無法寫入 {args.output}：{e.strerror or e}", EXIT_FAILURE) from None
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


def _side_notes(side: str, label: str, c: Collected) -> list[str]:
    """compare／audit 每份資料的簡短摘要與提醒。"""
    r = c.result
    notes = [f"{side}（{label}）：掃描 {r.files_scanned:,} 個檔案、{len(r.usages):,} 次請求，耗時 {c.elapsed:.1f} 秒。"]
    if r.bad_lines:
        notes.append(f"注意：{side} 略過 {r.bad_lines:,} 行無法解析的紀錄。")
    if r.file_errors:
        notes.append(f"注意：{side} 有 {len(r.file_errors):,} 個檔案讀取失敗或不完整（讀得到的部分已計入）。")
    if r.unrecognized:
        notes.append(f"注意：{side} 有 {len(r.unrecognized):,} 個檔案認不出格式，沒有計入。")
    return notes


def _write_text(path: str, text: str) -> None:
    try:
        Path(path).write_text(text, encoding="utf-8", newline="\n")
    except OSError as e:
        raise CliError(f"無法寫入 {path}：{e.strerror or e}", EXIT_FAILURE) from None


def cmd_compare(args: argparse.Namespace) -> int:
    label_a = args.label_a or _path_label(args.path_a)
    label_b = args.label_b or _path_label(args.path_b)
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
        f"費率表：{ca.rates.source}；金額以 {currency} 計{rate_note}；"
        f"實際工作時間不含超過 {args.idle_gap:g} 分鐘的停頓；日期以 UTC{format_utc_offset(args.utc_offset)} 切日。"
    )

    if args.format == "html":
        target = args.output or DEFAULT_COMPARE_HTML
        ctx = CompareContext(
            a=a,
            b=b,
            title=args.title,
            currency=currency,
            utc_offset=args.utc_offset,
            footer=[f"由 tokencost {__version__} 產生。{note}"],
            notes=[n.removeprefix("注意：") for n in _side_notes("A", label_a, ca) + _side_notes("B", label_b, cb)],
        )
        _write_text(target, render_compare_html(ctx))
    else:
        if args.format == "json":
            meta = {
                "tool": "tokencost",
                "version": __version__,
                "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
                "currency": currency,
                "exchange_rate": ca.factor,
                "rates_sources": ca.rates.sources,
                "idle_gap_minutes": args.idle_gap,
                "paths": {"a": str(args.path_a), "b": str(args.path_b)},
            }
            text = json.dumps(compare_dict(a, b, meta), ensure_ascii=False, indent=2)
        elif args.format == "markdown":
            text = render_compare_markdown(a, b, currency, note)
        else:
            text = render_compare_table(a, b, currency)
        if args.output:
            _write_text(args.output, text if text.endswith("\n") else text + "\n")
        else:
            print(text.rstrip("\n"))
        target = args.output
    sys.stdout.flush()  # 導向管線時確保結果先出現、提醒在後
    if not args.quiet:
        for line in _side_notes("A", label_a, ca) + _side_notes("B", label_b, cb):
            print(line, file=sys.stderr)
        if args.format != "markdown":
            print(note, file=sys.stderr)
        if target:
            print(f"已寫入：{target}", file=sys.stderr)
    return EXIT_OK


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
    if args.format == "json":
        meta = {
            "tool": "tokencost",
            "version": __version__,
            "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "currency": c.currency,
            "exchange_rate": c.factor,
            "rates_sources": c.rates.sources,
            "utc_offset": format_utc_offset(args.utc_offset),
            "paths": [str(p) for p in args.paths] or None,
        }
        text = json.dumps(audit_dict(result, meta, args.utc_offset), ensure_ascii=False, indent=2)
    elif args.format == "markdown":
        text = render_audit_markdown(result, c.currency, args.utc_offset, args.top)
    else:
        text = render_audit_table(result, c.currency, args.utc_offset, args.top)
    if args.output:
        _write_text(args.output, text if text.endswith("\n") else text + "\n")
    else:
        print(text.rstrip("\n"))
    sys.stdout.flush()
    if not args.quiet:
        label = "、".join(str(p) for p in args.paths) or "本機紀錄"
        for line in _side_notes("資料", label, c):
            print(line, file=sys.stderr)
        rate_note = f"（1 {c.rates.currency} = {c.factor:g} {c.currency}）" if c.factor != 1 else ""
        print(f"費率表：{c.rates.source}；金額以 {c.currency} 計{rate_note}。估算浪費是上限估計。", file=sys.stderr)
        if args.output:
            print(f"已寫入：{args.output}", file=sys.stderr)
    return EXIT_OK


# ---------------------------------------------------------------- watch


def _mtime(path: str) -> float:
    try:
        return os.path.getmtime(path)
    except OSError:
        return 0.0


def cmd_watch(args: argparse.Namespace) -> int:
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

    def snapshot(clock_now: float) -> Any:
        now = fixed_now if fixed_now is not None else clock_now
        found, _, _ = _discover(args, inputs, can_zst)
        # 最後修改時間早於回溯範圍的檔案不可能有視窗內的紀錄，不用解析
        recent = [f for f in found.files if _mtime(f.path) >= now - lookback - 60]
        result = scan(recent, args.jobs, cache, persist=False)
        return compute_status(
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

    live = not args.once
    ansi = live and enable_ansi(sys.stdout)
    color = ansi and not args.no_color and not os.environ.get("NO_COLOR")

    def render(status: Any) -> str:
        return render_status(status, currency, args.utc_offset, color=color, interval=args.interval if live else None)

    try:
        return run_watch(snapshot, render, interval=args.interval, once=args.once, clear=ansi)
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


def cmd_rates(args: argparse.Namespace) -> int:
    rates = _load_rates(args.rates)

    def prices(p: Any) -> dict[str, float]:
        return {f: getattr(p, f) for f in PRICE_FIELDS}

    if args.format == "json":
        data = {
            "sources": rates.sources,
            "currency": rates.currency,
            "long_context_threshold": rates.threshold,
            "exchange_rates": rates.exchange_rates,
            "models": [
                {
                    "pattern": m.pattern,
                    **prices(m.base),
                    "long_context": prices(m.long_context) if m.long_context else "same",
                    "long_context_threshold": rates.threshold_for(m),
                    "source": m.source,
                }
                for m in rates.models
            ],
        }
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return EXIT_OK

    header = ["模型", "輸入", "輸出", "推理", "寫5m", "寫1h", "讀取", "長上下文", "門檻", "來源"]
    rows = []
    for m in rates.models:
        long_ctx = "不加價"
        if m.long_context:
            long_ctx = "/".join(_price(getattr(m.long_context, f)) for f in PRICE_FIELDS)
        source = "內建" if m.source == rates.sources[0] and len(rates.sources) == 1 else m.source
        rows.append(
            [
                m.pattern,
                *(_price(getattr(m.base, f)) for f in PRICE_FIELDS),
                long_ctx,
                f"{rates.threshold_for(m):,}",
                source,
            ]
        )
    print(f"費率表：{rates.source}")
    print(f"單位：{rates.currency} / 每 100 萬 token；長上下文欄位順序同左（輸入/輸出/推理/寫5m/寫1h/讀取）")
    if rates.exchange_rates:
        fx = "、".join(f"1 {rates.currency} = {v:g} {k}" for k, v in sorted(rates.exchange_rates.items()))
        print(f"匯率：{fx}")
    print()
    for line in _table(header, rows, left={0, 7, 9}):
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
        target.write_text(bundled_rates_text(), encoding="utf-8", newline="\n")
    except OSError as e:
        raise CliError(f"無法寫入 {target}：{e.strerror or e}", EXIT_FAILURE) from None
    print(f"已寫入費率表：{target}")
    if target.resolve() == user_rates_path().resolve():
        print("之後執行 tokencost 會自動疊上這份費率表；可以只留下要修改的模型。")
    else:
        print(f"使用時加上 --rates {target}，或設定環境變數 {RATES_ENV}。")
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
    args = list(argv)
    if not args or (args[0] not in COMMANDS and args[0] not in ("-h", "--help", "--version")):
        args.insert(0, "report")
    return args


def main(argv: Sequence[str] | None = None) -> int:
    _setup_streams()
    args_list = _with_default_command(sys.argv[1:] if argv is None else argv)
    try:
        args = build_parser().parse_args(args_list)
        handler: Callable[[argparse.Namespace], int] = args.handler
        return handler(args)
    except SystemExit as e:  # argparse 的 --help、--version 與參數錯誤
        return e.code if isinstance(e.code, int) else (EXIT_OK if e.code is None else EXIT_USAGE)
    except CliError as e:
        print(f"tokencost: 錯誤：{e}", file=sys.stderr)
        return e.code
    except KeyboardInterrupt:
        print("\ntokencost: 已中斷", file=sys.stderr)
        return EXIT_INTERRUPTED
    except Exception as e:
        if os.environ.get(DEBUG_ENV):
            raise
        print(
            f"tokencost: 內部錯誤：{type(e).__name__}: {e}\n（設定環境變數 {DEBUG_ENV}=1 可以看完整錯誤訊息）",
            file=sys.stderr,
        )
        return EXIT_FAILURE
