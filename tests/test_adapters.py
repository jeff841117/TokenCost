"""各種紀錄格式的解析器與自動偵測。"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from tests.conftest import Writer, claude_line, codex_event, codex_tc, codex_turn, gemini_message, gemini_meta
from tokencost.adapters import ADAPTERS, AUTO, detect, get, parse_job
from tokencost.adapters.api import normalize_usage
from tokencost.adapters.base import file_kind, read_sample
from tokencost.adapters.claude import claude_project_fallback
from tokencost.adapters.csv_logs import map_columns
from tokencost.usage import UNKNOWN_MODEL, UNKNOWN_PROJECT, Usage

CLAUDE = get("claude")
CODEX = get("codex")
GEMINI = get("gemini")
API = get("api")
CSV = get("csv")


def ts(s: str) -> float:
    return datetime.fromisoformat(s).replace(tzinfo=UTC).timestamp()


def tokens(u: Usage) -> tuple[int, ...]:
    """(輸入, 輸出, 推理, 寫 5m, 寫 1h, 讀)"""
    return tuple(u[6:12])


# ---------------------------------------------------------------- 註冊表


def test_registry_names_are_unique_and_documented() -> None:
    names = [a.name for a in ADAPTERS]
    assert names == ["claude", "codex", "gemini", "api", "csv"]
    for a in ADAPTERS:
        assert a.label
        assert a.formats


def test_local_tools_know_their_default_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert CLAUDE.default_home() == tmp_path / "home" / ".claude"
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "elsewhere"))
    assert CODEX.default_home() == tmp_path / "elsewhere"
    assert API.default_home() is None
    assert not API.is_local_tool


@pytest.mark.parametrize(
    ("name", "kind"),
    [
        ("a.jsonl", "jsonl"),
        ("a.JSON", "json"),
        ("a.csv", "csv"),
        ("a.jsonl.zst", "jsonl"),
        ("a.csv.zst", "csv"),
        ("a.log", "jsonl"),
    ],
)
def test_file_kind(name: str, kind: str) -> None:
    assert file_kind(name) == kind


# ---------------------------------------------------------------- Claude Code


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("C:/Users/x/.claude/projects/D--work-beta/s.jsonl", "D--work-beta"),
        ("C:/Users/x/.claude/projects/D--work-beta/sub/agent.jsonl", "D--work-beta"),
        ("C:/Users/x/.claude/projects/s.jsonl", UNKNOWN_PROJECT),
        ("C:/somewhere/else/s.jsonl", UNKNOWN_PROJECT),
    ],
)
def test_claude_project_fallback(path: str, expected: str) -> None:
    assert claude_project_fallback(path) == expected


class TestClaude:
    def test_streaming_duplicates_counted_once_with_max_values(self, write: Writer) -> None:
        path = write("projects/x/s.jsonl", [claude_line(out=5), claude_line(out=20), claude_line(out=7)])
        r = CLAUDE.parse(str(path))
        assert r.error is None
        assert len(r.records) == 1
        rec = r.records[0]
        assert (rec.source, rec.project, rec.model, rec.session) == ("claude", "C:\\proj\\alpha", "m-exact", "s")
        assert tokens(rec) == (10, 20, 0, 30, 40, 50)
        assert rec.key == "msg_1|req_1"
        assert r.duplicates == 2

    def test_session_id_from_record(self, write: Writer) -> None:
        r = CLAUDE.parse(str(write("projects/x/file.jsonl", [claude_line(session="abc-123")])))
        assert r.records[0].session == "abc-123"

    def test_bad_lines_are_counted_and_skipped(self, write: Writer) -> None:
        path = write(
            "projects/x/s.jsonl",
            [
                claude_line(),
                "{not json",  # 沒有 usage 欄位：與用量無關，直接略過，不算壞行
                '["usage", "assistant"]',  # 不是物件
                json.dumps({"type": "assistant", "message": {"usage": {"input_tokens": "x"}}}),
                claude_line(mid="m2", rid="r2", out=-5),  # 負數
                claude_line(mid="m3", rid="r3", inp=True),  # 布林值
            ],
            tail=b'{"type":"assistant","message":{"usage":{"input_tok',  # 寫到一半就中斷的最後一行
        )
        r = CLAUDE.parse(str(path))
        assert len(r.records) == 1
        assert r.bad_lines == 5
        assert r.error is None

    def test_non_usage_lines_are_ignored_not_bad(self, write: Writer) -> None:
        path = write(
            "projects/x/s.jsonl",
            [
                json.dumps({"type": "user", "message": {"content": 'text mentioning "usage" and "assistant"'}}),
                json.dumps({"type": "assistant", "message": None, "usage": 1}),
                json.dumps({"type": "assistant", "message": {"usage": None}}),
                claude_line(mid="m2", rid="r2", model="<synthetic>"),
                claude_line(mid="m3", rid="r3", inp=0, out=0, cw5=0, cw1h=0, cr=0),
                "",
            ],
        )
        r = CLAUDE.parse(str(path))
        assert (r.records, r.bad_lines) == ([], 0)

    @pytest.mark.parametrize("model", [None, ""])
    def test_missing_model_still_counts_tokens(self, write: Writer, model: object) -> None:
        rec = CLAUDE.parse(str(write("projects/x/s.jsonl", [claude_line(model=model)]))).records[0]
        assert (rec.model, rec.output) == (UNKNOWN_MODEL, 20)

    @pytest.mark.parametrize("line", [claude_line(model=123), claude_line(ts=None)])
    def test_invalid_model_or_missing_time_is_bad_line(self, write: Writer, line: str) -> None:
        r = CLAUDE.parse(str(write("projects/x/s.jsonl", [line])))
        assert (r.records, r.bad_lines) == ([], 1)

    def test_null_token_fields_are_zero(self, write: Writer) -> None:
        rec = CLAUDE.parse(str(write("projects/x/s.jsonl", [claude_line(out=None, cr=None)]))).records[0]
        assert (rec.output, rec.cache_read) == (0, 0)

    def test_old_format_without_split_counts_as_5m(self, write: Writer) -> None:
        rec = CLAUDE.parse(str(write("projects/x/s.jsonl", [claude_line(cw5=100, cw1h=0, split=False)]))).records[0]
        assert (rec.cache_write_5m, rec.cache_write_1h) == (100, 0)

    def test_missing_cwd_falls_back_to_project_folder(self, write: Writer) -> None:
        rec = CLAUDE.parse(str(write("projects/D--work-beta/s.jsonl", [claude_line(cwd=None)]))).records[0]
        assert rec.project == "D--work-beta"

    def test_records_without_ids_are_not_deduplicated(self, write: Writer) -> None:
        r = CLAUDE.parse(str(write("projects/x/s.jsonl", [claude_line(mid=None, rid=None)] * 2)))
        assert len(r.records) == 2
        assert all(rec.key is None for rec in r.records)

    def test_unreadable_file_reports_error(self, tmp_path: Path) -> None:
        r = CLAUDE.parse(str(tmp_path / "nope.jsonl"))
        assert r.error
        assert r.records == []


# ---------------------------------------------------------------------- Codex


class TestCodex:
    def test_cached_tokens_subtracted_duplicates_skipped_reasoning_kept(self, write: Writer) -> None:
        u1 = {"input_tokens": 1000, "cached_input_tokens": 600, "output_tokens": 50, "reasoning_output_tokens": 10}
        u2 = {"input_tokens": 300, "cached_input_tokens": 0, "output_tokens": 5}
        t2 = {"input_tokens": 1300, "cached_input_tokens": 600, "output_tokens": 55}
        path = write(
            "sessions/2026/12/03/rollout-x.jsonl",
            [
                codex_event("2026-12-03T00:00:00Z", "session_meta", {"id": "sess-42", "cwd": "D:\\proj\\gamma"}),
                codex_turn("gpt-x"),
                codex_tc("2026-12-03T00:00:02Z", None, None),  # info: null
                codex_tc("2026-12-03T00:00:03Z", u1, u1),
                codex_tc("2026-12-03T00:00:04Z", u1, u1),  # 累計數字沒變：重複送出
                codex_tc("2026-12-03T17:00:00Z", u2, t2),
            ],
            tail=b'{"timestamp":"2026-12-03T00:00:05Z","type":"event_msg","payload":{"type":"token_count","inf',
        )
        r = CODEX.parse(str(path))
        assert (r.bad_lines, r.duplicates, len(r.records)) == (1, 1, 2)
        first, second = r.records
        assert first.key  # 跨檔去重用的識別碼（分叉的 session 會複製歷史）
        assert first.key != second.key
        assert first._replace(key=None) == Usage(
            None, "codex", ts("2026-12-03T00:00:03"), "D:\\proj\\gamma", "gpt-x", "sess-42", 400, 50, 10, 0, 0, 600
        )
        assert (second.input, second.reasoning) == (300, 0)

    def test_session_defaults_to_file_name(self, write: Writer) -> None:
        last = {"input_tokens": 10, "output_tokens": 1}
        r = CODEX.parse(str(write("rollout-abc.jsonl", [codex_turn(), codex_tc("2026-12-03T00:00:03Z", last, last)])))
        assert r.records[0].session == "rollout-abc"

    def test_cache_write_is_5m_and_subtracted_from_input(self, write: Writer) -> None:
        last = {"input_tokens": 1000, "cached_input_tokens": 300, "cache_write_input_tokens": 200, "output_tokens": 1}
        rec = CODEX.parse(str(write("r.jsonl", [codex_turn(), codex_tc("2026-12-03T00:00:03Z", last, last)]))).records[
            0
        ]
        assert tokens(rec) == (500, 1, 0, 200, 0, 300)

    def test_reasoning_never_exceeds_output_and_input_never_negative(self, write: Writer) -> None:
        last = {"input_tokens": 10, "cached_input_tokens": 50, "output_tokens": 4, "reasoning_output_tokens": 9}
        rec = CODEX.parse(str(write("r.jsonl", [codex_turn(), codex_tc("2026-12-03T00:00:03Z", last, last)]))).records[
            0
        ]
        assert (rec.input, rec.output, rec.reasoning) == (0, 4, 4)

    def test_model_and_project_follow_latest_turn_context(self, write: Writer) -> None:
        a, b = {"input_tokens": 10, "output_tokens": 1}, {"input_tokens": 20, "output_tokens": 2}
        path = write(
            "r.jsonl",
            [
                codex_turn("model-a", "D:\\a"),
                codex_tc("2026-12-03T00:00:03Z", a, a),
                codex_turn("model-b", "D:\\b"),
                codex_tc("2026-12-03T00:00:04Z", b, {"input_tokens": 30}),
            ],
        )
        assert [(r.model, r.project) for r in CODEX.parse(str(path)).records] == [
            ("model-a", "D:\\a"),
            ("model-b", "D:\\b"),
        ]

    def test_without_context_uses_unknown_labels(self, write: Writer) -> None:
        last = {"input_tokens": 10, "output_tokens": 1}
        rec = CODEX.parse(str(write("r.jsonl", [codex_tc("2026-12-03T00:00:03Z", last, None)]))).records[0]
        assert (rec.model, rec.project) == (UNKNOWN_MODEL, UNKNOWN_PROJECT)

    def test_malformed_token_lines_are_bad(self, write: Writer) -> None:
        good = {"input_tokens": 10, "output_tokens": 1}
        path = write(
            "r.jsonl",
            [
                codex_turn(),
                '["token_count"]',
                codex_tc("2026-12-03T00:00:03Z", {"input_tokens": "lots"}, {"input_tokens": 1}),
                json.dumps(
                    {"type": "event_msg", "payload": {"type": "token_count", "info": {"last_token_usage": good}}}
                ),
                codex_tc("2026-12-03T00:00:04Z", good, {"input_tokens": 2}),
            ],
        )
        r = CODEX.parse(str(path))
        assert (r.bad_lines, len(r.records)) == (3, 1)  # 陣列行、文字數字、缺時間

    def test_all_zero_usage_skipped(self, write: Writer) -> None:
        zero = {"input_tokens": 0, "output_tokens": 0}
        assert (
            CODEX.parse(str(write("r.jsonl", [codex_turn(), codex_tc("2026-12-03T00:00:03Z", zero, zero)]))).records
            == []
        )


# ---------------------------------------------------------------- Gemini CLI


class TestGemini:
    def test_jsonl_with_metadata_messages_and_edits(self, write: Writer) -> None:
        later = gemini_message("m3", "2026-12-01T03:00:00.000Z", tokens={"input": 500, "output": 10})
        path = write(
            "tmp/my-project/chats/session-2026-12-01T00-00-gem.jsonl",
            [
                gemini_meta(),
                json.dumps(gemini_message("u1", kind="user")),
                json.dumps(gemini_message("m1")),
                json.dumps({"$set": {"lastUpdated": "2026-12-01T02:00:00.000Z"}}),
                json.dumps(gemini_message("m2", "2026-12-01T02:00:00.000Z", tokens={"input": 100, "output": 1})),
                json.dumps(
                    {"$patch": {"updates": [{"id": "m2", "tokens": {"input": 200, "output": 5, "thoughts": 3}}]}}
                ),
                json.dumps({"$rewindTo": "m2"}),
                json.dumps({"$set": {"messages": [later]}}),
                "{broken",
            ],
        )
        r = GEMINI.parse(str(path))
        assert r.error is None
        assert r.bad_lines == 1
        by_id = {rec.key: rec for rec in r.records}
        assert set(by_id) == {"gemini|gem-session-1|m1", "gemini|gem-session-1|m2", "gemini|gem-session-1|m3"}
        m1 = by_id["gemini|gem-session-1|m1"]
        # 輸入 = input + tool − cached；輸出 = output + thoughts
        assert tokens(m1) == (1000 + 10 - 600, 250, 50, 0, 0, 600)
        assert (m1.project, m1.model, m1.session, m1.source) == (
            "my-project",
            "gemini-4-carbon",
            "gem-session-1",
            "gemini",
        )
        assert tokens(by_id["gemini|gem-session-1|m2"]) == (200, 8, 3, 0, 0, 0)  # $patch 後的數字

    def test_legacy_json_file(self, write: Writer) -> None:
        doc = {
            "sessionId": "legacy-1",
            "projectHash": "f" * 64,
            "messages": [
                gemini_message("u", kind="user"),
                gemini_message("a"),
                {"type": "gemini", "tokens": {"input": 5}},
            ],
        }
        path = write("tmp/proj/chats/session-old.json", [json.dumps(doc)])
        r = GEMINI.parse(str(path))
        assert r.bad_lines == 1  # 沒有時間
        assert [rec.session for rec in r.records] == ["legacy-1"]

    def test_broken_legacy_json_reports_error(self, write: Writer) -> None:
        r = GEMINI.parse(str(write("tmp/p/chats/session-bad.json", ['{"sessionId": "x", "messages": ['])))
        assert r.error
        assert "JSON" in r.error

    def test_subagent_directories_used_as_project(self, write: Writer) -> None:
        meta = json.loads(gemini_meta())
        meta["directories"] = ["D:\\work\\api"]
        r = GEMINI.parse(str(write("tmp/p/chats/parent/sub.jsonl", [json.dumps(meta), json.dumps(gemini_message())])))
        assert r.records[0].project == "D:\\work\\api"

    def test_files_without_model_replies_produce_nothing(self, write: Writer) -> None:
        path = write("tmp/p/chats/s.jsonl", [gemini_meta(), json.dumps(gemini_message(kind="user")), '{"$set": {}}'])
        r = GEMINI.parse(str(path))
        assert (r.records, r.bad_lines, r.error) == ([], 0, None)

    def test_find_logs_only_in_chats_folders(self, tmp_path: Path) -> None:
        home = tmp_path / "gemini"
        for rel in (
            "tmp/a/chats/s1.jsonl",
            "tmp/a/chats/old.json",
            "tmp/a/logs.json",
            "tmp/a/chats/x.jsonl.unreadable-1",
        ):
            (home / rel).parent.mkdir(parents=True, exist_ok=True)
            (home / rel).write_text("{}", encoding="utf-8")
        found = [Path(p).name for p in GEMINI.find_logs(home, True).files]
        assert found == ["old.json", "s1.jsonl"]


# ---------------------------------------------------------------- API 回應紀錄


@pytest.mark.parametrize(
    ("block", "expected"),
    [
        (  # Anthropic
            {"input_tokens": 10, "output_tokens": 20, "cache_read_input_tokens": 30, "cache_creation_input_tokens": 40},
            (10, 20, 0, 40, 0, 30),
        ),
        (
            {
                "input_tokens": 1,
                "output_tokens": 2,
                "cache_creation_input_tokens": 9,
                "cache_creation": {"ephemeral_5m_input_tokens": 4, "ephemeral_1h_input_tokens": 5},
            },
            (1, 2, 0, 4, 5, 0),
        ),
        (  # OpenAI Chat Completions：prompt 含快取
            {
                "prompt_tokens": 100,
                "completion_tokens": 50,
                "prompt_tokens_details": {"cached_tokens": 60},
                "completion_tokens_details": {"reasoning_tokens": 20},
            },
            (40, 50, 20, 0, 0, 60),
        ),
        (  # OpenAI Responses：input 含快取
            {
                "input_tokens": 100,
                "output_tokens": 50,
                "input_tokens_details": {"cached_tokens": 30},
                "output_tokens_details": {"reasoning_tokens": 70},
            },
            (70, 50, 50, 0, 0, 30),
        ),
        (  # DeepSeek
            {
                "prompt_tokens": 100,
                "completion_tokens": 9,
                "prompt_cache_hit_tokens": 80,
                "prompt_cache_miss_tokens": 20,
                "completion_tokens_details": {"reasoning_tokens": 4},
            },
            (20, 9, 4, 0, 0, 80),
        ),
        ({"prompt_tokens": 100, "completion_tokens": 9, "prompt_cache_hit_tokens": 30}, (70, 9, 0, 0, 0, 30)),
        (  # Gemini：prompt 含快取，thoughts 不含在 candidates
            {
                "promptTokenCount": 1000,
                "candidatesTokenCount": 100,
                "cachedContentTokenCount": 400,
                "thoughtsTokenCount": 30,
                "toolUsePromptTokenCount": 5,
            },
            (605, 130, 30, 0, 0, 400),
        ),
        ({"input_tokens": 7, "output_tokens": 3}, (7, 3, 0, 0, 0, 0)),
    ],
)
def test_normalize_usage_shapes(block: dict[str, Any], expected: tuple[int, ...]) -> None:
    assert normalize_usage(block) == expected


def test_normalize_usage_unknown_shape() -> None:
    with pytest.raises(ValueError, match="用量格式"):
        normalize_usage({"tokens": 5})


class TestApi:
    def _line(self, **extra: Any) -> str:
        base: dict[str, Any] = {
            "id": "chatcmpl-1",
            "created": 1764633600,  # 2025-12-02T00:00:00Z
            "model": "gpt-6.2-sol",
            "usage": {"prompt_tokens": 100, "completion_tokens": 10},
        }
        base.update(extra)
        return json.dumps(base)

    def test_jsonl_with_wrappers_dedup_and_metadata(self, write: Writer) -> None:
        wrapped = json.dumps(
            {
                "timestamp": "2026-12-05T10:00:00Z",
                "project": "D:\\work\\svc",
                "session_id": "conv-9",
                "response": {
                    "id": "msg_1",
                    "model": "claude-opus-5-5",
                    "usage": {"input_tokens": 5, "output_tokens": 6},
                },
            }
        )
        path = write(
            "logs/proxy/requests.jsonl",
            [self._line(), self._line(), wrapped, '{"no": "usage"}', self._line(id="x", created=None), "{bad"],
        )
        r = API.parse(str(path))
        assert (r.duplicates, r.bad_lines) == (1, 2)  # 重複的 id；沒有時間、壞行
        first, second = r.records
        assert (first.project, first.session, first.model, first.key) == (
            "proxy",
            "requests",
            "gpt-6.2-sol",
            "api|chatcmpl-1",
        )
        assert first.ts == 1764633600
        assert (second.project, second.session, second.model) == ("D:\\work\\svc", "conv-9", "claude-opus-5-5")
        assert tokens(second) == (5, 6, 0, 0, 0, 0)

    def test_gemini_api_response(self, write: Writer) -> None:
        line = json.dumps(
            {
                "time": "2026-12-05T10:00:00Z",
                "modelVersion": "gemini-4-neon",
                "responseId": "r1",
                "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 2},
            }
        )
        rec = API.parse(str(write("g.jsonl", [line]))).records[0]
        assert (rec.model, rec.key, rec.input, rec.output) == ("gemini-4-neon", "api|r1", 10, 2)

    def test_json_array_and_data_list(self, write: Writer) -> None:
        items = [json.loads(self._line(id=f"id{i}")) for i in range(3)]
        assert len(API.parse(str(write("a.json", [json.dumps(items)]))).records) == 3
        assert len(API.parse(str(write("b.json", [json.dumps({"data": items})]))).records) == 3
        assert len(API.parse(str(write("c.json", [json.dumps(items[0])]))).records) == 1

    def test_broken_json_document(self, write: Writer) -> None:
        r = API.parse(str(write("broken.json", ["[{"])))
        assert r.error


# ---------------------------------------------------------------- CSV


class TestCsv:
    def test_aliases_and_semantics(self, write: Writer) -> None:
        path = write(
            "exports/usage.csv",
            [
                "Date,Model Name,Prompt Tokens,Completion Tokens,Cached Tokens,Reasoning Tokens,Project,Session ID",
                '2026-12-01,gpt-6.2-sol,"1,000",200,600,50,svc,s-1',
                "2026-12-02T23:30:00+08:00,claude-opus-5-5,500,10,0,0,,",
                "2026-12-03,gpt-6.2-sol,abc,1,0,0,svc,s-1",  # 壞列
                ",,,,,,,",  # 空白列
                "2026-12-04,,10,1,0,0,svc,s-1",  # 缺模型
            ],
        )
        r = CSV.parse(str(path))
        assert (len(r.records), r.bad_lines) == (2, 2)
        first, second = r.records
        assert tokens(first) == (400, 200, 50, 0, 0, 600)  # prompt_tokens 含快取，扣掉
        assert first.ts == ts("2026-12-01T12:00:00")  # 只有日期：當天中午 UTC
        assert (first.project, first.session, first.source) == ("svc", "s-1", "csv")
        assert (second.project, second.session) == ("exports", "usage")  # 沒填時用資料夾與檔名
        assert second.ts == ts("2026-12-02T15:30:00")

    def test_input_tokens_column_is_uncached(self, write: Writer) -> None:
        path = write(
            "u.csv", ["timestamp,model,input_tokens,output_tokens,cache_read_tokens", "2026-12-01T00:00:00Z,m,10,2,30"]
        )
        assert tokens(CSV.parse(str(path)).records[0]) == (10, 2, 0, 0, 0, 30)

    def test_missing_required_columns(self, write: Writer) -> None:
        r = CSV.parse(str(write("u.csv", ["model,output_tokens", "m,1"])))
        assert r.error
        assert "必要欄位" in r.error

    def test_map_columns(self) -> None:
        assert map_columns(["Time", "MODEL", "input-tokens", "cache_write_1h_tokens"]) == {
            "time": 0,
            "model": 1,
            "input": 2,
            "cache_write_1h": 3,
        }


# ---------------------------------------------------------------- 自動偵測


class TestDetect:
    def _files(self, write: Writer) -> dict[str, Path]:
        return {
            "claude": write(
                "d/claude.jsonl", [json.dumps({"type": "user", "uuid": "u", "message": {}}), claude_line()]
            ),
            "codex": write(
                "d/codex.jsonl", [codex_turn(), codex_tc("2026-12-03T00:00:03Z", {"input_tokens": 1}, None)]
            ),
            "gemini": write("d/gemini.jsonl", [gemini_meta(), json.dumps(gemini_message())]),
            "gemini-json": write("d/gemini.json", [json.dumps({"sessionId": "s", "projectHash": "h", "messages": []})]),
            "api": write("d/api.jsonl", [json.dumps({"model": "m", "created": 1, "usage": {"prompt_tokens": 1}})]),
            "api-json": write("d/api.json", [json.dumps([{"model": "m", "usage": {"prompt_tokens": 1}}])]),
            "csv": write("d/u.csv", ["timestamp,model,input_tokens", "2026-12-01,m,1"]),
        }

    def test_each_format_detected(self, write: Writer) -> None:
        for expected, path in self._files(write).items():
            adapter = detect(str(path))
            assert adapter is not None, expected
            assert adapter.name == expected.split("-")[0], expected

    @pytest.mark.parametrize(
        "content",
        [
            ['{"hello": "world"}'],
            ["not json at all"],
            [""],
        ],
    )
    def test_unknown_content_not_detected(self, write: Writer, content: list[str]) -> None:
        assert detect(str(write("x/unknown.jsonl", content))) is None

    def test_csv_without_usage_columns_not_detected(self, write: Writer) -> None:
        assert detect(str(write("x/people.csv", ["name,age", "a,1"]))) is None

    def test_parse_job_auto(self, write: Writer, tmp_path: Path) -> None:
        files = self._files(write)
        assert parse_job((AUTO, str(files["codex"]))).source == "codex"
        unknown = parse_job((AUTO, str(write("x/u.jsonl", ['{"a": 1}']))))
        assert unknown.unrecognized
        missing = parse_job((AUTO, str(tmp_path / "missing.jsonl")))
        assert missing.error
        assert parse_job(("csv", str(files["csv"]))).source == "csv"

    def test_sample_skips_truncated_last_line(self, tmp_path: Path) -> None:
        big = tmp_path / "big.jsonl"
        line = json.dumps({"type": "user", "uuid": "u", "message": {"content": "x" * 1000}}) + "\n"
        big.write_text(line * 400, encoding="utf-8")  # 超過取樣大小
        sample = read_sample(str(big))
        assert not sample.complete
        assert 0 < len(sample.records) <= 40
