"""遮蔽輸出裡可以認出人或專案的內容：專案路徑、session、檔案路徑。

金額、token 數、模型與日期不變，所以報表可以交給別人看、貼到工單或上傳到 CI。

代號由「金鑰＋原文」算出，看代號猜不回原文：

- 沒有設定環境變數 ``TOKENCOST_REDACT_KEY`` 時，每次執行用不同的隨機金鑰，代號只在同一份輸出裡一致
- 設定了金鑰時，同一個專案每次的代號都相同，可以跨月份比較；金鑰要和報表分開保管
"""

from __future__ import annotations

import hashlib
import os
import secrets
from dataclasses import dataclass, field

from .discovery import Discovery
from .scanner import ScanResult
from .usage import EXTRA_MARK, UNKNOWN_PROJECT, Usage

KEY_ENV = "TOKENCOST_REDACT_KEY"
HIDDEN = "(已遮蔽)"
HIDDEN_ERROR = "讀取失敗或不完整（詳細訊息已遮蔽）"


def _default_key() -> bytes:
    configured = os.environ.get(KEY_ENV, "")
    return hashlib.sha256(configured.encode("utf-8")).digest() if configured else secrets.token_bytes(32)


@dataclass
class Redactor:
    key: bytes = field(default_factory=_default_key)
    _seen: dict[tuple[str, str], str] = field(default_factory=dict)

    def alias(self, kind: str, value: str) -> str:
        hit = self._seen.get((kind, value))
        if hit is None:
            raw = f"{kind}\0{value}".encode("utf-8", "surrogatepass")
            hit = f"{kind}-{hashlib.blake2b(raw, key=self.key, digest_size=5).hexdigest()}"
            self._seen[kind, value] = hit
        return hit

    def file(self, path: str) -> str:
        return self.alias("file", path)

    def usage(self, u: Usage) -> Usage:
        project = u.project if u.project == UNKNOWN_PROJECT else self.alias("project", u.project)
        # 去重已經做完，識別碼只留下「是不是同一則回應附帶的用量」
        key = EXTRA_MARK if u.is_extra else None
        return u._replace(key=key, project=project, session=self.alias("session", u.session))

    def scan(self, result: ScanResult) -> ScanResult:
        result.usages = [self.usage(u) for u in result.usages]
        result.bad_line_files = [(self.file(p), n) for p, n in result.bad_line_files]
        result.file_errors = [(self.file(p), HIDDEN_ERROR) for p, _ in result.file_errors]
        result.unrecognized = [self.file(p) for p in result.unrecognized]
        result.harmless = {self.file(p) for p in result.harmless}
        return result

    def discovery(self, found: Discovery) -> Discovery:
        found.skipped_zst = [self.file(p) for p in found.skipped_zst]
        found.shadowed = [self.file(p) for p in found.shadowed]
        found.unreadable = [(self.file(p), HIDDEN_ERROR) for p, _ in found.unreadable]
        found.without_logs = [self.file(p) for p in found.without_logs]
        return found
