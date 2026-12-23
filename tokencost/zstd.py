"""讀取 Codex 壓縮過的舊紀錄（.jsonl.zst）。

不強制安裝任何套件，依序找得到哪個就用哪個：

1. ``stdlib``：Python 3.14 起內建的 ``compression.zstd``
2. ``zstandard``：電腦上已經裝好的 zstandard 套件
3. ``cli``：系統 PATH 上的 ``zstd`` 命令列工具

環境變數 ``TOKENCOST_ZSTD`` 可以指定其中一種，或設成 ``none`` 完全不讀壓縮檔。

三種方式都要做到同一件事：檔案被截斷或壞掉時丟出 :class:`ZstdError`，
但在那之前已經讀到的行照樣交給呼叫端（解析器會把讀到的部分算進去）。
"""

from __future__ import annotations

import functools
import importlib
import os
import shutil
import subprocess
from collections.abc import Callable, Iterable, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from typing import IO, Any

BACKEND_ENV = "TOKENCOST_ZSTD"
BACKENDS = ("stdlib", "zstandard", "cli")
_CHUNK = 1 << 20
# zstandard 會把吃進去的壓縮資料一次全部解開：按區塊讀時每次只餵一點，壓縮率很高的檔案才不會一口氣解出幾百 MB
_ZSTANDARD_STEP = 4096
# 單行最長多少位元組。超過時丟掉那一行、改成產生 OVERSIZED，解析器把它計為壞行：
# 一個沒有換行的巨大檔案（例如誤放的二進位檔）才不會一次讀進記憶體。
MAX_LINE_BYTES = 64 * 1024 * 1024
OVERSIZED = b"\x00tokencost:oversized-line\x00"


Reader = Callable[[Any], Iterator[bytes]]  # 檔案物件 → 一段一段的內容（逐行或固定大小）


class ZstdError(Exception):
    """壓縮檔讀不到、被截斷或壞掉。訊息會直接顯示給使用者。"""


@dataclass(frozen=True)
class Backend:
    name: str
    exe: str | None = None


_cache: dict[str, Backend | None] = {}


def _probe(name: str) -> Backend | None:
    if name in ("stdlib", "zstandard"):
        module = "compression.zstd" if name == "stdlib" else "zstandard"
        try:
            importlib.import_module(module)
        except ImportError:
            return None
        return Backend(name)
    if name == "cli":
        exe = shutil.which("zstd")
        return Backend("cli", exe) if exe else None
    return None


def detect_backend() -> Backend | None:
    """回傳可用的解壓方式；都沒有時回傳 None。結果會快取。"""
    forced = os.environ.get(BACKEND_ENV, "").strip().lower()
    if forced in _cache:
        return _cache[forced]
    if forced == "none":
        found = None
    elif forced:
        found = _probe(forced)
    else:
        found = next((b for b in map(_probe, BACKENDS) if b is not None), None)
    _cache[forced] = found
    return found


def reset_backend_cache() -> None:
    """清掉偵測結果（測試切換 TOKENCOST_ZSTD 時使用）。"""
    _cache.clear()


def split_lines(chunks: Iterable[bytes], limit: int | None = None) -> Iterator[bytes]:
    """把任意切開的位元組區塊重新組成一行一行（保留換行字元）。

    單行超過 limit 時丟掉那一行，改成產生 :data:`OVERSIZED`。
    """
    limit = MAX_LINE_BYTES if limit is None else limit
    tail = b""
    skipping = False  # 正在丟棄一行過長的內容，直到下一個換行
    for chunk in chunks:
        parts = (tail + chunk).split(b"\n")
        tail = parts.pop()
        for part in parts:
            if skipping:
                skipping = False
                yield OVERSIZED
            elif len(part) >= limit:
                yield OVERSIZED
            else:
                yield part + b"\n"
        if len(tail) >= limit:
            tail = b""
            skipping = True
    if skipping:
        yield OVERSIZED
    elif tail:
        yield tail if len(tail) < limit else OVERSIZED


def bounded_lines(stream: Any, limit: int | None = None) -> Iterator[bytes]:
    """從檔案物件逐行讀，單行最多讀 limit 位元組。

    用 ``iter(partial(readline, limit), b"")``：整個迴圈都在 C 裡執行，和直接迭代檔案一樣快。
    超過 limit 的行會被切成好幾段，每段都不是完整的 JSON，解析器會把它們計為壞行——
    記憶體用量因此有上限，一個沒有換行的巨大檔案不會被整個讀進記憶體。
    """
    return iter(functools.partial(stream.readline, MAX_LINE_BYTES if limit is None else limit), b"")


def _blocks(stream: Any) -> Iterator[bytes]:
    """從檔案物件一次讀一塊，不管換行。"""
    return iter(functools.partial(stream.read, _CHUNK), b"")


def _zstandard_chunks(fh: IO[bytes], step: int = _CHUNK) -> Iterator[bytes]:
    """用 zstandard 逐段解壓，支援多個 frame，並偵測截斷。

    zstandard 的 stream_reader 遇到截斷檔不會報錯，所以這裡自己檢查最後一個 frame 有沒有正常結束。
    """
    zstandard: Any = importlib.import_module("zstandard")
    dctx = zstandard.ZstdDecompressor()
    dobj = dctx.decompressobj()
    pending = False  # 目前的 frame 已經吃進資料、但還沒結束
    seen_input = False
    while True:
        chunk = fh.read(step)
        if not chunk:
            break
        seen_input = True
        while chunk:
            try:
                out = dobj.decompress(chunk)
            except zstandard.ZstdError as e:
                raise ZstdError(f"壓縮檔壞掉：{e}") from e
            pending = True
            if out:
                yield out
            if dobj.eof:
                chunk = dobj.unused_data
                dobj = dctx.decompressobj()
                pending = False
            else:
                chunk = b""
    if not seen_input:
        raise ZstdError("壓縮檔是空的")
    if pending:
        raise ZstdError("壓縮檔不完整（被截斷）")


@contextmanager
def _cli_parts(exe: str, path: str, read: Reader) -> Iterator[Iterable[bytes]]:
    """用 zstd 命令列解壓，從 stdout 邊解邊讀；讀完再檢查結束代碼。"""
    proc = subprocess.Popen(
        [exe, "-dcq", "--", path],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=_CHUNK,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    stdout, stderr = proc.stdout, proc.stderr
    if stdout is None or stderr is None:  # pragma: no cover - Popen 有給 PIPE 就不會發生
        raise ZstdError("無法啟動 zstd")
    finished = False
    try:
        yield read(stdout)
        finished = True
    finally:
        if not finished:
            proc.kill()
        stdout.close()
        err = stderr.read().decode("utf-8", "replace").strip()
        stderr.close()
        code = proc.wait()
    if code != 0:
        detail = err.splitlines()[-1] if err else f"結束代碼 {code}"
        raise ZstdError(f"壓縮檔壞掉或不完整：{detail}")


def open_lines(path: str) -> AbstractContextManager[Iterable[bytes]]:
    """開啟紀錄檔並逐行讀取（位元組）。``.zst`` 會自動解壓。

    檔案讀不到時丟出 OSError；壓縮檔有問題時丟出 :class:`ZstdError`
    （可能在讀到一半時才丟出）。
    """
    return _open_parts(path, by_line=True)


def open_blocks(path: str) -> AbstractContextManager[Iterable[bytes]]:
    """和 :func:`open_lines` 一樣，但按區塊讀、不管換行，所以單行再長也不會被略過。"""
    return _open_parts(path, by_line=False)


def read_whole(path: str, limit: int) -> bytes:
    """整份讀進記憶體（``.zst`` 會自動解壓），解壓後累計超過 limit 位元組就停止並丟出 OSError。

    邊讀邊算，不是全部解開才檢查：壓縮檔本身很小，解開後仍可能大到吃光記憶體。
    """
    parts: list[bytes] = []
    size = 0
    with open_blocks(path) as blocks:
        for block in blocks:
            size += len(block)
            if size > limit:
                raise OSError(f"檔案解壓後超過 {limit // 2**20} MB，不整份解析")
            parts.append(block)
    return b"".join(parts)


@contextmanager
def _open_parts(path: str, by_line: bool) -> Iterator[Iterable[bytes]]:
    read: Reader = bounded_lines if by_line else _blocks
    if not path.endswith(".zst"):
        with open(path, "rb", buffering=_CHUNK) as fh:
            yield read(fh)
        return
    backend = detect_backend()
    if backend is None:
        raise ZstdError("沒有可用的 zstd 解壓方式")
    if backend.name == "cli" and backend.exe:
        with _cli_parts(backend.exe, path, read) as parts:
            yield parts
    elif backend.name == "zstandard":
        with open(path, "rb") as raw:
            yield split_lines(_zstandard_chunks(raw)) if by_line else _zstandard_chunks(raw, _ZSTANDARD_STEP)
    else:
        zstd: Any = importlib.import_module("compression.zstd")
        try:
            with zstd.open(path, "rb") as fh:
                yield read(fh)
        except (EOFError, zstd.ZstdError) as e:
            raise ZstdError(f"壓縮檔壞掉或不完整：{e}") from e
