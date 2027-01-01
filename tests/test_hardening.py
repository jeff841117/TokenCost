"""極端輸入防禦與模糊測試：任何髒資料都要優雅降級（記錄並跳過壞行），絕對不能讓程式中止。

模糊測試用固定的亂數種子，每次結果相同、失敗時可以重現。
"""

from __future__ import annotations

import json
import math
import random
from datetime import UTC, datetime
from pathlib import Path

import pytest

from tests.conftest import (
    Writer,
    claude_line,
    codex_event,
    codex_tc,
    codex_turn,
    gemini_message,
    gemini_meta,
)
from tokencost import cli
from tokencost import zstd as zstd_mod
from tokencost.adapters import ADAPTERS, AUTO, get, parse_job
from tokencost.adapters import base as base_mod
from tokencost.usage import MAX_TOKENS, FileResult, Usage, token_count

SEEDS = range(150)


def valid_samples() -> dict[str, list[bytes]]:
    """每種格式一份合法的紀錄（逐行），當作模糊測試的起點。"""
    api_line = json.dumps(
        {
            "id": "r1",
            "created": 1764633600,
            "model": "gpt-6.2-sol",
            "usage": {"prompt_tokens": 1000, "completion_tokens": 20, "prompt_tokens_details": {"cached_tokens": 600}},
        }
    )
    lines = {
        "claude": [
            json.dumps({"type": "user", "uuid": "u1", "message": {"content": "hi"}}),
            claude_line(out=5),
            claude_line(out=20),
            claude_line(mid="m2", rid="r2", ts="2026-12-02T01:00:00+08:00"),
        ],
        "codex": [
            codex_event("2026-12-03T00:00:00Z", "session_meta", {"id": "s1", "cwd": "D:\\p"}),
            codex_turn("gpt-6.2-sol"),
            codex_tc(
                "2026-12-03T00:00:03Z",
                {"input_tokens": 1000, "cached_input_tokens": 600, "output_tokens": 50},
                {"t": 1},
            ),
            codex_tc("2026-12-03T00:00:04Z", {"input_tokens": 900, "output_tokens": 5}, {"t": 2}),
        ],
        "gemini": [
            gemini_meta(),
            json.dumps(gemini_message("u", kind="user")),
            json.dumps(gemini_message("m1")),
            json.dumps({"$patch": {"updates": [{"id": "m1", "tokens": {"input": 5, "output": 1}}]}}),
        ],
        "api": [api_line, api_line.replace('"r1"', '"r2"')],
        "csv": ["timestamp,model,input_tokens,output_tokens", "2026-12-01T00:00:00Z,m,10,2", "2026-12-02,m,1,1"],
    }
    return {k: [line.encode("utf-8") for line in v] for k, v in lines.items()}


SUFFIX = {"claude": ".jsonl", "codex": ".jsonl", "gemini": ".jsonl", "api": ".jsonl", "csv": ".csv"}
NASTY = [
    b"\xff\xfe",
    b"\x00",
    b"\xc3",  # 截斷的多位元組 UTF-8
    b"\xed\xa0\x80",  # surrogate，不是合法 UTF-8
    b"NaN",
    b"Infinity",
    b"-1",
    b"1e400",
    b"99999999999999999999999999999",
    b"[" * 50,
    b'"',
    b"\n",
    b"\r\n",
    b"{}",
    b"null",
]


def mutate(data: bytes, rng: random.Random) -> bytes:
    out = bytearray(data)
    for _ in range(rng.randint(1, 6)):
        op = rng.randrange(6)
        pos = rng.randrange(len(out) + 1)
        if op == 0 and out:  # 截斷
            del out[pos:]
        elif op == 1 and out:  # 翻轉位元組
            out[min(pos, len(out) - 1)] = rng.randrange(256)
        elif op == 2:  # 插入怪東西
            out[pos:pos] = rng.choice(NASTY)
        elif op == 3:  # 插入隨機位元組
            out[pos:pos] = bytes(rng.randrange(256) for _ in range(rng.randint(1, 20)))
        elif op == 4 and out:  # 把一個數字換掉
            digits = [i for i, c in enumerate(out) if 48 <= c <= 57]
            if digits:
                i = rng.choice(digits)
                out[i : i + 1] = rng.choice(
                    [b"-1", b"1e400", b"NaN", b'"x"', b"null", b"true", b"12345678901234567890"]
                )
        else:  # 重複一段
            a, b = sorted((rng.randrange(len(out) + 1), rng.randrange(len(out) + 1)))
            out[pos:pos] = out[a:b]
    return bytes(out)


def check_result(r: FileResult) -> None:
    """結果一定要是乾淨的：數字都是合理的非負整數、時間是有限的浮點數。"""
    assert isinstance(r, FileResult)
    assert r.bad_lines >= 0
    for u in r.records:
        assert isinstance(u, Usage)
        for value in u[6:12]:
            assert isinstance(value, int)
            assert 0 <= value <= MAX_TOKENS
        assert isinstance(u.tier, str)
        assert u.tier
        assert u.reasoning <= u.output
        assert isinstance(u.ts, float)
        assert math.isfinite(u.ts)
        assert isinstance(u.model, str)
        assert isinstance(u.project, str)


# ---------------------------------------------------------------- 模糊測試


@pytest.mark.parametrize("name", list(SUFFIX))
def test_fuzzed_files_never_crash(name: str, tmp_path: Path) -> None:
    adapter = get(name)
    original = b"\n".join(valid_samples()[name]) + b"\n"
    for seed in SEEDS:
        rng = random.Random(f"{name}-{seed}")
        path = tmp_path / f"{name}-{seed}{SUFFIX[name]}"
        path.write_bytes(mutate(original, rng))
        check_result(adapter.parse(str(path)))  # 指定格式解析
        check_result(parse_job((AUTO, str(path))))  # 自動偵測後解析


def test_random_garbage_files_never_crash(tmp_path: Path) -> None:
    rng = random.Random(20261213)
    for i in range(80):
        size = rng.choice([0, 1, 10, 1000, 70_000])
        data = bytes(rng.randrange(256) for _ in range(size))
        for suffix in (".jsonl", ".json", ".csv"):
            path = tmp_path / f"garbage-{i}{suffix}"
            path.write_bytes(data)
            check_result(parse_job((AUTO, str(path))))
            for adapter in ADAPTERS:
                check_result(adapter.parse(str(path)))


@pytest.mark.parametrize("name", ["claude", "codex"])
def test_truncated_at_every_byte(name: str, tmp_path: Path) -> None:
    """寫到一半的檔案：從每一個位元組位置截斷，前面完整的行照算，截斷的那行只算壞行。"""
    lines = valid_samples()[name]
    head = b"\n".join(lines[:-1]) + b"\n"
    last = lines[-1]
    full = get(name).parse(str(_write(tmp_path / f"full{SUFFIX[name]}", head + last + b"\n")))
    for cut in range(len(last)):
        r = get(name).parse(str(_write(tmp_path / f"cut{SUFFIX[name]}", head + last[:cut])))
        check_result(r)
        assert len(r.records) >= len(full.records) - 1
        assert r.bad_lines <= 1


def _write(path: Path, data: bytes) -> Path:
    path.write_bytes(data)
    return path


# ---------------------------------------------------------------- 具體的邊界情況


class TestNastyValues:
    def test_invalid_utf8_line_is_bad_but_others_count(self, write: Writer) -> None:
        good = claude_line()
        broken = claude_line(mid="m2", rid="r2").encode().replace(b'"m-exact"', b'"m-\xff\xfe"')
        r = get("claude").parse(
            str(write("x.jsonl", [good], tail=broken + b"\n" + claude_line(mid="m3", rid="r3").encode()))
        )
        check_result(r)
        assert len(r.records) == 2
        assert r.bad_lines == 1

    @pytest.mark.parametrize(
        "value", ["-5", "1e400", "NaN", "Infinity", "-Infinity", "99999999999999999999", '"12x"', "true", "[1]"]
    )
    def test_bad_token_values_are_bad_lines(self, write: Writer, value: str) -> None:
        line = claude_line(mid="bad", rid="bad").replace('"output_tokens": 20', f'"output_tokens": {value}')
        r = get("claude").parse(str(write("x.jsonl", [claude_line(), line])))
        check_result(r)
        assert len(r.records) == 1
        assert r.bad_lines == 1

    def test_missing_token_fields_are_zero(self, write: Writer) -> None:
        line = json.dumps(
            {
                "type": "assistant",
                "timestamp": "2026-12-01T00:00:00Z",
                "message": {"model": "m", "usage": {"output_tokens": 3}},
            }
        )
        rec = get("claude").parse(str(write("x.jsonl", [line]))).records[0]
        assert rec[6:12] == (0, 3, 0, 0, 0, 0)

    def test_token_bounds(self) -> None:
        assert token_count(MAX_TOKENS) == MAX_TOKENS
        with pytest.raises(ValueError, match="不合理"):
            token_count(MAX_TOKENS + 1)
        with pytest.raises(ValueError, match="不合理"):
            token_count(str(MAX_TOKENS + 1))
        with pytest.raises(OverflowError):
            token_count(float("inf"))

    def test_deeply_nested_json_is_bad_line_not_crash(self, write: Writer) -> None:
        deep = '{"type": "assistant", "usage": ' + "[" * 200_000 + "]" * 200_000 + "}"
        r = get("claude").parse(str(write("x.jsonl", [claude_line(), deep, claude_line(mid="m2", rid="r2")])))
        check_result(r)
        assert len(r.records) == 2
        assert r.bad_lines == 1

    def test_deeply_nested_api_line_does_not_lose_the_rest_of_the_file(self, write: Writer) -> None:
        good = [
            json.dumps({"id": f"r{i}", "created": 1764633600 + i, "model": "m", "usage": {"prompt_tokens": 10}})
            for i in range(20)
        ]
        deep = '{"usage": ' + "[" * 200_000 + "]" * 200_000 + "}"
        r = get("api").parse(str(write("x.jsonl", [*good[:10], deep, *good[10:]])))
        check_result(r)
        assert r.error is None
        assert (len(r.records), r.bad_lines) == (20, 1)

    def test_nul_bytes_and_crlf(self, write: Writer) -> None:
        r = get("claude").parse(
            str(write("x.jsonl", [claude_line() + "\r", "\x00\x00\x00", claude_line(mid="m2", rid="r2") + "\r"]))
        )
        check_result(r)
        assert len(r.records) == 2

    @pytest.mark.parametrize("content", [b"", b"\xef\xbb\xbf", b"\n\n\n", b"   \r\n\t\n"])
    def test_empty_like_files(self, tmp_path: Path, content: bytes) -> None:
        for adapter in ADAPTERS:
            for suffix in (".jsonl", ".json", ".csv"):
                path = _write(tmp_path / f"e{suffix}", content)
                r = adapter.parse(str(path))
                check_result(r)
                assert r.records == []
        assert parse_job((AUTO, str(_write(tmp_path / "e.jsonl", b"")))).unrecognized

    def test_csv_bad_rows_do_not_stop_the_file(self, write: Writer) -> None:
        # Python 3.11 起 csv 接受 NUL 字元；引號沒關的列依 CSV 規則會吞掉後面所有內容，所以放在最後
        path = write(
            "u.csv",
            [
                "timestamp,model,input_tokens",
                "2026-12-01,m,1",
                "2026-12-02,m\x00,2",
                "2026-12-03,m,abc",
                "2026-12-04,m,4",
                '2026-12-05,"unclosed,5',
            ],
        )
        r = get("csv").parse(str(path))
        check_result(r)
        assert len(r.records) >= 3  # 壞列前後的資料都讀到
        assert r.bad_lines >= 1


class TestOversized:
    def test_long_line_above_limit_is_dropped(self, write: Writer, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(zstd_mod, "MAX_LINE_BYTES", 1_000)
        huge = '{"type": "assistant", "usage": "' + "x" * 50_000 + '"}'
        r = get("claude").parse(str(write("x.jsonl", [claude_line(), huge, claude_line(mid="m2", rid="r2")])))
        check_result(r)
        assert len(r.records) == 2
        assert r.bad_lines >= 1

    def test_big_but_valid_line_is_parsed(self, write: Writer) -> None:
        big = json.loads(claude_line(mid="big", rid="big"))
        big["message"]["content"] = [{"type": "text", "text": "長" * 3_000_000}]  # 約 9 MB 的單行
        r = get("claude").parse(str(write("x.jsonl", [json.dumps(big, ensure_ascii=False)])))
        assert len(r.records) == 1
        assert r.bad_lines == 0

    def test_file_without_newline_reads_in_bounded_pieces(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(zstd_mod, "MAX_LINE_BYTES", 4_096)
        path = _write(tmp_path / "blob.jsonl", b'{"usage": "assistant' + b"A" * 100_000)
        with zstd_mod.open_lines(str(path)) as lines:
            pieces = list(lines)
        assert max(len(p) for p in pieces) <= 4_096
        r = get("claude").parse(str(path))
        check_result(r)
        assert r.records == []

    def test_split_lines_limit(self) -> None:
        chunks = [b"ok\n", b"x" * 30, b"y" * 30 + b"\nfine\n", b"z" * 100]
        out = list(zstd_mod.split_lines(chunks, limit=50))
        assert out == [b"ok\n", zstd_mod.OVERSIZED, b"fine\n", zstd_mod.OVERSIZED]

    def test_whole_json_too_large_is_an_error(self, write: Writer, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(base_mod, "MAX_WHOLE_JSON_BYTES", 100)
        path = write("big.json", [json.dumps([{"model": "m", "usage": {"prompt_tokens": 1}, "created": 1}] * 10)])
        for name in ("api", "gemini"):
            r = get(name).parse(str(path))
            assert r.error
            assert "MB" in r.error


class TestTimezones:
    def test_same_instant_in_different_offsets(self, write: Writer) -> None:
        stamps = [
            "2026-12-01T16:30:00Z",
            "2026-12-02T00:30:00+08:00",
            "2026-12-01T11:30:00-05:00",
            "2026-12-02T06:30:00+14:00",
            "2026-12-01T04:30:00-12:00",
            "2026-12-01T16:30:00.000000+00:00",
            "2026-12-01T16:30:00",  # 沒有時區視為 UTC
        ]
        lines = [claude_line(mid=f"m{i}", rid=f"r{i}", ts=s) for i, s in enumerate(stamps)]
        recs = get("claude").parse(str(write("tz.jsonl", lines))).records
        expected = datetime(2026, 12, 1, 16, 30, tzinfo=UTC).timestamp()
        assert [r.ts for r in recs] == [expected] * len(stamps)

    def test_epoch_seconds_and_millis_in_api_logs(self, write: Writer) -> None:
        base = {"model": "m", "usage": {"prompt_tokens": 1}}
        lines = [
            json.dumps({**base, "id": "a", "created": 1764633600}),
            json.dumps({**base, "id": "b", "timestamp": 1764633600000}),
        ]
        recs = get("api").parse(str(write("t.jsonl", lines))).records
        assert [r.ts for r in recs] == [1764633600.0, 1764633600.0]

    @pytest.mark.parametrize("bad", ["2026-02-30T00:00:00Z", "9999999-01-01", "2026-12-01T25:00:00Z", "yesterday", ""])
    def test_impossible_timestamps_are_bad_lines(self, write: Writer, bad: str) -> None:
        r = get("claude").parse(str(write("t.jsonl", [claude_line(), claude_line(mid="x", rid="x", ts=bad)])))
        assert (len(r.records), r.bad_lines) == (1, 1)


# ---------------------------------------------------------------- 端到端：亂七八糟的資料夾


def test_every_command_survives_a_garbage_folder(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rng = random.Random(7)
    root = tmp_path / "junk"
    root.mkdir()
    samples = valid_samples()
    for i in range(30):
        name = rng.choice(list(SUFFIX))
        data = mutate(b"\n".join(samples[name]) + b"\n", rng)
        (root / f"f{i}{rng.choice(['.jsonl', '.json', '.csv'])}").write_bytes(data)
    (root / "binary.jsonl").write_bytes(bytes(range(256)) * 50)
    (root / "empty.csv").write_bytes(b"")
    good = tmp_path / "good"
    good.mkdir()
    (good / "s.jsonl").write_text(claude_line() + "\n", encoding="utf-8")
    commands = [
        ["--input", str(root), "--format", "json", "-q"],
        ["--input", str(root)],
        ["html", "--input", str(root), "-o", str(tmp_path / "r.html"), "-q"],
        ["audit", str(root)],
        ["audit", str(root), "--format", "json", "-q"],
        ["compare", str(root), str(good)],
        ["compare", str(root), str(good), "--format", "html", "-o", str(tmp_path / "c.html"), "-q"],
        ["watch", str(root), "--once", "--at", "2026-12-03T12:00"],
    ]
    for args in commands:
        code = cli.main(args)
        captured = capsys.readouterr()
        assert code in (0, 3), (args, captured.err)
        assert "Traceback" not in captured.err
        assert "內部錯誤" not in captured.err
