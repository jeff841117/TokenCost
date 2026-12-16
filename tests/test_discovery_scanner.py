"""找紀錄檔、副本去重、平行解析、跨檔去重與解析結果快取。"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from tests.conftest import Writer, claude_line, codex_tc, codex_turn
from tokencost import scanner
from tokencost.adapters import AUTO, get
from tokencost.cache import CACHE_FILE, ParseCache, default_cache_dir
from tokencost.discovery import LogFile, discover_inputs, discover_local
from tokencost.usage import FileResult


def _touch(path: Path, size: int = 1) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    return path


class TestLocalDiscovery:
    def test_claude_finds_nested_jsonl_only(self, tmp_path: Path) -> None:
        root = tmp_path / "claude"
        a = _touch(root / "projects" / "p1" / "s.jsonl")
        b = _touch(root / "projects" / "p1" / "subagents" / "agent-1.jsonl")
        _touch(root / "projects" / "p1" / "notes.txt")
        _touch(root / "todos" / "x.jsonl")  # 不在 projects 底下
        assert get("claude").find_logs(root, True).files == [str(a), str(b)]

    def test_missing_directories_mean_no_logs(self, tmp_path: Path) -> None:
        found = discover_local({"claude": tmp_path / "nope", "codex": tmp_path / "nope2"}, True)
        assert found.files == []

    def test_codex_reads_sessions_and_archived(self, tmp_path: Path) -> None:
        root = tmp_path / "codex"
        a = _touch(root / "sessions" / "2026" / "12" / "01" / "rollout-a.jsonl")
        b = _touch(root / "archived_sessions" / "rollout-b.jsonl.zst")
        _touch(root / "log" / "codex-tui.log")
        found = get("codex").find_logs(root, True)
        assert found.files == [str(a), str(b)]

    def test_same_session_counted_once_preferring_plain_jsonl(self, tmp_path: Path) -> None:
        root = tmp_path / "codex"
        plain = _touch(root / "sessions" / "rollout-a.jsonl", 10)
        packed = _touch(root / "archived_sessions" / "rollout-a.jsonl.zst", 50)
        found = get("codex").find_logs(root, True)
        assert (found.files, found.shadowed) == ([str(plain)], [str(packed)])

    def test_two_plain_copies_keep_the_larger(self, tmp_path: Path) -> None:
        root = tmp_path / "codex"
        small = _touch(root / "sessions" / "rollout-a.jsonl", 10)
        big = _touch(root / "archived_sessions" / "rollout-a.jsonl", 99)
        found = get("codex").find_logs(root, True)
        assert (found.files, found.shadowed) == ([str(big)], [str(small)])

    def test_zst_without_decoder_is_skipped_unless_plain_copy_exists(self, tmp_path: Path) -> None:
        root = tmp_path / "codex"
        only_zst = _touch(root / "sessions" / "rollout-a.jsonl.zst")
        _touch(root / "sessions" / "rollout-b.jsonl")
        b_zst = _touch(root / "archived_sessions" / "rollout-b.jsonl.zst")
        found = discover_local({"codex": root}, can_read_zst=False)
        assert [Path(f.path).name for f in found.files] == ["rollout-b.jsonl"]
        assert (found.skipped_zst, found.shadowed) == ([str(only_zst)], [str(b_zst)])

    def test_files_are_tagged_with_their_adapter(self, tmp_path: Path) -> None:
        _touch(tmp_path / "claude" / "projects" / "p" / "s.jsonl")
        _touch(tmp_path / "codex" / "sessions" / "r.jsonl")
        _touch(tmp_path / "gemini" / "tmp" / "x" / "chats" / "s.jsonl")
        found = discover_local(
            {"claude": tmp_path / "claude", "codex": tmp_path / "codex", "gemini": tmp_path / "gemini"}, True
        )
        assert (found.count("claude"), found.count("codex"), found.count("gemini")) == (1, 1, 1)


class TestInputDiscovery:
    def test_directories_walked_files_taken_as_is(self, tmp_path: Path) -> None:
        a = _touch(tmp_path / "in" / "a.jsonl")
        b = _touch(tmp_path / "in" / "sub" / "b.csv")
        _touch(tmp_path / "in" / "notes.txt")
        odd = _touch(tmp_path / "other" / "proxy.log")
        found = discover_inputs([tmp_path / "in", odd, tmp_path / "in" / "a.jsonl"])
        assert [f.path for f in found.files] == [str(a), str(b), str(odd)]  # 重複指定只算一次
        assert {f.adapter for f in found.files} == {AUTO}

    def test_forced_adapter_and_zst_pairs(self, tmp_path: Path) -> None:
        plain = _touch(tmp_path / "in" / "x.jsonl")
        shadow = _touch(tmp_path / "in" / "x.jsonl.zst")
        lone = _touch(tmp_path / "in" / "y.jsonl.zst")
        found = discover_inputs([tmp_path / "in"], "codex", can_read_zst=True)
        assert [(f.adapter, f.path) for f in found.files] == [("codex", str(plain)), ("codex", str(lone))]
        assert found.shadowed == [str(shadow)]
        assert discover_inputs([tmp_path / "in"], can_read_zst=False).skipped_zst == [str(lone)]


class TestScanner:
    def test_cross_file_duplicates_merged_with_max(self, write: Writer) -> None:
        a = write("p/a.jsonl", [claude_line(out=5)])
        b = write("p/b.jsonl", [claude_line(out=50), claude_line(mid="m2", rid="r2")])
        result = scanner.scan([LogFile("claude", str(a), 1), LogFile("claude", str(b), 2)], jobs=1)
        assert len(result.usages) == 2
        assert max(u.output for u in result.usages if u.key == "msg_1|req_1") == 50
        assert result.duplicates == 1
        assert result.files_by_source == {"claude": 2}

    def test_bad_lines_errors_and_unrecognized_are_collected(self, write: Writer, tmp_path: Path) -> None:
        bad = write("p/bad.jsonl", [claude_line(), '{"usage": "assistant" broken'])
        worse = write("p/worse.jsonl", ['{"usage": 1, "assistant" x', '{"usage": 2, "assistant" y'])
        unknown = write("p/unknown.jsonl", ['{"hello": 1}'])
        missing = tmp_path / "p" / "missing.jsonl"
        files = [LogFile("claude", str(p), 1) for p in (bad, worse, missing)] + [LogFile(AUTO, str(unknown), 1)]
        result = scanner.scan(files, jobs=1)
        assert result.bad_lines == 3
        assert result.bad_line_files == [(str(worse), 2), (str(bad), 1)]
        assert [p for p, _ in result.file_errors] == [str(missing)]
        assert result.unrecognized == [str(unknown)]
        assert result.files_scanned == 3

    def test_parallel_matches_serial(self, write: Writer) -> None:
        files = []
        for i in range(scanner.PARALLEL_MIN_FILES + 4):
            path = write(f"p/{i}.jsonl", [claude_line(mid=f"m{i}", rid=f"r{i}", out=i)])
            files.append(LogFile("claude", str(path), path.stat().st_size))
        codex = write("c/r.jsonl", [codex_turn(), codex_tc("2026-12-03T00:00:03Z", {"input_tokens": 9}, None)])
        files.append(LogFile(AUTO, str(codex), 1))
        serial = scanner.scan(files, jobs=1)
        parallel = scanner.scan(files, jobs=2)
        assert sorted(serial.usages, key=repr) == sorted(parallel.usages, key=repr)
        assert len(parallel.usages) == len(files)

    def test_falls_back_to_serial_when_processes_unavailable(
        self, write: Writer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class Broken:
            def __init__(self, *args: object, **kwargs: object) -> None:
                raise OSError("不允許開子行程")

        monkeypatch.setattr(scanner, "ProcessPoolExecutor", Broken)
        files = [
            LogFile("claude", str(write(f"p/{i}.jsonl", [claude_line(mid=f"m{i}", rid=f"r{i}")])), 1)
            for i in range(scanner.PARALLEL_MIN_FILES)
        ]
        assert len(scanner.scan(files, jobs=4).usages) == len(files)

    def test_default_jobs_is_bounded(self) -> None:
        assert 1 <= scanner.default_jobs() <= scanner.MAX_DEFAULT_JOBS


class TestCache:
    def _files(self, write: Writer) -> list[LogFile]:
        a = write("p/a.jsonl", [claude_line(out=5, session="s-a")])
        b = write("p/b.jsonl", [claude_line(out=50), claude_line(mid="m2", rid="r2", model="中文模型")])
        return [LogFile("claude", str(a), a.stat().st_size), LogFile(AUTO, str(b), b.stat().st_size)]

    def test_default_location(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        assert default_cache_dir() == tmp_path / "cache"  # 測試把 TOKENCOST_CACHE_DIR 指到暫存資料夾
        monkeypatch.delenv("TOKENCOST_CACHE_DIR")
        monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
        monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
        assert default_cache_dir() in (
            tmp_path / "local" / "tokencost" / "Cache",
            tmp_path / "xdg" / "tokencost",
            tmp_path / "home" / "Library" / "Caches" / "tokencost",
        )

    def test_second_run_reuses_results_and_matches(self, write: Writer, tmp_path: Path) -> None:
        files = self._files(write)
        first_cache = ParseCache.open()
        first = scanner.scan(files, 1, first_cache)
        assert (first_cache.hits, first_cache.misses) == (0, 2)
        assert (tmp_path / "cache" / CACHE_FILE).is_file()
        second_cache = ParseCache.open()
        second = scanner.scan(files, 1, second_cache)
        assert (second_cache.hits, second_cache.misses) == (2, 0)
        assert sorted(second.usages, key=repr) == sorted(first.usages, key=repr)
        assert second.duplicates == first.duplicates
        assert second.files_by_source == first.files_by_source == {"claude": 2}

    def test_changed_file_is_parsed_again(self, write: Writer) -> None:
        files = self._files(write)
        scanner.scan(files, 1, ParseCache.open())
        path = Path(files[0].path)
        path.write_text(claude_line(out=999) + "\n" + claude_line(mid="new", rid="new") + "\n", encoding="utf-8")
        cache = ParseCache.open()
        result = scanner.scan(files, 1, cache)
        assert (cache.hits, cache.misses) == (1, 1)
        assert max(u.output for u in result.usages) == 999

    def test_corrupt_or_old_cache_is_ignored(self, write: Writer, tmp_path: Path) -> None:
        files = self._files(write)
        cache_file = tmp_path / "cache" / CACHE_FILE
        cache_file.parent.mkdir(parents=True)
        cache_file.write_text("{not json", encoding="utf-8")
        cache = ParseCache.open()
        assert len(scanner.scan(files, 1, cache).usages) == 2  # 兩個檔案共有同一筆 msg_1
        assert cache.misses == 2
        data = json.loads(cache_file.read_text(encoding="utf-8"))
        data["version"] = "0.0.0"
        cache_file.write_text(json.dumps(data), encoding="utf-8")
        assert ParseCache.open().entries == {}

    def test_disabled_cache_writes_nothing(self, write: Writer, tmp_path: Path) -> None:
        scanner.scan(self._files(write), 1, ParseCache.disabled())
        assert not (tmp_path / "cache").exists()

    def test_errors_not_cached_and_deleted_files_pruned(self, write: Writer, tmp_path: Path) -> None:
        files = self._files(write)
        missing = LogFile("claude", str(tmp_path / "gone.jsonl"), 0)
        cache = ParseCache.open()
        scanner.scan([*files, missing], 1, cache)
        assert len(cache.entries) == 2  # 讀不到的檔不快取
        os.remove(files[0].path)
        cache = ParseCache.open()
        scanner.scan(files[1:], 1, cache)
        assert len(ParseCache.open().entries) == 1

    def test_unwritable_cache_location_does_not_fail(self, write: Writer, tmp_path: Path) -> None:
        blocker = tmp_path / "blocker"
        blocker.write_text("file, not a folder", encoding="utf-8")
        cache = ParseCache.open(blocker / "sub")
        result = scanner.scan(self._files(write), 1, cache)
        assert len(result.usages) == 2

    def test_put_and_get_round_trip(self, write: Writer) -> None:
        path = write("p/x.jsonl", [claude_line()])
        cache = ParseCache.open()
        res = FileResult(str(path), "claude", get("claude").parse(str(path)).records, bad_lines=2, duplicates=1)
        from tokencost.cache import stamp

        cache.put("claude", str(path), stamp(str(path)), res)
        cache.save()
        again = ParseCache.open().get("claude", str(path))
        assert again is not None
        assert (again.records, again.bad_lines, again.duplicates) == (res.records, 2, 1)
