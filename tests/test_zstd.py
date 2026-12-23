"""Codex 壓縮紀錄（.jsonl.zst）：每一種解壓方式的結果都要和未壓縮檔一致，壞檔不能讓程式中止。"""

from __future__ import annotations

import json
import random
import tracemalloc
from pathlib import Path

import pytest

from tests.conftest import (
    Writer,
    available_backends,
    codex_tc,
    codex_turn,
    compress_bytes,
    gemini_message,
    gemini_meta,
)
from tokencost import zstd as zstd_mod
from tokencost.adapters import AUTO, get, parse_job
from tokencost.adapters import base as base_mod

parse_codex_file = get("codex").parse

BACKENDS = available_backends()
needs_backend = pytest.mark.skipif(not BACKENDS, reason="這台電腦沒有任何 zstd 解壓方式")


def use_backend(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    monkeypatch.setenv(zstd_mod.BACKEND_ENV, name)
    zstd_mod.reset_backend_cache()


def make_codex_log(write: Writer) -> Path:
    first = {"input_tokens": 500, "cached_input_tokens": 200, "output_tokens": 30}
    second = {"input_tokens": 700, "cached_input_tokens": 500, "output_tokens": 40}
    return write(
        "codex/sessions/2026/11/01/rollout-demo.jsonl",
        [
            codex_turn("m-exact", "D:\\proj\\z", "2026-11-01T00:00:00Z"),
            codex_tc("2026-11-01T00:00:01Z", first, {"input_tokens": 500}),
            codex_tc("2026-11-01T00:00:02Z", second, {"input_tokens": 1200}),
        ],
        tail=b'{"type":"event_msg","payload":{"type":"token_count","info":{"last_tok',
    )


def make_whole_json(write: Writer, adapter: str, count: int = 50) -> Path:
    """整份才能解析的 .json（單獨一行）：API 回應陣列或 Gemini CLI 舊格式。"""
    doc: object
    if adapter == "api":
        doc = [
            {"id": f"r{i}", "created": 1764633600 + i, "model": "m", "usage": {"prompt_tokens": 10}}
            for i in range(count)
        ]
    else:
        doc = {**json.loads(gemini_meta()), "messages": [gemini_message(mid=f"m{i}") for i in range(count)]}
    return write(f"{adapter}.json", [json.dumps(doc)])


def zst_copy(plain: Path, suffix: str = ".zst", frames: int = 1) -> Path:
    data = plain.read_bytes()
    if frames == 1:
        packed = compress_bytes(data)
    else:
        # 拆成多個 frame 再接起來（zstd 允許，也有工具這樣寫）
        cut = len(data) // 2
        a, b = compress_bytes(data[:cut]), compress_bytes(data[cut:])
        packed = a + b if a is not None and b is not None else None
    if packed is None:
        pytest.skip("沒有任何可以壓縮 zstd 的方式")
    target = plain.with_name(plain.name + suffix)
    target.write_bytes(packed)
    return target


# ---------------------------------------------------------------- 小工具


def test_split_lines_rejoins_chunks() -> None:
    chunks = [b"ab", b"c\nde", b"f\n\ng", b"h"]
    assert list(zstd_mod.split_lines(chunks)) == [b"abc\n", b"def\n", b"\n", b"gh"]


def test_split_lines_empty() -> None:
    assert list(zstd_mod.split_lines([])) == []


def test_backend_none_disables_zst(monkeypatch: pytest.MonkeyPatch) -> None:
    use_backend(monkeypatch, "none")
    assert zstd_mod.detect_backend() is None


def test_unknown_backend_name_means_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    use_backend(monkeypatch, "lz4")
    assert zstd_mod.detect_backend() is None


def test_default_order_prefers_stdlib_then_zstandard_then_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    present = {"zstandard", "cli"}
    monkeypatch.setattr(
        zstd_mod, "_probe", lambda name: zstd_mod.Backend(name) if name in present else None, raising=True
    )
    zstd_mod.reset_backend_cache()
    assert zstd_mod.detect_backend() == zstd_mod.Backend("zstandard")
    present.discard("zstandard")
    zstd_mod.reset_backend_cache()
    assert zstd_mod.detect_backend() == zstd_mod.Backend("cli")


def test_backend_result_is_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def probe(name: str) -> zstd_mod.Backend | None:
        calls.append(name)
        return None

    monkeypatch.setattr(zstd_mod, "_probe", probe)
    zstd_mod.reset_backend_cache()
    zstd_mod.detect_backend()
    zstd_mod.detect_backend()
    assert calls == list(zstd_mod.BACKENDS)


def test_zst_without_backend_raises_clear_error(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    use_backend(monkeypatch, "none")
    target = tmp_path / "x.jsonl.zst"
    target.write_bytes(b"whatever")
    r = parse_codex_file(str(target))
    assert r.error == "沒有可用的 zstd 解壓方式"


# ---------------------------------------------------------------- 每種可用的解壓方式


@needs_backend
@pytest.mark.parametrize("backend", BACKENDS)
class TestEachBackend:
    def test_matches_plain_file(self, backend: str, write: Writer, monkeypatch: pytest.MonkeyPatch) -> None:
        plain = make_codex_log(write)
        packed = zst_copy(plain)
        use_backend(monkeypatch, backend)
        want, got = parse_codex_file(str(plain)), parse_codex_file(str(packed))
        assert got.error is None
        assert got.records == want.records
        assert got.bad_lines == want.bad_lines == 1
        assert len(got.records) == 2

    def test_multiple_frames(self, backend: str, write: Writer, monkeypatch: pytest.MonkeyPatch) -> None:
        plain = make_codex_log(write)
        packed = zst_copy(plain, frames=2)
        use_backend(monkeypatch, backend)
        got = parse_codex_file(str(packed))
        assert got.error is None
        assert got.records == parse_codex_file(str(plain)).records

    def test_truncated_file_keeps_readable_part_and_reports(
        self, backend: str, write: Writer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        plain = make_codex_log(write)
        packed = zst_copy(plain)
        data = packed.read_bytes()
        packed.write_bytes(data[: len(data) - 8])  # 拿掉結尾，模擬寫到一半
        use_backend(monkeypatch, backend)
        got = parse_codex_file(str(packed))
        assert got.error
        assert len(got.records) <= 2

    def test_garbage_file_reports_error(self, backend: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        bad = tmp_path / "junk.jsonl.zst"
        bad.write_bytes(b"this is not zstd at all\n" * 10)
        use_backend(monkeypatch, backend)
        got = parse_codex_file(str(bad))
        assert got.error
        assert got.records == []

    def test_empty_file_reports_error(self, backend: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        empty = tmp_path / "empty.jsonl.zst"
        empty.write_bytes(b"")
        use_backend(monkeypatch, backend)
        got = parse_codex_file(str(empty))
        assert got.records == []
        assert got.error

    @pytest.mark.parametrize("adapter", ["api", "gemini"])
    def test_whole_json_matches_plain_file_even_when_longer_than_the_line_limit(
        self, backend: str, adapter: str, write: Writer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(zstd_mod, "MAX_LINE_BYTES", 1_000)  # 單行上限只管逐行讀的格式，整份讀的不受影響
        plain = make_whole_json(write, adapter)
        packed = zst_copy(plain)
        use_backend(monkeypatch, backend)
        want, got = get(adapter).parse(str(plain)), get(adapter).parse(str(packed))
        assert (want.error, got.error) == (None, None)
        assert got.records == want.records
        assert len(got.records) == 50
        detected = parse_job((AUTO, str(packed)))  # 自動偵測也要認得出單行很長的檔案
        assert (detected.source, detected.records) == (adapter, want.records)

    @pytest.mark.parametrize("adapter", ["api", "gemini"])
    def test_whole_json_limit_applies_to_decompressed_size(
        self, backend: str, adapter: str, write: Writer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        plain = make_whole_json(write, adapter)
        packed = zst_copy(plain)
        size = plain.stat().st_size
        assert packed.stat().st_size < size - 1  # 只看壓縮後的大小擋不下來
        use_backend(monkeypatch, backend)
        monkeypatch.setattr(base_mod, "MAX_WHOLE_JSON_BYTES", size)  # 剛好等於上限照樣解析
        assert get(adapter).parse(str(packed)).error is None
        monkeypatch.setattr(base_mod, "MAX_WHOLE_JSON_BYTES", size - 1)
        got = get(adapter).parse(str(packed))
        assert got.error
        assert "解壓後超過" in got.error
        assert got.records == []

    def test_whole_json_stops_decompressing_at_the_limit(
        self, backend: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 解開後 32 MB、壓縮後約 16 MB；上限設 20 MB 時，讀到上限就要停，不能先全部解開再檢查
        blob = random.Random(1).randbytes(16 * 2**20).hex().encode("ascii")
        packed_bytes = compress_bytes(b'[{"usage": "' + blob + b'"}]')
        if packed_bytes is None:
            pytest.skip("沒有任何可以壓縮 zstd 的方式")
        packed = tmp_path / "big.json.zst"
        packed.write_bytes(packed_bytes)
        use_backend(monkeypatch, backend)
        monkeypatch.setattr(base_mod, "MAX_WHOLE_JSON_BYTES", 20 * 2**20)  # 比壓縮檔大、比解開後小
        tracemalloc.start()
        try:
            got = get("api").parse(str(packed))
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        assert got.error
        assert "解壓後超過 20 MB" in got.error
        assert peak < 30 * 2**20
