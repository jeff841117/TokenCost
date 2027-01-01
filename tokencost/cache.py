"""解析結果快取：沒有變動的紀錄檔不必重新解析。

Codex 的封存紀錄（尤其是 ``.jsonl.zst``）與舊的 Claude Code session 檔不會再改變，
每次都重新解壓、解析很浪費。這裡記住每個檔案解析出來的用量，下次以「路徑＋大小＋修改時間」判斷能不能沿用。

- 位置：環境變數 ``TOKENCOST_CACHE_DIR``；沒有設定時用系統的快取資料夾
  （Windows ``%LOCALAPPDATA%\\tokencost\\Cache``、macOS ``~/Library/Caches/tokencost``、
  其他 ``$XDG_CACHE_HOME/tokencost`` 或 ``~/.cache/tokencost``）
- 格式：JSON（不用 pickle，讀取快取不會執行任何程式碼）；tokencost 版本不同時整份作廢
- 快取檔壞掉、版本不符、讀不到時一律當作沒有快取，重新解析
- 讀檔失敗的結果不快取（可能只是暫時讀不到）；檔案已不存在的項目會在存檔時清掉
- 只存統計需要的數字與名稱（含專案路徑），不存紀錄內容
- 好幾個 tokencost 同時執行時各自寫暫存檔再原子替換，後寫的蓋掉先寫的：最多是少沿用一些結果，不會壞掉
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import __version__
from .usage import FileResult, Usage, text

CACHE_ENV = "TOKENCOST_CACHE_DIR"
CACHE_FILE = "parse-cache.json"
SCHEMA = 3
TMP_PREFIX, TMP_SUFFIX = ".parse-cache-", ".tmp"
TMP_MAX_AGE = 3600.0  # 寫到一半就被中止的暫存檔，超過一小時就清掉


def default_cache_dir() -> Path:
    env = os.environ.get(CACHE_ENV, "").strip()
    if env:
        return Path(env).expanduser()
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA", "").strip()
        return (Path(base) if base else Path.home() / "AppData" / "Local") / "tokencost" / "Cache"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Caches" / "tokencost"
    xdg = os.environ.get("XDG_CACHE_HOME", "").strip()
    return (Path(xdg) if xdg else Path.home() / ".cache") / "tokencost"


def _key(adapter: str, path: str) -> str:
    return f"{adapter}|{os.path.normcase(os.path.abspath(path))}"


def _stamp(path: str) -> tuple[int, int] | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return st.st_size, st.st_mtime_ns


def _encode(result: FileResult) -> dict[str, Any]:
    """紀錄裡重複的名稱（來源、專案、模型、session）放進每個檔案自己的字串表，快取檔小很多。"""
    table: dict[str, int] = {}

    def ref(s: str) -> int:
        i = table.get(s)
        if i is None:
            i = table[s] = len(table)
        return i

    rows = [
        (r.key, ref(r.source), r.ts, ref(r.project), ref(r.model), ref(r.session), *r[6:12], ref(r.tier))
        for r in result.records
    ]
    return {
        "source": result.source,
        "bad_lines": result.bad_lines,
        "duplicates": result.duplicates,
        "unrecognized": result.unrecognized,
        "session_id": result.session_id,
        "parent_id": result.parent_id,
        "unmetered": result.unmetered,
        "undated": result.undated,
        "strings": list(table),
        "records": rows,
    }


def _decode(path: str, data: dict[str, Any]) -> FileResult:
    strings = [text(s) for s in data["strings"]]
    records = [
        Usage(key, strings[src], ts, strings[proj], strings[model], strings[sess], a, b, c, d, e, f, strings[tier])
        for key, src, ts, proj, model, sess, a, b, c, d, e, f, tier in data["records"]
    ]
    return FileResult(
        path,
        data["source"],
        records,
        bad_lines=data["bad_lines"],
        duplicates=data["duplicates"],
        unrecognized=data["unrecognized"],
        session_id=data["session_id"],
        parent_id=data["parent_id"],
        unmetered=data["unmetered"],
        undated=data["undated"],
    )


@dataclass
class ParseCache:
    path: Path | None  # None：停用（不讀也不寫）
    entries: dict[str, dict[str, Any]] = field(default_factory=dict)
    hits: int = 0
    misses: int = 0
    dirty: bool = False
    seen: set[str] = field(default_factory=set)

    @classmethod
    def disabled(cls) -> ParseCache:
        return cls(None)

    @classmethod
    def open(cls, directory: Path | None = None) -> ParseCache:
        path = (directory or default_cache_dir()) / CACHE_FILE
        cache = cls(path)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError):
            return cache  # 沒有快取或快取壞掉：重新解析
        if (
            isinstance(data, dict)
            and data.get("schema") == SCHEMA
            and data.get("version") == __version__
            and isinstance(data.get("entries"), dict)
        ):
            cache.entries = data["entries"]
        return cache

    @property
    def enabled(self) -> bool:
        return self.path is not None

    def get(self, adapter: str, path: str) -> FileResult | None:
        if self.path is None:
            return None
        key = _key(adapter, path)
        self.seen.add(key)
        entry = self.entries.get(key)
        stamp = _stamp(path)
        if not isinstance(entry, dict) or stamp is None or [entry.get("size"), entry.get("mtime_ns")] != list(stamp):
            self.misses += 1
            return None
        try:
            result: FileResult = entry["parsed"] if "parsed" in entry else _decode(path, entry["result"])
        except (KeyError, TypeError, ValueError, IndexError, AttributeError):
            self.misses += 1
            return None
        # 解碼完就丟掉原始的 JSON 資料，記憶體裡只留一份；之後要存檔時再編碼
        entry.pop("result", None)
        entry["parsed"] = result
        self.hits += 1
        return result

    def put(self, adapter: str, path: str, stamp: tuple[int, int] | None, result: FileResult) -> None:
        if self.path is None or stamp is None or result.error:
            return
        key = _key(adapter, path)
        self.seen.add(key)
        self.entries[key] = {"size": stamp[0], "mtime_ns": stamp[1], "parsed": result}
        self.dirty = True

    def save(self) -> None:
        """寫回快取（原子替換）。寫不進去時安靜略過：快取只是加速，不能讓統計失敗。

        一個檔案一個檔案編碼、寫入（json.dumps 走 C 加速的編碼器），不會在記憶體裡組出整份快取。
        """
        if self.path is None:
            return
        for key in [k for k in self.entries if k not in self.seen]:
            if not os.path.exists(key.split("|", 1)[1]):
                del self.entries[key]  # 檔案已經不在了
                self.dirty = True
        if not self.dirty:
            return
        tmp: str | None = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            _remove_leftovers(self.path.parent)
            fd, tmp = tempfile.mkstemp(prefix=TMP_PREFIX, suffix=TMP_SUFFIX, dir=self.path.parent)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(f'{{"schema":{SCHEMA},"version":{json.dumps(__version__)},"entries":{{')
                for i, (key, entry) in enumerate(self.entries.items()):
                    result = entry["result"] if "result" in entry else _encode(entry["parsed"])
                    item = {"size": entry["size"], "mtime_ns": entry["mtime_ns"], "result": result}
                    fh.write(
                        ("," if i else "")
                        + json.dumps(key)
                        + ":"
                        + json.dumps(item, ensure_ascii=False, separators=(",", ":"))
                    )
                fh.write("}}")
            os.replace(tmp, self.path)
            self.dirty = False
        except BaseException as e:
            if tmp is not None:
                with contextlib.suppress(OSError):
                    os.unlink(tmp)
            if not isinstance(e, OSError):  # 例如 Ctrl+C：清掉暫存檔再往外丟
                raise


def _remove_leftovers(directory: Path) -> int:
    """清掉以前寫到一半就被中止的暫存檔。別的 tokencost 正在寫的檔案很新，不會動到。"""
    removed = 0
    for tmp in directory.glob(f"{TMP_PREFIX}*{TMP_SUFFIX}"):
        with contextlib.suppress(OSError):
            if time.time() - tmp.stat().st_mtime > TMP_MAX_AGE:
                tmp.unlink()
                removed += 1
    return removed


def stamp(path: str) -> tuple[int, int] | None:
    """檔案的（大小, 修改時間）；讀不到時回傳 None。"""
    return _stamp(path)


@dataclass(frozen=True)
class CacheInfo:
    path: Path
    size: int  # 位元組；沒有快取時為 0
    files: int  # 存了幾個紀錄檔的解析結果
    usable: bool  # 這個版本能不能沿用


def cache_info(directory: Path | None = None) -> CacheInfo:
    cache = ParseCache.open(directory)
    assert cache.path is not None
    try:
        size = cache.path.stat().st_size
    except OSError:
        size = 0
    return CacheInfo(cache.path, size, len(cache.entries), bool(cache.entries))


def clear_cache(directory: Path | None = None) -> int:
    """刪掉快取檔與殘留的暫存檔，回傳刪了幾個檔案。只刪 tokencost 自己產生的檔名，資料夾留著。"""
    folder = directory or default_cache_dir()
    removed = 0
    for path in [folder / CACHE_FILE, *folder.glob(f"{TMP_PREFIX}*{TMP_SUFFIX}")]:
        try:
            path.unlink()
        except FileNotFoundError:
            continue
        removed += 1
    return removed
