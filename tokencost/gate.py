"""金額閘門：超過上限時讓指令以固定的結束代碼結束，給 CI、排程與腳本判斷。

- 超過上限：:data:`EXIT_OVER_LIMIT`（3），和 ``watch --once`` 超過預算時相同
- 沒有超過、但資料不完整（有檔案讀不到、模型沒有費率…）：:data:`EXIT_INCOMPLETE`（4），``watch --once`` 也一樣。
  這時算出來的金額是低估的，不能當作通過；確定可以接受時加 ``--allow-incomplete``

已經超過上限時，就算資料不完整也是「超過」：補齊資料只會更多。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from .discovery import Discovery
from .scanner import ScanResult

EXIT_OVER_LIMIT = 3
EXIT_INCOMPLETE = 4
PASS, EXCEEDED, INCOMPLETE = "pass", "exceeded", "incomplete"
UNRECOGNIZED = "認不出格式，或有模型回覆卻找不到用量（可能是工具改了紀錄格式）"


@dataclass(frozen=True)
class Gate:
    metric: str  # 比什麼：cost_total、waste_total、cost_change_percent
    limit: float
    actual: float | None  # None：算不出來（例如比較時 A 的金額是 0）
    allow_incomplete: bool = False
    problems: list[str] = field(default_factory=list)  # 資料不完整的原因

    @property
    def status(self) -> str:
        # 和輸出一樣取到小數第 6 位再比：剛好等於上限時，浮點數相加的誤差不能算超過
        if self.actual is not None and round(self.actual, 6) > self.limit:
            return EXCEEDED
        if self.actual is None or (self.problems and not self.allow_incomplete):
            return INCOMPLETE
        return PASS

    @property
    def exit_code(self) -> int:
        return {PASS: 0, EXCEEDED: EXIT_OVER_LIMIT, INCOMPLETE: EXIT_INCOMPLETE}[self.status]

    def as_dict(self) -> dict[str, Any]:
        return {
            "metric": self.metric,
            "limit": self.limit,
            "actual": None if self.actual is None else round(self.actual, 6),
            "status": self.status,
            "allow_incomplete": self.allow_incomplete,
            "problems": self.problems,
        }


def data_problems(
    result: ScanResult,
    found: Discovery,
    unpriced: Mapping[str, int],
    unknown_tiers: Mapping[tuple[str, str], int],
) -> list[str]:
    """會讓金額不準的狀況。對話壓縮沒有留下用量是紀錄格式的限制、每次都有，不算在內。"""
    problems = []
    lines = [(path, n) for path, n in result.bad_line_files if path not in result.harmless]
    errors = [path for path, _ in result.file_errors if path not in result.harmless]
    unknown = [path for path in result.unrecognized if path not in result.harmless]
    if unpriced:
        problems.append(f"{sum(unpriced.values()):,} 次請求的模型沒有費率（{'、'.join(sorted(unpriced))}）")
    if unknown_tiers:
        names = "、".join(sorted({f"{model} 的 {tier}" for model, tier in unknown_tiers}))
        problems.append(f"{sum(unknown_tiers.values()):,} 次請求的計價方案沒有倍率，以牌價計（{names}）")
    if found.unreadable:  # 資料夾的修改時間不代表裡面的檔案，所以不管多舊都算
        problems.append(f"{len(found.unreadable):,} 個資料夾列不出內容，例如 {found.unreadable[0][0]}")
    if errors:
        problems.append(f"{len(errors):,} 個檔案讀取失敗或不完整，例如 {errors[0]}")
    if lines:
        problems.append(f"{sum(n for _, n in lines):,} 行紀錄無法解析，例如 {lines[0][0]}")
    if unknown:
        problems.append(f"{len(unknown):,} 個檔案{UNRECOGNIZED}，例如 {unknown[0]}")
    if found.skipped_zst:
        problems.append(f"{len(found.skipped_zst):,} 個壓縮紀錄沒有解壓方式")
    return problems
