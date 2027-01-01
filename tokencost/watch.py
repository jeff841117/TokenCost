"""滾動時間視窗與即時監控。

兩種視窗：

- ``block``（預設）：對齊訂閱制「每 5 小時重置」的額度區塊。依時間順序看請求：
  沒有進行中的區塊、或請求時間已經超過目前區塊的結束時間，就開始一個新區塊；
  區塊的開始時間取該筆請求所在的整點（與 ccusage 的 session block 相同的慣例），長度為 ``--window``。
  目前時間落在最後一個區塊之內，它就是「目前區塊」；否則表示目前沒有進行中的區塊。
- ``rolling``：單純的「最近 N 小時」。

超過門檻時可以執行使用者指定的指令（``--on-alert``）：狀態以環境變數傳入，不會組進指令字串，
所以模型或專案名稱裡的特殊字元不會被當成指令執行。同一個等級只通知一次；等級降下來（例如新的區塊開始）後才會再通知。

監控途中讀檔失敗（紀錄正在搬移、網路磁碟暫時斷線）只在畫面上顯示原因，下一次更新再試，不會結束。

``--once`` 給排程判斷：超過預算是 3；沒超過、但資料不完整是 4，因為這時算出來的金額偏低，不能當作沒超過。

監控迴圈只依賴標準函式庫：每隔 ``--interval`` 秒重新找檔、只重新解析有變動的檔案（記憶體裡的解析快取），
重算視窗內的累積消耗並刷新畫面。時鐘與 sleep 都可以替換，方便測試；``--once`` 只算一次就結束。
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone
from typing import IO, Any

from .formatters import compact, duration, format_percent, money, printable, totals_dict
from .gate import EXIT_INCOMPLETE
from .rates import RateTable
from .report import Filters, Totals, build_report, iter_filtered
from .usage import Usage

BLOCK, ROLLING = "block", "rolling"
OK, WARN, OVER = "ok", "warn", "over"
EXIT_OVER_BUDGET = 3
LEVEL_RANK = {OK: 0, WARN: 1, OVER: 2}
ALERT_TIMEOUT = 30.0
REARM_RATIO = 0.9
HOUR = 3600.0
BAR_WIDTH = 24

ANSI = {"reset": "\x1b[0m", "dim": "\x1b[2m", "bold": "\x1b[1m", OK: "\x1b[32m", WARN: "\x1b[33m", OVER: "\x1b[1;31m"}
CLEAR = "\x1b[H\x1b[2J"


def floor_hour(ts: float) -> float:
    return ts - ts % HOUR


def current_block(timestamps: Sequence[float], now: float, window: float) -> tuple[float | None, float | None]:
    """回傳（目前區塊的開始時間, 上一個已結束區塊的結束時間）。沒有進行中的區塊時開始時間為 None。

    timestamps 不必排序；晚於 now 的時間點不算。
    """
    start: float | None = None
    last_end: float | None = None
    for t in sorted(ts for ts in timestamps if ts <= now):
        if start is None or t >= start + window:
            if start is not None:
                last_end = start + window
            start = floor_hour(t)
    if start is not None and now < start + window:
        return start, last_end
    return None, (start + window if start is not None else last_end)


def lookback_seconds(mode: str, window: float) -> float:
    """要往回看多久的紀錄：區塊模式要能推出區塊的接續關係，至少看 24 小時或 4 個視窗。"""
    return window if mode == ROLLING else max(24 * HOUR, 4 * window)


@dataclass
class WindowStatus:
    mode: str
    window: float  # 秒
    now: float
    start: float | None  # 視窗開始；區塊模式下沒有進行中的區塊時為 None
    totals: Totals = field(default_factory=Totals)
    by_model: list[tuple[str, Totals]] = field(default_factory=list)
    first_ts: float | None = None  # 視窗內第一筆請求
    budget: float | None = None
    warn_ratio: float = 0.8
    last_block_end: float | None = None
    notes: list[str] = field(default_factory=list)  # 這次讀取遇到的問題
    unknown_tiers: dict[tuple[str, str], int] = field(default_factory=dict)  # 視窗內沒有倍率的計價方案
    unpriced: dict[str, int] = field(default_factory=dict)  # 視窗內沒有費率的模型
    problems: list[str] = field(default_factory=list)  # 資料不完整的原因；這時算出來的金額偏低
    allow_incomplete: bool = False

    @property
    def end(self) -> float | None:
        """區塊重置的時間；滾動視窗沒有固定的結束時間。"""
        if self.mode == ROLLING or self.start is None:
            return None
        return self.start + self.window

    @property
    def remaining(self) -> float | None:
        return None if self.end is None else max(self.end - self.now, 0.0)

    @property
    def burn_per_minute(self) -> float | None:
        """燃燒率：視窗內的金額 ÷ 從視窗內第一筆請求到現在的分鐘數（至少以 1 分鐘計）。"""
        if self.first_ts is None or self.totals.cost_total <= 0:
            return None
        minutes = max((self.now - self.first_ts) / 60, 1.0)
        return self.totals.cost_total / minutes

    @property
    def projected_at_end(self) -> float | None:
        """照目前燃燒率，到區塊重置時的預估金額。"""
        rate, remaining = self.burn_per_minute, self.remaining
        if rate is None or remaining is None:
            return None
        return self.totals.cost_total + rate * remaining / 60

    @property
    def budget_hit_at(self) -> float | None:
        """照目前燃燒率，什麼時候會達到預算；已經超過、沒有預算或不會在重置前達到時為 None。"""
        rate = self.burn_per_minute
        if self.budget is None or rate is None or self.level == OVER:
            return None
        hit = self.now + (self.budget - self.totals.cost_total) / rate * 60
        end = self.end
        return None if end is not None and hit > end else hit

    @property
    def used_ratio(self) -> float | None:
        return None if not self.budget else self.totals.cost_total / self.budget

    @property
    def level(self) -> str:
        ratio = self.used_ratio
        if ratio is None:
            return OK
        ratio = round(ratio, 6)
        if ratio >= 1:
            return OVER
        return WARN if ratio >= self.warn_ratio else OK

    @property
    def exit_code(self) -> int:
        """``--once`` 的結束代碼。已經超過時一定是 3：資料補齊只會更多；沒有預算就沒有東西要判斷，一律 0。"""
        if self.level == OVER:
            return EXIT_OVER_BUDGET
        return EXIT_INCOMPLETE if self.budget and self.problems and not self.allow_incomplete else 0


def compute_status(
    usages: Iterable[Usage],
    rates: RateTable,
    *,
    now: float,
    window: float,
    mode: str = BLOCK,
    budget: float | None = None,
    warn_ratio: float = 0.8,
    filters: Filters | None = None,
    utc_offset: timedelta = timedelta(hours=8),
    currency_factor: float = 1.0,
) -> WindowStatus:
    data = [u for u, _ in iter_filtered(usages, filters, utc_offset) if u.ts <= now]
    last_end = None
    if mode == ROLLING:
        start: float | None = now - window
    else:
        start, last_end = current_block(
            [u.ts for u in data if u.ts > now - lookback_seconds(mode, window)], now, window
        )
    status = WindowStatus(mode, window, now, start, budget=budget, warn_ratio=warn_ratio, last_block_end=last_end)
    if start is None:
        return status
    inside = [u for u in data if u.ts >= start]
    if not inside:
        return status
    report = build_report(
        inside, rates, ("model",), sort="cost", utc_offset=utc_offset, currency_factor=currency_factor
    )
    status.totals = report.total
    status.by_model = [(k[0], t) for k, t in report.rows]
    status.first_ts = report.first_ts
    status.unknown_tiers = dict(report.unknown_tiers)
    status.unpriced = dict(report.unpriced_models)
    return status


# ---------------------------------------------------------------- 畫面


def _clock(ts: float, offset: timedelta, with_date: bool = False) -> str:
    dt = datetime.fromtimestamp(ts, UTC).astimezone(timezone(offset))
    return dt.strftime("%Y-%m-%d %H:%M:%S" if with_date else "%H:%M")


def _bar(ratio: float) -> str:
    filled = min(round(ratio * BAR_WIDTH), BAR_WIDTH)
    return "█" * filled + "░" * (BAR_WIDTH - filled)


def window_label(mode: str, window: float) -> str:
    size = duration(window)
    return f"{size}區塊（對齊訂閱額度重置）" if mode == BLOCK else f"最近 {size}（滾動視窗）"


def render_status(
    s: WindowStatus,
    currency: str,
    offset: timedelta,
    *,
    color: bool = False,
    interval: float | None = None,
) -> str:
    def paint(text: str, style: str) -> str:
        return f"{ANSI[style]}{text}{ANSI['reset']}" if color else text

    lines = [paint(f"TokenCost watch · {window_label(s.mode, s.window)} · {_clock(s.now, offset, True)}", "bold")]
    if s.mode == BLOCK and s.start is None:
        ended = f"（上一個在 {_clock(s.last_block_end, offset, True)} 結束）" if s.last_block_end else ""
        lines.append(f"目前沒有進行中的區塊{ended}。下一筆請求會開始新的 {duration(s.window)}區塊。")
    else:
        if s.mode == BLOCK and s.start is not None and s.end is not None:
            remaining = duration(s.remaining or 0)
            lines.append(f"區塊：{_clock(s.start, offset)} 開始 → {_clock(s.end, offset)} 重置（還有 {remaining}）")
        else:
            assert s.start is not None
            lines.append(f"視窗：{_clock(s.start, offset, True)} → 現在")
        t = s.totals
        cost = money(t.cost_total, currency) + ("*" if t.unpriced_requests else "")
        if s.budget:
            ratio = s.used_ratio or 0.0
            lines.append(
                f"費用：{cost} ／ 預算 {money(s.budget, currency)}  "
                f"{paint(_bar(ratio), s.level)}  {paint(format_percent(ratio), s.level)}"
            )
        else:
            lines.append(f"費用：{cost}（沒有設定預算，加上 --budget 金額 可以顯示進度與警告）")
        lines.append(
            f"請求：{t.requests:,} 次 · Token {compact(t.tokens_total)}"
            f"（輸入 {compact(t.input)} · 輸出 {compact(t.output)} · 快取讀取 {compact(t.cache_read)}）"
            f" · 快取命中率 {format_percent(t.cache_hit_rate)}"
        )
        rate = s.burn_per_minute
        if rate is not None:
            digits = 2 if rate >= 0.01 else 4  # 很小的燃燒率多顯示幾位，不要顯示成 0.00
            lines.append(f"燃燒率：每分鐘 {money(rate, currency, digits)}（視窗內第一筆請求以來的平均）")
            forecast = []
            if s.projected_at_end is not None:
                forecast.append(f"重置時約 {money(s.projected_at_end, currency)}")
            if s.budget and s.level != OVER:
                hit = s.budget_hit_at
                if hit is not None:
                    forecast.append(f"{_clock(hit, offset)} 會達到預算")
                elif s.mode == BLOCK:
                    forecast.append("重置前不會達到預算")
            if forecast:
                lines.append("預估：照目前速度，" + "；".join(forecast))
        if s.level == OVER:
            lines.append(paint("⛔ 已超過預算！", OVER))
        elif s.level == WARN:
            lines.append(
                paint(f"⚠ 已用掉預算的 {format_percent(s.used_ratio)}（警告門檻 {format_percent(s.warn_ratio)}）", WARN)
            )
        if t.unpriced_requests:
            lines.append(f"注意：{t.unpriced_requests:,} 次請求沒有費率，金額未計入（標 *）。")
        if s.by_model:
            shown = " · ".join(
                f"{printable(m)} {'未定價' if mt.fully_unpriced else money(mt.cost_total, currency)}"
                for m, mt in s.by_model[:4]
            )
            more = f" · 另有 {len(s.by_model) - 4} 個模型" if len(s.by_model) > 4 else ""
            lines.append(f"依模型：{shown}{more}")
    lines += s.notes
    if interval is not None:
        lines.append(paint(f"（每 {interval:g} 秒更新，Ctrl+C 結束）", "dim"))
    return "\n".join(lines)


def _iso(ts: float | None) -> str | None:
    return None if ts is None else datetime.fromtimestamp(ts, UTC).isoformat(timespec="seconds")


def _round(value: float | None) -> float | None:
    return None if value is None else round(value, 6)


def status_dict(s: WindowStatus, meta: dict[str, Any]) -> dict[str, Any]:
    return {
        **meta,
        "mode": s.mode,
        "window_seconds": s.window,
        "now": _iso(s.now),
        "window_start": _iso(s.start),
        "window_end": _iso(s.end),
        "budget": s.budget,
        "warn_ratio": s.warn_ratio,
        "level": s.level,
        "notes": s.notes,
        "problems": s.problems,
        "used_ratio": _round(s.used_ratio),
        "burn_per_minute": _round(s.burn_per_minute),
        "projected_at_end": _round(s.projected_at_end),
        "budget_hit_at": _iso(s.budget_hit_at),
        "totals": totals_dict(s.totals),
        "by_model": [{"model": m, **totals_dict(t)} for m, t in s.by_model],
    }


# ---------------------------------------------------------------- 通知


def alert_environment(s: WindowStatus, currency: str) -> dict[str, str]:
    """通知指令拿得到的環境變數。沒有值的項目是空字串。"""
    values = {
        "LEVEL": s.level,
        "COST": f"{s.totals.cost_total:.6f}",
        "BUDGET": "" if s.budget is None else f"{s.budget:.6f}",
        "CURRENCY": currency,
        "USED_PERCENT": "" if s.used_ratio is None else f"{s.used_ratio * 100:.1f}",
        "REQUESTS": str(s.totals.requests),
        "MODE": s.mode,
        "WINDOW_START": _iso(s.start) or "",
        "WINDOW_END": _iso(s.end) or "",
    }
    return {f"TOKENCOST_{k}": v for k, v in values.items()}


def run_alert(command: str, env: dict[str, str]) -> str | None:
    """用系統的命令列執行通知指令。成功回傳 None，失敗回傳要顯示給使用者的原因。"""
    try:
        done = subprocess.run(
            command,
            shell=True,  # 指令是使用者自己在 --on-alert 寫的；動態內容只從環境變數進去
            env={**os.environ, **env},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=ALERT_TIMEOUT,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return f"超過 {ALERT_TIMEOUT:g} 秒沒有結束"
    except (OSError, ValueError) as e:
        return str(e)
    return None if done.returncode == 0 else f"結束代碼 {done.returncode}"


class Alerter:
    """等級升高時通知一次；失敗時下一次更新再試。

    花費要降到門檻的 :data:`REARM_RATIO` 以下才算真的降下來：rolling 模式的花費會在門檻附近來回，
    不這樣做會一直重複通知。
    """

    def __init__(self, send: Callable[[WindowStatus], str | None]) -> None:
        self.send = send
        self.notified = LEVEL_RANK[OK]

    def _settle(self, status: WindowStatus, rank: int) -> None:
        used = status.used_ratio or 0.0
        thresholds = {LEVEL_RANK[WARN]: status.warn_ratio, LEVEL_RANK[OVER]: 1.0}
        while self.notified > rank and used < thresholds[self.notified] * REARM_RATIO:
            self.notified -= 1

    def __call__(self, status: WindowStatus) -> str | None:
        """回傳要顯示的訊息；沒有事情時回傳 None。"""
        rank = LEVEL_RANK[status.level]
        self._settle(status, rank)
        if rank <= self.notified:
            return None
        problem = self.send(status)
        if problem is not None:
            return f"注意：通知指令執行失敗（{problem}）。"
        self.notified = rank
        return "已執行通知指令。"


# ---------------------------------------------------------------- 迴圈


def run_watch(
    snapshot: Callable[[float], WindowStatus],
    render: Callable[[WindowStatus], str],
    *,
    interval: float,
    once: bool,
    clear: bool = False,
    out: IO[str] | None = None,
    sleep: Callable[[float], None] | None = None,
    clock: Callable[[], float] | None = None,
    alert: Callable[[WindowStatus], str | None] | None = None,
) -> int:
    """每隔 interval 秒取一次狀態並刷新畫面。Ctrl+C 正常結束（0）。

    --once 時只做一次，回傳 :attr:`WindowStatus.exit_code`；資料不完整、不能判定時在標準錯誤說明原因。

    sleep 與 clock 沒給時，呼叫當下才取用 time.sleep／time.time（測試可以替換）。
    """
    stream = out or sys.stdout
    sleep = sleep or time.sleep
    clock = clock or time.time
    try:
        while True:
            try:
                status = snapshot(clock())
            except OSError as e:
                if once:
                    raise
                stream.write(f"注意：這次更新讀不到紀錄（{e}），{interval:g} 秒後再試。\n")
                stream.flush()
                sleep(interval)
                continue
            text = render(status)
            message = alert(status) if alert is not None else None
            if message and not once:
                text += "\n" + message
            stream.write((CLEAR if clear else "") + text + "\n")
            stream.flush()
            if message and once:
                print(message, file=sys.stderr)
            if once:
                if status.exit_code == EXIT_INCOMPLETE:
                    print(
                        f"預算檢查：無法判定。資料不完整，實際金額可能更高：{'；'.join(status.problems)}。"
                        "確定可以接受時加上 --allow-incomplete。",
                        file=sys.stderr,
                    )
                return status.exit_code
            if not clear:
                stream.write("\n")
            sleep(interval)
    except KeyboardInterrupt:
        stream.write("\n已停止監控。\n")
        stream.flush()
        return 0


def enable_ansi(stream: IO[str]) -> bool:
    """終端機能不能顯示顏色與清畫面。Windows 10 以上要先打開虛擬終端機模式；失敗就不用顏色。"""
    isatty = getattr(stream, "isatty", None)
    if not callable(isatty) or not isatty():
        return False
    if os.name != "nt":
        return True
    try:
        import ctypes

        kernel32 = getattr(ctypes, "windll").kernel32  # noqa: B009  只有 Windows 才有 windll
        handle = kernel32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
        mode = ctypes.c_uint32()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        return bool(kernel32.SetConsoleMode(handle, mode.value | 0x0004))  # ENABLE_VIRTUAL_TERMINAL_PROCESSING
    except Exception:
        return False
