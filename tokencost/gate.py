"""金額閘門：超過上限時讓指令以固定的結束代碼結束，給 CI、排程與腳本判斷。

- 超過上限：:data:`EXIT_OVER_LIMIT`（3），和 ``watch --once`` 超過預算時相同
- 沒有超過、但資料不完整（有檔案讀不到、模型沒有費率…）：:data:`EXIT_INCOMPLETE`（4）。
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
    if unpriced:
        problems.append(f"{sum(unpriced.values()):,} 次請求的模型沒有費率（{'、'.join(sorted(unpriced))}）")
    if unknown_tiers:
        names = "、".join(sorted({f"{model} 的 {tier}" for model, tier in unknown_tiers}))
        problems.append(f"{sum(unknown_tiers.values()):,} 次請求的計價方案沒有倍率，以牌價計（{names}）")
    if result.file_errors:
        problems.append(f"{len(result.file_errors):,} 個檔案讀取失敗或不完整")
    if result.bad_lines:
        problems.append(f"{result.bad_lines:,} 行紀錄無法解析")
    unknown_files = len(result.unrecognized) - result.empty_files
    if unknown_files:
        problems.append(f"{unknown_files:,} 個檔案認不出格式")
    if found.skipped_zst:
        problems.append(f"{len(found.skipped_zst):,} 個壓縮紀錄沒有解壓方式")
    return problems
