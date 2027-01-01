"""共用的解析工具：時間、token 數、合併、JSON 行。"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from tokencost.usage import Usage, clamp_reasoning, loads_line, merge_max, parse_timestamp, token_count


def ts(s: str) -> float:
    return datetime.fromisoformat(s).replace(tzinfo=UTC).timestamp()


class TestParseTimestamp:
    def test_z_suffix_is_utc(self) -> None:
        assert parse_timestamp("2026-12-01T16:00:00Z") == ts("2026-12-01T16:00:00")

    def test_explicit_offset_is_respected(self) -> None:
        assert parse_timestamp("2026-12-02T00:00:00+08:00") == ts("2026-12-01T16:00:00")

    def test_naive_timestamp_treated_as_utc(self) -> None:
        assert parse_timestamp("2026-12-01T16:00:00") == ts("2026-12-01T16:00:00")

    def test_milliseconds_kept(self) -> None:
        assert parse_timestamp("2026-12-01T15:59:59.999Z") == pytest.approx(ts("2026-12-01T16:00:00") - 0.001)

    def test_epoch_seconds_and_milliseconds(self) -> None:
        expected = ts("2026-12-01T16:00:00")
        assert parse_timestamp(int(expected)) == expected
        assert parse_timestamp(expected * 1000) == pytest.approx(expected)

    @pytest.mark.parametrize("bad", [None, True, "", "yesterday", "2026-13-01T00:00:00Z", -5, 1e15, [1]])
    def test_invalid_values_raise(self, bad: object) -> None:
        with pytest.raises(ValueError, match="時間"):
            parse_timestamp(bad)


class TestTokenCount:
    @pytest.mark.parametrize(
        ("value", "expected"), [(None, 0), (0, 0), (12, 12), ("34", 34), (5.0, 5), ("1,234", 1234), (" 7 ", 7)]
    )
    def test_valid(self, value: object, expected: int) -> None:
        assert token_count(value) == expected

    @pytest.mark.parametrize("bad", [True, False, -1, "-3", "", "abc", "3.5", [1], {"n": 1}])
    def test_invalid(self, bad: object) -> None:
        with pytest.raises((TypeError, ValueError)):
            token_count(bad)


def test_merge_max_takes_largest_of_each_token_field() -> None:
    a = Usage("k", "claude", 1.0, "p", "m", "s", 10, 5, 0, 3, 0, 100)
    b = Usage("k", "claude", 2.0, "q", "n", "t", 1, 50, 20, 3, 7, 90)
    merged = merge_max(a, b)
    assert merged[6:12] == (10, 50, 20, 3, 7, 100)
    assert (merged.ts, merged.project, merged.model, merged.session) == (1.0, "p", "m", "s")  # 其他欄位保留第一筆


def test_total_input_includes_cache() -> None:
    u = Usage(None, "claude", 0.0, "p", "m", "s", 1, 2, 0, 3, 4, 5)
    assert u.total_input == 1 + 3 + 4 + 5


def test_clamp_reasoning() -> None:
    assert clamp_reasoning(5, 10) == 5
    assert clamp_reasoning(50, 10) == 10


def test_loads_line_handles_bom_and_rejects_non_utf8() -> None:
    assert loads_line(b'\xef\xbb\xbf{"a": 1}\n') == {"a": 1}
    with pytest.raises(UnicodeDecodeError):
        loads_line(b'{"a": "\xff"}')
