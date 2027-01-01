"""讀取 Codex 壓縮過的舊紀錄（.jsonl.zst）。

不強制安裝任何套件，依序找得到哪個就用哪個：

1. ``stdlib``：Python 3.14 起內建的 ``compression.zstd``
2. ``zstandard``：電腦上已經裝好的 zstandard 套件
3. ``cli``：系統 PATH 上的 ``zstd`` 命令列工具

環境變數 ``TOKENCOST_ZSTD`` 可以指定其中一種，或設成 ``none`` 完全不讀壓縮檔。

三種方式都要做到同一件事：檔案被截斷或壞掉時丟出 :class:`ZstdError`，
但在那之前已經讀到的行照樣交給呼叫端（解析器會把讀到的部分算進去）。

壓縮檔不可信任：幾 KB 的檔案可以解開成幾 TB。這裡保證

- 一次最多解出 1 MB 左右，記憶體用量和檔案內容無關
- 單一檔案解壓後超過 :data:`MAX_DECOMPRESSED_BYTES` 就停止並回報
- ``zstd`` 命令列卡住超過 :data:`CLI_STALL_SECONDS` 沒有任何輸出時中止它
"""

from __future__ import annotations

import functools
import importlib
import os
import shutil
import subprocess
import tempfile
import threading
import time
from collections.abc import Iterable, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from typing import IO, Any

BACKEND_ENV = "TOKENCOST_ZSTD"
BACKENDS = ("stdlib", "zstandard", "cli")
# uv 與 pipx 把 tokencost 裝在獨立的環境裡，在外面執行 pip install zstandard 沒有用
HOW_TO_ENABLE = (
    "安裝 zstd 命令列工具，或改用 Python 3.14 以上，或把 zstandard 裝進 tokencost 的環境——"
    'uv：uv tool install --force "tokencost[zst] @ git+https://github.com/jeff841117/TokenCost"；'
    "pipx：pipx inject tokencost zstandard；用 pip 安裝的：pip install zstandard"
)
_CHUNK = 1 << 20
# 單一壓縮檔解開後最多讀多少。實際的紀錄檔最大也只有幾百 MB；超過這個數字多半是壞檔或惡意檔案
MAX_DECOMPRESSED_BYTES = 8 * 1024**3
CLI_STALL_SECONDS = 60.0
# 單行最長多少位元組。超過時丟掉那一行、改成產生 OVERSIZED，解析器把它計為壞行：
# 一個沒有換行的巨大檔案（例如誤放的二進位檔）才不會一次讀進記憶體。
MAX_LINE_BYTES = 64 * 1024 * 1024
OVERSIZED = b"\x00tokencost:oversized-line\x00"


class ZstdError(Exception):
    """壓縮檔讀不到、被截斷或壞掉。訊息會直接顯示給使用者。"""


def is_zst(path: str) -> bool:
    return path.lower().endswith(".zst")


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

    單行超過 limit 時丟掉那一行，改成產生 :data:`OVERSIZED`。還沒讀到換行的內容最多留 limit 位元組。
    """
    limit = MAX_LINE_BYTES if limit is None else limit
    pending: list[bytes] = []  # 還沒讀到換行的片段；用清單接，長行才不會每讀一塊就整段重新複製
    size = 0
    skipping = False  # 正在丟棄一行過長的內容，直到下一個換行
    for chunk in chunks:
        head, newline, rest = chunk.partition(b"\n")
        if not skipping:
            pending.append(head)
            size += len(head)
        if newline:
            if skipping or size >= limit:
                yield OVERSIZED
            else:
                pending.append(newline)
                yield b"".join(pending)
            skipping = False
            parts = rest.split(b"\n")
            tail = parts.pop()
            for part in parts:
                yield part + b"\n" if len(part) < limit else OVERSIZED
            pending, size = [tail], len(tail)
        if size >= limit:
            pending, size = [], 0
            skipping = True
    if skipping:
        yield OVERSIZED
    elif size:
        yield b"".join(pending)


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


def _limited(chunks: Iterable[bytes]) -> Iterator[bytes]:
    """累計解壓後的大小，超過上限就停止。"""
    total = 0
    for chunk in chunks:
        total += len(chunk)
        if total > MAX_DECOMPRESSED_BYTES:
            raise ZstdError(f"解壓後超過 {MAX_DECOMPRESSED_BYTES / 1024**3:g} GB，後面的內容沒有讀")
        yield chunk


_MAGIC = b"\x28\xb5\x2f\xfd"
_SKIPPABLE = range(0x184D2A50, 0x184D2A60)
_RLE_BLOCK = 1


def _exactly(fh: IO[bytes], size: int) -> bytes:
    data = fh.read(size)
    if len(data) < size:
        raise ZstdError("壓縮檔不完整（被截斷）")
    return data


def _frame_header(fh: IO[bytes]) -> tuple[bytes, bool]:
    """magic 後面的 frame header 原始位元組，以及結尾有沒有 checksum（RFC 8878 3.1.1.1）。"""
    descriptor = _exactly(fh, 1)
    flags = descriptor[0]
    single_segment = bool(flags & 0x20)
    size = 0 if single_segment else 1  # window descriptor
    size += (0, 1, 2, 4)[flags & 0x03]  # dictionary id
    size += (1 if single_segment else 0, 2, 4, 8)[flags >> 6]  # frame content size
    return descriptor + _exactly(fh, size), bool(flags & 0x04)


def _zstandard_chunks(fh: IO[bytes]) -> Iterator[bytes]:
    """用 zstandard 逐個區塊解壓，支援多個 frame，並偵測截斷。

    zstandard 的 decompressobj 會把餵進去的資料一次全部解開，沒有輸出上限；stream_reader 有上限，
    但遇到截斷的檔案不會報錯。所以這裡自己讀出區塊邊界、一次只餵一個區塊：格式規定單一區塊
    解開後最多 128 KB，記憶體用量因此和壓縮率無關。
    """
    zstandard: Any = importlib.import_module("zstandard")
    dctx = zstandard.ZstdDecompressor()
    frames = 0
    while True:
        magic = fh.read(4)
        if not magic:
            break
        if len(magic) < 4:
            raise ZstdError("壓縮檔不完整（被截斷）")
        if int.from_bytes(magic, "little") in _SKIPPABLE:  # 規格允許的附加資訊，解壓時略過
            remaining = int.from_bytes(_exactly(fh, 4), "little")
            while remaining:
                remaining -= len(_exactly(fh, min(remaining, _CHUNK)))
            frames += 1
            continue
        if magic != _MAGIC:
            raise ZstdError("壓縮檔壞掉：不是 zstd 格式")
        header, checksum = _frame_header(fh)
        dobj = dctx.decompressobj()
        try:
            yield dobj.decompress(magic + header)
            last = False
            while not last:
                raw = _exactly(fh, 3)
                block = int.from_bytes(raw, "little")
                last = bool(block & 1)
                size = 1 if (block >> 1) & 3 == _RLE_BLOCK else block >> 3
                yield dobj.decompress(raw + _exactly(fh, size))
            if checksum:
                yield dobj.decompress(_exactly(fh, 4))
        except zstandard.ZstdError as e:
            raise ZstdError(f"壓縮檔壞掉：{e}") from e
        frames += 1
    if not frames:
        raise ZstdError("壓縮檔是空的")


@contextmanager
def _cli_chunks(exe: str, path: str) -> Iterator[Iterable[bytes]]:
    """用 zstd 命令列解壓，從 stdout 邊解邊讀；讀完再檢查結束代碼。

    錯誤訊息寫到暫存檔而不是管線：沒有人讀的管線寫滿時 zstd 會停下來等，兩邊就互相卡住。
    """
    with tempfile.TemporaryFile() as errors:
        proc = subprocess.Popen(
            [exe, "-dcq", "--", path],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=errors,
            bufsize=0,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        stdout = proc.stdout
        if stdout is None:  # pragma: no cover - Popen 有給 PIPE 就不會發生
            raise ZstdError("無法啟動 zstd")
        waiting_since: list[float | None] = [None]  # 正在等 zstd 輸出時的開始時間；解析器在忙時是 None
        done = threading.Event()
        stalled = threading.Event()

        def watchdog() -> None:
            while not done.wait(min(CLI_STALL_SECONDS / 4, 5.0)):
                since = waiting_since[0]
                if since is not None and time.monotonic() - since > CLI_STALL_SECONDS:
                    stalled.set()
                    proc.kill()
                    return

        def chunks() -> Iterator[bytes]:
            while True:
                waiting_since[0] = time.monotonic()
                chunk = stdout.read(_CHUNK)
                waiting_since[0] = None
                if not chunk:
                    return
                yield chunk

        threading.Thread(target=watchdog, daemon=True, name="tokencost-zstd-watchdog").start()
        finished = False
        try:
            yield chunks()
            finished = True
        finally:
            done.set()
            if not finished:
                proc.kill()
            stdout.close()
            code = proc.wait()
        if stalled.is_set():
            raise ZstdError(f"zstd 超過 {CLI_STALL_SECONDS:g} 秒沒有任何輸出，已中止")
        if code != 0:
            errors.seek(0)
            lines = errors.read(64 * 1024).decode("utf-8", "replace").strip().splitlines()
            raise ZstdError(f"壓縮檔壞掉或不完整：{lines[-1] if lines else f'結束代碼 {code}'}")


@contextmanager
def _stdlib_chunks(path: str) -> Iterator[Iterable[bytes]]:
    zstd: Any = importlib.import_module("compression.zstd")
    try:
        with zstd.open(path, "rb") as fh:
            yield _blocks(fh)
    except (EOFError, zstd.ZstdError) as e:
        raise ZstdError(f"壓縮檔壞掉或不完整：{e}") from e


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
def _zst_chunks(path: str) -> Iterator[Iterable[bytes]]:
    backend = detect_backend()
    if backend is None:
        raise ZstdError("沒有可用的 zstd 解壓方式")
    if backend.name == "cli" and backend.exe:
        with _cli_chunks(backend.exe, path) as chunks:
            yield chunks
    elif backend.name == "zstandard":
        with open(path, "rb", buffering=_CHUNK) as raw:
            yield _zstandard_chunks(raw)
    else:
        with _stdlib_chunks(path) as chunks:
            yield chunks


@contextmanager
def _open_parts(path: str, by_line: bool) -> Iterator[Iterable[bytes]]:
    if not is_zst(path):
        with open(path, "rb", buffering=_CHUNK) as fh:
            yield bounded_lines(fh) if by_line else _blocks(fh)
        return
    with _zst_chunks(path) as chunks:
        limited = _limited(chunks)
        yield split_lines(limited) if by_line else limited
