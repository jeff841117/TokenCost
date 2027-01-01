"""壞檔案、惡意檔案與同時執行：都只影響那個檔案，並清楚回報，不能拖垮整個程式。"""

from __future__ import annotations

import json
import multiprocessing
import os
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.conftest import Writer, available_backends, claude_line, compress_bytes
from tokencost import scanner
from tokencost import zstd as zstd_mod
from tokencost.adapters import parse_job
from tokencost.cache import ParseCache, cache_info, clear_cache
from tokencost.discovery import LogFile
from tokencost.output import open_atomic, write_atomic
from tokencost.scanner import KILLED, parse_files, scan
from tokencost.usage import FileResult

BACKENDS = available_backends()
needs_zst = pytest.mark.skipif(not BACKENDS, reason="沒有可以讀 .zst 的方式")
needs_zstandard = pytest.mark.skipif("zstandard" not in BACKENDS, reason="沒有安裝 zstandard")


@pytest.fixture(params=BACKENDS or ["none"])
def backend(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setenv(zstd_mod.BACKEND_ENV, request.param)
    zstd_mod.reset_backend_cache()
    return str(request.param)


def compressed(path: Path, data: bytes) -> Path:
    packed = compress_bytes(data)
    assert packed is not None
    path.write_bytes(packed)
    return path


def lines_of(path: Path) -> list[bytes]:
    with zstd_mod.open_lines(str(path)) as lines:
        return list(lines)


# ---------------------------------------------------------------- 解壓


@needs_zst
def test_decompression_stops_at_the_limit_and_keeps_what_was_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, backend: str
) -> None:
    good = (claude_line() + "\n").encode()
    bomb = compressed(tmp_path / "a.jsonl.zst", good + b" " * 64 * 2**20)
    assert bomb.stat().st_size < 20_000
    monkeypatch.setattr(zstd_mod, "MAX_DECOMPRESSED_BYTES", 8 * 2**20)
    r = parse_job(("claude", str(bomb)))
    assert len(r.records) == 1
    assert r.error is not None
    assert "解壓後超過" in r.error


@needs_zstandard
def test_highly_compressed_data_comes_out_in_small_pieces(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(zstd_mod.BACKEND_ENV, "zstandard")
    zstd_mod.reset_backend_cache()
    p = compressed(tmp_path / "a.zst", b"\0" * 32 * 2**20)
    with zstd_mod.open_blocks(str(p)) as blocks:
        sizes = [len(b) for b in blocks]
    assert sum(sizes) == 32 * 2**20
    assert max(sizes) <= 128 * 1024


@needs_zst
def test_several_frames_and_skippable_frames(tmp_path: Path, backend: str) -> None:
    a, b = compress_bytes(b"one\ntw"), compress_bytes(b"o\nthree\n")
    assert a is not None
    assert b is not None
    skippable = (0x184D2A53).to_bytes(4, "little") + (5).to_bytes(4, "little") + b"notes"
    p = tmp_path / "a.zst"
    p.write_bytes(skippable + a + skippable + b)
    assert lines_of(p) == [b"one\n", b"two\n", b"three\n"]


@needs_zst
@pytest.mark.parametrize("cut", [2, 7, 40, -1])
def test_truncated_file_is_reported(tmp_path: Path, backend: str, cut: int) -> None:
    packed = compress_bytes(os.urandom(5000))
    assert packed is not None
    p = tmp_path / "a.zst"
    p.write_bytes(packed[:cut])
    with pytest.raises(zstd_mod.ZstdError):
        lines_of(p)


def test_stuck_zstd_command_is_stopped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """假裝 zstd 印出一行就卡住：要在時限內中止，而且已經讀到的那一行照算。"""
    line = claude_line()
    code = f"import sys,time; sys.stdout.write({line!r} + chr(10)); sys.stdout.flush(); time.sleep(60)"
    real = subprocess.Popen

    def popen(args: list[str], **kwargs: Any) -> subprocess.Popen[bytes]:
        return real([sys.executable, "-X", "utf8", "-c", code], **kwargs)

    monkeypatch.setattr(subprocess, "Popen", popen)
    monkeypatch.setattr(zstd_mod, "CLI_STALL_SECONDS", 2.0)
    monkeypatch.setattr(zstd_mod, "detect_backend", lambda: zstd_mod.Backend("cli", "zstd"))
    p = tmp_path / "a.jsonl.zst"
    p.write_bytes(b"x")
    started = time.monotonic()
    r = parse_job(("claude", str(p)))
    assert time.monotonic() - started < 20
    assert len(r.records) == 1
    assert r.error is not None
    assert "沒有任何輸出" in r.error


def test_long_line_is_dropped_without_being_kept_in_memory() -> None:
    chunks: Iterator[bytes] = iter([b"ok\n", *[b"x" * 1000] * 50, b"\nend"])
    assert list(zstd_mod.split_lines(chunks, limit=4000)) == [b"ok\n", zstd_mod.OVERSIZED, b"end"]


# ---------------------------------------------------------------- 子行程被中止


def _dies_on_marked_file(job: tuple[str, str]) -> FileResult:
    if "poison" in job[1]:
        os._exit(9)  # 模擬記憶體不足被系統中止
    return parse_job(job)


def _chunk(chunk: list[tuple[str, str]]) -> list[FileResult]:
    return [_dies_on_marked_file(job) for job in chunk]


def test_file_that_kills_the_worker_is_the_only_one_lost(write: Writer, monkeypatch: pytest.MonkeyPatch) -> None:
    files = []
    for i in range(12):
        name = "poison" if i in (3, 7) else f"f{i}"
        p = write(f"{name}{i}.jsonl", [claude_line(mid=f"m{i}", rid=f"r{i}")])
        files.append(LogFile("claude", str(p), p.stat().st_size))
    monkeypatch.setattr(scanner, "_parse_chunk", _chunk)
    monkeypatch.setattr(scanner, "parse_job", _dies_on_marked_file)
    monkeypatch.setattr(scanner, "can_spawn", lambda: True)
    results = parse_files(files, jobs=3)
    assert sorted(Path(r.path).stem for r in results if r.error == KILLED) == ["poison3", "poison7"]
    assert sum(len(r.records) for r in results) == 10


def test_without_subprocesses_everything_still_runs(write: Writer, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_: Any, **__: Any) -> None:
        raise PermissionError("不允許開子行程")

    monkeypatch.setattr(scanner, "ProcessPoolExecutor", refuse)
    files = []
    for i in range(10):
        p = write(f"f{i}.jsonl", [claude_line(mid=f"m{i}", rid=f"r{i}")])
        files.append(LogFile("claude", str(p), p.stat().st_size))
    assert not scanner.can_spawn()
    assert sum(len(r.records) for r in parse_files(files, jobs=4)) == 10


# ---------------------------------------------------------------- 快取


def _scan_many_times(root: str, cache: str, times: int) -> None:
    files = [LogFile("claude", str(p), p.stat().st_size) for p in sorted(Path(root).glob("*.jsonl"))]
    for _ in range(times):
        for f in files[:3]:
            os.utime(f.path)  # 讓快取每次都有東西要重寫
        if len(scan(files, 1, ParseCache.open(Path(cache))).usages) != len(files):
            os._exit(5)


def test_processes_sharing_the_cache_never_break_it(write: Writer, tmp_path: Path) -> None:
    for i in range(20):
        write(f"logs/f{i}.jsonl", [claude_line(mid=f"m{i}", rid=f"r{i}")])
    cache = tmp_path / "shared"
    ctx = multiprocessing.get_context("spawn")
    procs = [ctx.Process(target=_scan_many_times, args=(str(tmp_path / "logs"), str(cache), 15)) for _ in range(4)]
    for p in procs:
        p.start()
    for p in procs:
        p.join(60)
    assert [p.exitcode for p in procs] == [0, 0, 0, 0]
    assert [p.name for p in cache.iterdir()] == ["parse-cache.json"]
    assert cache_info(cache).files == 20


def test_cache_removes_only_old_leftovers(write: Writer, tmp_path: Path) -> None:
    folder = tmp_path / "c"
    folder.mkdir()
    old, fresh, other = folder / ".parse-cache-old.tmp", folder / ".parse-cache-new.tmp", folder / "notes.tmp"
    for f in (old, fresh, other):
        f.write_text("x", encoding="utf-8")
    os.utime(old, (1, 1))
    os.utime(other, (1, 1))
    p = write("a.jsonl", [claude_line()])
    scan([LogFile("claude", str(p), 1)], 1, ParseCache.open(folder))
    assert not old.exists()
    assert fresh.exists()
    assert other.exists()
    assert clear_cache(folder) == 2
    assert [f.name for f in folder.iterdir()] == ["notes.tmp"]
    assert not cache_info(folder).usable


def test_cache_from_an_older_version_is_ignored(write: Writer, tmp_path: Path) -> None:
    p = write("a.jsonl", [claude_line()])
    files = [LogFile("claude", str(p), 1)]
    first = scan(files, 1, ParseCache.open(tmp_path / "c")).usages
    path = tmp_path / "c" / "parse-cache.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["schema"] = 1
    path.write_text(json.dumps(data), encoding="utf-8")
    cache = ParseCache.open(tmp_path / "c")
    assert scan(files, 1, cache).usages == first
    assert cache.hits == 0


# ---------------------------------------------------------------- 寫檔


def test_failed_write_keeps_the_old_file(tmp_path: Path) -> None:
    p = tmp_path / "out.txt"
    write_atomic(p, "第一版\n")

    def fail_halfway() -> None:
        with open_atomic(p) as fh:
            fh.write("寫到一半")
            raise RuntimeError("中斷")

    with pytest.raises(RuntimeError):
        fail_halfway()
    assert p.read_text(encoding="utf-8") == "第一版\n"
    assert [f.name for f in tmp_path.iterdir() if f.is_file()] == ["out.txt"]


def test_readers_always_see_a_whole_file(tmp_path: Path) -> None:
    p = tmp_path / "out.txt"
    for text in ("a" * 100_000, "b"):
        write_atomic(p, text)
        assert p.read_text(encoding="utf-8") == text


@pytest.mark.skipif(os.name != "nt", reason="只有 Windows 會拒絕換掉開啟中的檔案")
def test_output_file_open_in_another_program(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    p = tmp_path / "out.txt"
    write_atomic(p, "舊")
    with open(p, encoding="utf-8") as reader:
        timer = threading.Timer(0.3, reader.close)
        timer.start()
        write_atomic(p, "新")  # 對方很快就關檔：等一下就寫得進去
        timer.join()
    assert p.read_text(encoding="utf-8") == "新"
    monkeypatch.setattr("tokencost.output.REPLACE_WAITS", (0.01,))
    with open(p, encoding="utf-8"), pytest.raises(PermissionError):
        write_atomic(p, "一直開著")
    assert p.read_text(encoding="utf-8") == "新"
    assert [f.name for f in tmp_path.iterdir() if f.is_file()] == ["out.txt"]


def test_writing_to_the_null_device(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    before = sorted(tmp_path.iterdir())
    write_atomic(os.devnull, "x")
    assert sorted(tmp_path.iterdir()) == before
