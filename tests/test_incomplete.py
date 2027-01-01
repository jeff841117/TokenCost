"""資料不完整時不能當作沒超過：``--fail-over`` 與 ``watch --once --budget`` 的結束代碼 4。

兩個方向都要驗：真的少算時回 4（不能變成 0 元而通過），平常就會出現的紀錄要回 0（不能每天誤報）。
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from tests.conftest import (
    Run,
    Runner,
    Writer,
    claude_line,
    codex_event,
    codex_tc,
    codex_turn,
    gemini_message,
    gemini_meta,
)
from tokencost import scanner
from tokencost import zstd as zstd_mod
from tokencost.adapters import NAMES

START = datetime.fromisoformat("2026-12-01T00:00:00+08:00").timestamp()  # --since 2026-12-01 的起點
AT = "2026-12-01T21:00Z"  # claude_line 預設時間（20:35Z）所在的 5 小時區塊裡
LONG_AGO = (1, 1)

Check = Callable[..., Run]


def big(**kwargs: Any) -> str:
    """剛好 100 元的一次請求：100 萬輸入，測試費率的長上下文價是每百萬 100。"""
    return claude_line(inp=1_000_000, out=0, cw5=0, cw1h=0, cr=0, **kwargs)


@pytest.fixture
def report(run: Runner, write: Writer, rates_file: Path, tmp_path: Path) -> Check:
    """統計 logs 資料夾，上限 500 元。"""

    def _report(*extra: str) -> Run:
        args = ("--input", str(tmp_path / "logs"), "--rates", str(rates_file), "-q", "--fail-over", "500")
        return run("report", *args, *extra)

    return _report


@pytest.fixture
def watch(run: Runner, rates_file: Path, tmp_path: Path) -> Check:
    def _watch(*extra: str) -> Run:
        return run("watch", str(tmp_path / "logs"), "--once", "--at", AT, "--rates", str(rates_file), *extra)

    return _watch


# 各工具在家目錄裡放紀錄的地方
LOG_FOLDERS = {"claude": ".claude/projects/p", "codex": ".codex/sessions", "gemini": ".gemini/tmp/p/chats"}


@pytest.fixture
def both_ways(run: Runner, write: Writer, rates_file: Path) -> Callable[..., list[int]]:
    """同一份紀錄放進工具自己的資料夾，不指定路徑（本機模式）與指定資料夾各讀一次：回傳每一種的結束代碼。"""

    def _codes(tool: str, name: str, lines: list[str], limit: str = "500") -> list[int]:
        log = write(f"home/{LOG_FOLDERS[tool]}/{name}", lines)
        if not lines:
            log.write_bytes(b"")
        folder = str(Path.home() / LOG_FOLDERS[tool].partition("/")[0])
        common = ("--rates", str(rates_file), "--no-cache")
        watched = ("watch", *common, "--once", "--at", AT, "--budget", limit)
        outs = [
            run("report", *common, "--fail-over", limit),
            run("report", *common, "--fail-over", limit, "--input", folder),
            run(*watched),
            run(*watched, folder),
        ]
        assert not any("找不到任何紀錄檔" in out.err for out in outs)
        return [out.code for out in outs]

    return _codes


# ---------------------------------------------------------------- 各工具的紀錄

Event = tuple[str, dict[str, Any]]
STARTED: Event = ("event_msg", {"type": "task_started"})
REASONING: Event = ("response_item", {"type": "reasoning", "summary": []})
REPLY: Event = ("event_msg", {"type": "agent_message", "message": "ok"})
LIMITS_ONLY: Event = ("event_msg", {"type": "token_count", "info": None})  # 回合一開始只有額度，還沒有用量
ABORTED: Event = ("event_msg", {"type": "turn_aborted", "reason": "interrupted"})
CALL: Event = ("response_item", {"type": "function_call", "name": "exec_command", "arguments": "{}"})
RESULT: Event = ("response_item", {"type": "function_call_output", "output": "ok"})


def failed(message: str) -> Event:
    return "event_msg", {"type": "error", "message": message}


def done(last_message: str | None) -> Event:
    return "event_msg", {"type": "task_complete", "last_agent_message": last_message}


def counted(block: dict[str, int], name: str = "last_token_usage") -> Event:
    return "event_msg", {"type": "token_count", "info": {name: block, name.replace("last", "total"): block}}


def codex(*events: Event, sid: str = "s1", ts: str = "2026-12-01T20:35:00Z", **meta: Any) -> list[str]:
    head = codex_event(ts, "session_meta", {"id": sid, "cwd": "D:\\p", **meta})
    return [head, codex_turn(ts=ts), *(codex_event(ts, kind, payload) for kind, payload in events)]


def tokens(inp: int, out: int = 0) -> dict[str, int]:
    return {"input_tokens": inp, "cached_input_tokens": 0, "output_tokens": out, "reasoning_output_tokens": 0}


def claude_refusal() -> str:
    line = json.loads(claude_line(out=0))
    line["message"] |= {"stop_reason": "refusal", "stop_details": {"category": "cyber"}}
    return json.dumps(line)


def claude_renamed() -> str:
    line = json.loads(claude_line(mid="new", rid="new"))
    line["message"]["token_usage"] = line["message"].pop("usage")
    return json.dumps(line)


def claude_side(kind: str, **fields: Any) -> str:
    """Claude Code 在對話以外寫的行：標題、摘要、檔案快照…。"""
    return json.dumps({"type": kind, **fields})


def claude_screenshot() -> str:
    """第一則訊息貼了截圖：一行就超過偵測格式時讀的 256 KB。"""
    image = {"type": "image", "source": {"type": "base64", "data": "A" * 400_000}}
    return json.dumps({"type": "user", "uuid": "u", "message": {"role": "user", "content": [image]}})


def gemini(**changes: Any) -> list[str]:
    message = {**gemini_message(model="m-exact", ts="2026-12-01T20:35:00Z"), **changes}
    return [gemini_meta(), json.dumps({k: v for k, v in message.items() if v is not ...})]


# ---------------------------------------------------------------- 平常就會出現的紀錄：不能誤報

ORDINARY: dict[str, tuple[str, list[str]]] = {
    "claude-unbilled-refusal": ("a.jsonl", [claude_refusal()]),
    "claude-not-started": (
        "a.jsonl",
        [
            claude_side("custom-title", sessionId="s", customTitle="t"),
            claude_side("queue-operation", sessionId="s", operation="enqueue", content='{"input_tokens": 5}'),
            claude_side("file-history-snapshot", messageId="m", snapshot={}),
            claude_side("cost-state", sessionId="s", modelUsage={"m": {"inputTokens": 900, "outputTokens": 9}}),
        ],
    ),
    "claude-summaries-only": ("a.jsonl", [claude_side("summary", summary="x", leafUuid=str(i)) for i in range(99)]),
    "gemini-unfinished-reply": ("a.jsonl", gemini(tokens=None)),
    "gemini-tool-call-without-usage-yet": ("a.jsonl", gemini(tokens=..., toolCalls=[{"args": {"input": 5}}])),
    "csv-header-only": ("a.csv", ["timestamp,model,input_tokens,output_tokens"]),
    "codex-old-format-closed-in-first-reply": ("a.jsonl", codex(LIMITS_ONLY, REASONING, REPLY)),
    "codex-disconnected-in-first-reply": (
        "a.jsonl",
        codex(STARTED, LIMITS_ONLY, REASONING, REPLY, failed("stream disconnected"), done(None)),
    ),
    "codex-interrupted-then-usage-limit": (
        "a.jsonl",
        codex(STARTED, REASONING, REPLY, ABORTED, STARTED, failed("usage limit"), done(None)),
    ),
    "codex-zero-usage": ("a.jsonl", codex(STARTED, REPLY, counted(tokens(0)), done("ok"))),
    "codex-waiting-for-the-second-tool": ("a.jsonl", codex(STARTED, REASONING, CALL, CALL, RESULT)),
    "codex-interrupted-during-a-tool": (
        "a.jsonl",
        codex(STARTED, REASONING, CALL, RESULT, ABORTED, STARTED, REASONING, CALL),
    ),
}


@pytest.mark.parametrize(("name", "lines"), ORDINARY.values(), ids=ORDINARY)
def test_ordinary_logs_without_usage_pass(
    report: Check, watch: Check, write: Writer, name: str, lines: list[str]
) -> None:
    write(f"logs/{name}", lines)
    for out in (report(), watch("--budget", "500")):
        assert out.code == 0, out.err


@pytest.mark.parametrize("case", [name for name in ORDINARY if not name.startswith("csv")])
def test_ordinary_logs_pass_in_the_tool_folder(both_ways: Callable[..., list[int]], case: str) -> None:
    assert both_ways(case.partition("-")[0], *ORDINARY[case]) == [0, 0, 0, 0]


@pytest.mark.parametrize(
    ("tool", "name"), [("claude", "a.jsonl"), ("codex", "a.jsonl"), ("gemini", "a.jsonl"), ("gemini", "a.json")]
)
def test_files_just_created_are_not_a_problem(
    both_ways: Callable[..., list[int]], report: Check, write: Writer, tool: str, name: str
) -> None:
    write(f"logs/{name}", []).write_bytes(b"")
    assert report("--adapter", tool).code == 0
    assert both_ways(tool, name, []) == [0, 0, 0, 0]


@pytest.mark.parametrize("before", [[], [claude_side("queue-operation", sessionId="s")]], ids=["first", "second"])
def test_a_screenshot_in_the_first_message_does_not_hide_the_usage(
    both_ways: Callable[..., list[int]], before: list[str]
) -> None:
    assert both_ways("claude", "a.jsonl", [*before, claude_screenshot(), big()], "50") == [3, 3, 3, 3]


def test_files_of_unknown_size_are_not_taken_for_empty_files(
    report: Check, write: Writer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """讀不到大小（路徑太長、網路磁碟斷線）不等於空檔案，不能略過它的問題。"""
    bad, real = str(write("logs/a.jsonl", ["what is this"])), os.path.getsize

    def getsize(path: str) -> int:
        if str(path) == bad:
            raise OSError(5, "讀不到", path)
        return real(path)

    monkeypatch.setattr(os.path, "getsize", getsize)
    assert report().code == 4


# ---------------------------------------------------------------- 讀不到用量：不能當作 0 元

RENAMED = {
    "claude": [claude_renamed()],
    "codex": codex(STARTED, REPLY, counted(tokens(900, 9), "last_usage"), done("ok")),
    "gemini": gemini(tokens=None, usage={"input": 900, "output": 9})[:1] + gemini(tokens=..., usage={"input": 9})[1:],
    "api": [json.dumps({"created": 1796157300, "model": "m-exact", "token_usage": {"prompt_tokens": 900}})],
}


@pytest.mark.parametrize("tool", RENAMED)
def test_renamed_usage_fields_are_not_zero_cost(report: Check, watch: Check, write: Writer, tool: str) -> None:
    write("logs/a.jsonl", RENAMED[tool])
    for out in (report(), report("--adapter", tool), watch("--budget", "500")):
        assert out.code == 4
        assert "找不到用量" in out.err


def wrapped(line: str) -> str:
    return json.dumps({"v": 2, "event": json.loads(line)})


def renamed(line: str, **names: str) -> str:
    return json.dumps({names.get(key, key): value for key, value in json.loads(line).items()})


def retyped(line: str, kind: str) -> str:
    return json.dumps({**json.loads(line), "type": kind})


# 用量寫在工具的結果和下一次回覆之間，這時整個回合還沒結束
CODEX_TURNS = codex(STARTED, REASONING, CALL, RESULT, counted(tokens(900, 9), "last_usage"), REASONING, CALL)
GEMINI_DOCUMENT = {"sessionId": "s", "projectHash": "h", "items": [json.loads(gemini()[1])]}
# 工具哪天改版：不管是外面多包一層、欄位改名還是類型改名，都不能顯示 0 元而通過
CHANGED: dict[str, tuple[str, list[str]]] = {
    "claude-wrapped": ("a.jsonl", [wrapped(big())]),
    "claude-message-renamed": ("a.jsonl", [renamed(big(session="s"), message="response")]),
    "claude-type-renamed": ("a.jsonl", [claude_screenshot(), retyped(big(), "reply")]),
    "claude-type-and-message-renamed": ("a.jsonl", [renamed(retyped(big(session="s"), "reply"), message="answer")]),
    "codex-wrapped": ("a.jsonl", [wrapped(line) for line in codex(counted(tokens(900)))]),
    "codex-payload-renamed": ("a.jsonl", [renamed(line, payload="data") for line in codex(counted(tokens(900)))]),
    "codex-usage-renamed-before-the-turn-ends": ("a.jsonl", CODEX_TURNS),
    "gemini-wrapped": ("a.jsonl", [wrapped(line) for line in gemini()]),
    "gemini-type-renamed": ("a.jsonl", [gemini()[0], retyped(gemini()[1], "reply")]),
    "gemini-counts-renamed": ("a.jsonl", gemini(tokens={"in": 900, "out": 9})),
    "gemini-messages-renamed": ("a.json", [json.dumps(GEMINI_DOCUMENT)]),
}


@pytest.mark.parametrize("case", CHANGED)
def test_changed_formats_are_not_zero_cost(both_ways: Callable[..., list[int]], case: str) -> None:
    assert both_ways(case.partition("-")[0], *CHANGED[case]) == [4, 4, 4, 4]


@pytest.mark.parametrize(
    ("name", "document", "code"),
    [
        ("a.jsonl", {"custom_id": "a", "result": {"type": "errored", "error": {"type": "invalid_request"}}}, 0),
        ("a.jsonl", {"custom_id": "a", "response": {"body": {"error": {"message": "rate limit"}}}}, 0),
        ("a.json", {"object": "list", "data": []}, 0),  # 真的沒有紀錄
        ("a.json", [], 0),
        ("a.json", {"rows": [{"model": "m-exact"}]}, 4),  # 有內容，但看不懂
        ("a.json", [{"model": "m-exact", "padding": "x" * 1000}] * 300, 4),  # 太大，偵測時只看得到開頭
    ],
    ids=["failed-batch-item", "failed-response", "empty-list", "empty-array", "unknown-shape", "large"],
)
def test_api_logs_without_any_usage(report: Check, write: Writer, name: str, document: Any, code: int) -> None:
    write(f"logs/{name}", [json.dumps(document)])
    assert report("--adapter", "api").code == code


def test_unreadable_local_logs_are_not_reported_as_missing(run: Runner, write: Writer, rates_file: Path) -> None:
    """資料夾裡有紀錄、只是讀不到用量：不能說「沒有找到紀錄檔」，也不要教人用只有 --input 才能用的 --adapter。"""
    home = write("codex/sessions/a.jsonl", RENAMED["codex"]).parent.parent
    err = run("report", "--source", "codex", "--codex-dir", str(home), "--rates", str(rates_file)).err
    assert "1 個檔案認不出格式，或有模型回覆卻找不到用量" in err
    assert "沒有找到" not in err
    assert "--adapter" not in err
    assert "--adapter" in run("report", "--input", str(home), "--rates", str(rates_file)).err


READABLE = {
    "claude": ("a.jsonl", [big()]),
    "codex": ("a.jsonl", codex(counted(tokens(1_000_000)))),
    "gemini": ("a.jsonl", gemini(tokens={"input": 1_000_000})),
    "api": (
        "a.jsonl",
        [json.dumps({"created": 1796157300, "model": "m-exact", "usage": {"prompt_tokens": 1_000_000}})],
    ),
    "csv": ("a.csv", ["timestamp,model,input_tokens", "2026-12-01T20:35:00Z,m-exact,1000000"]),
}


@pytest.mark.parametrize("given", NAMES)
@pytest.mark.parametrize("actual", READABLE)
def test_wrong_adapter_never_passes_as_zero_cost(
    run: Runner, write: Writer, rates_file: Path, actual: str, given: str
) -> None:
    """每一份紀錄都是 100 元、上限 1 元：讀得到就是超過（3），讀不到就是無法判定（4），都不能是 0。"""
    name, lines = READABLE[actual]
    path = write(f"logs/{name}", lines)
    args = ("--input", str(path), "--adapter", given, "--rates", str(rates_file), "-q", "--fail-over", "1")
    code = run("report", *args).code
    assert code == 3 if given == actual else code in (3, 4)


# ---------------------------------------------------------------- --since 之前的舊檔案

BROKEN = {"bad-line": [claude_line(ts="?")], "unrecognized": ["這不是紀錄"]}


@pytest.mark.parametrize("lines", BROKEN.values(), ids=BROKEN)
@pytest.mark.parametrize(("modified", "code"), [(START - 1, 0), (START, 4)], ids=["before", "on-the-day"])
def test_since_ignores_only_files_untouched_before_the_start(
    report: Check, write: Writer, lines: list[str], modified: float, code: int
) -> None:
    write("logs/a.jsonl", [big()])
    os.utime(write("logs/old.jsonl", lines), (modified, modified))
    assert report("--since", "2026-12-01").code == code
    assert report().code == 4  # 沒有 --since 時照樣要算


@pytest.mark.parametrize("lines", BROKEN.values(), ids=BROKEN)
def test_only_files_that_matter_are_named(report: Check, write: Writer, lines: list[str]) -> None:
    """說明原因時舉的例子要是真正要處理的檔案，不是不影響金額的舊檔或空檔。"""
    write("logs/0-empty.jsonl", []).write_bytes(b"")
    os.utime(write("logs/1-old.jsonl", lines), LONG_AGO)
    bad = write("logs/2-new.jsonl", lines)
    for extra in ((), ("--redact",)):
        out = report("--since", "2026-12-01", *extra)
        assert (out.code, "1 " in out.err, "2 個檔案" in out.err) == (4, True, False)
        assert (f"例如 {bad}" in out.err) == (not extra)


@pytest.mark.parametrize("lines", BROKEN.values(), ids=BROKEN)
def test_since_does_not_trust_files_with_unknown_age(
    report: Check, write: Writer, monkeypatch: pytest.MonkeyPatch, lines: list[str]
) -> None:
    write("logs/a.jsonl", [big()])
    os.utime(write("logs/old.jsonl", lines), LONG_AGO)
    monkeypatch.setattr("tokencost.cli.file_mtime", lambda path: None)  # 路徑太長、網路磁碟斷線
    assert report("--since", "2026-12-01").code == 4


@pytest.mark.parametrize("lines", BROKEN.values(), ids=BROKEN)
def test_since_with_a_file_that_disappears_after_parsing(
    report: Check, write: Writer, monkeypatch: pytest.MonkeyPatch, lines: list[str]
) -> None:
    write("logs/a.jsonl", [big()])
    old = write("logs/old.jsonl", lines)
    os.utime(old, LONG_AGO)
    real = scanner.scan

    def scan_then_remove(*args: Any, **kwargs: Any) -> Any:
        result = real(*args, **kwargs)
        old.unlink(missing_ok=True)
        return result

    monkeypatch.setattr("tokencost.cli.scan", scan_then_remove)
    out = report("--since", "2026-12-01")
    assert (out.code, "無法判定" in out.err) == (4, True)


# ---------------------------------------------------------------- watch --once


def fast(**kwargs: Any) -> str:
    line = json.loads(claude_line(**kwargs))
    line["message"]["usage"]["speed"] = "fast"
    return json.dumps(line)


PROBLEMS = {
    "bad-line": ("b.jsonl", [claude_line(ts="?")], "1 行紀錄無法解析"),
    "unrecognized": ("b.jsonl", ["這不是紀錄"], "1 個檔案認不出格式"),
    "broken-file": ("b.json", ['{"model": "m-exact", "usage": {'], "1 個檔案讀取失敗或不完整"),
    "model-without-price": ("b.jsonl", [claude_line(mid="x", model="nobody")], "1 次請求的模型沒有費率（nobody）"),
    "tier-without-factor": ("b.jsonl", [fast(mid="x")], "以牌價計（m-exact 的 fast）"),
}


def test_watch_once_codes_with_complete_data(watch: Check, write: Writer) -> None:
    write("logs/a.jsonl", [big()])
    assert watch("--budget", "100.01").code == 0
    assert watch("--budget", "100").code == 3  # 剛好用完
    assert watch().code == 0  # 沒有預算就沒有東西要判斷


@pytest.mark.parametrize(("name", "lines", "reason"), PROBLEMS.values(), ids=PROBLEMS)
def test_watch_once_cannot_pass_with_incomplete_data(
    watch: Check, write: Writer, name: str, lines: list[str], reason: str
) -> None:
    write("logs/a.jsonl", [big()])
    write(f"logs/{name}", lines)
    out = watch("--budget", "500")
    assert out.code == 4
    assert "無法判定" in out.err
    assert reason in out.err
    if "檔案" in reason or "行" in reason:  # 要說是哪一個檔案，才知道去哪裡處理
        assert f"b{Path(name).suffix}" in out.err
        assert f"b{Path(name).suffix}" in out.out
    assert "--allow-incomplete" in out.err
    allowed = watch("--budget", "500", "--allow-incomplete")
    assert (allowed.code, allowed.err) == (0, "")
    assert watch("--budget", "50").code == 3  # 已經超過：資料補齊只會更多
    assert watch().code == 0
    [problem] = watch("--budget", "500", "--format", "json").json()["problems"]
    assert reason in problem


def test_watch_once_without_any_logs_cannot_pass(run: Runner, watch: Check, tmp_path: Path, rates_file: Path) -> None:
    """排程用錯帳號、資料夾是空的：沒有資料，不等於沒有花錢。"""
    (tmp_path / "logs").mkdir()
    local = run("watch", "--once", "--budget", "500", "--rates", str(rates_file))  # 家目錄裡什麼工具都沒有
    for out in (watch("--budget", "500"), local):
        assert out.code == 4
        assert "找不到任何紀錄檔" in out.err
    assert watch("--budget", "500", "--allow-incomplete").code == 0
    assert watch().code == 0


def test_watch_once_ignores_compressed_logs_older_than_the_lookback(
    watch: Check, write: Writer, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(zstd_mod.BACKEND_ENV, "none")
    zstd_mod.reset_backend_cache()
    write("logs/a.jsonl", [big()])
    packed = write("logs/b.jsonl.zst", ["x"])
    out = watch("--budget", "500")
    assert (out.code, "1 個壓縮紀錄沒有解壓方式" in out.err) == (4, True)
    os.utime(packed, LONG_AGO)  # 解得開也不會讀：不可能有這個視窗的紀錄
    assert watch("--budget", "500").code == 0


def test_watch_reads_files_with_unknown_age(watch: Check, write: Writer, monkeypatch: pytest.MonkeyPatch) -> None:
    """讀不到修改時間時不能當成很久沒動而跳過，否則少算了也不會說。"""
    os.utime(write("logs/a.jsonl", [big()]), LONG_AGO)
    assert watch("--budget", "50").code == 0  # 很久沒動：不可能有這個視窗的紀錄
    monkeypatch.setattr("tokencost.cli.file_mtime", lambda path: None)
    assert watch("--budget", "50").code == 3


# ---------------------------------------------------------------- watch：分叉的 Codex session


def put_session(write: Writer, sid: str, events: list[str], modified: float | None = None) -> Path:
    path = write(f"logs/rollout-2026-12-01T00-00-00-{sid}.jsonl", events)
    if modified is not None:
        os.utime(path, (modified, modified))
    return path


def session(sid: str, *events: str, parent: str | None = None, ts: str) -> list[str]:
    more = {"forked_from_id": parent} if parent else {}
    return [codex_event(ts, "session_meta", {"id": sid, "cwd": "D:\\p", **more}), codex_turn(ts=ts), *events]


OLD, FORKED, NOW = "2026-11-20T00:00:00Z", "2026-12-01T20:30:00Z", "2026-12-01T20:35:00Z"
OLD_MTIME = datetime.fromisoformat("2026-11-20T00:00:00+00:00").timestamp()
FIRST, SECOND = tokens(1000, 10), tokens(2000, 20)
TOTAL = tokens(3000, 30)


def test_watch_does_not_count_old_history_copied_into_a_fork(watch: Check, write: Writer) -> None:
    source = put_session(write, "s-old", session("s-old", codex_tc(OLD, FIRST, FIRST), ts=OLD), OLD_MTIME)
    put_session(
        write,
        "s-fork",
        session("s-fork", codex_tc(FORKED, FIRST, FIRST), codex_tc(NOW, SECOND, TOTAL), parent="s-old", ts=FORKED),
    )
    out = watch("--budget", "500", "--format", "json")
    data = out.json()
    assert (data["totals"]["requests"], data["totals"]["output_tokens"]) == (1, 20)  # 只有分叉之後自己的那一次
    assert (out.code, data["notes"]) == (0, [])

    source.unlink()  # 來源不在：分不出哪些是複製來的，金額可能偏高，要說明；偏高不影響「沒有超過」的結論
    out = watch("--budget", "500", "--format", "json")
    data = out.json()
    assert data["totals"]["requests"] == 2
    [note] = data["notes"]
    assert "1 個分叉來源的工作階段找不到" in note
    assert (out.code, data["problems"]) == (0, [])


def test_watch_stays_quiet_about_old_forks_outside_the_window(watch: Check, write: Writer) -> None:
    """很久以前分叉、來源早就刪掉的 session：不管有沒有一起讀進來，都和現在的視窗無關。"""
    put_session(
        write, "s-old", session("s-old", codex_tc(OLD, FIRST, FIRST), parent="s-gone", ts=OLD), modified=OLD_MTIME
    )
    write("logs/a.jsonl", [big()])
    assert watch("--format", "json").json()["notes"] == []
    put_session(
        write,
        "s-fork",
        session("s-fork", codex_tc(FORKED, FIRST, FIRST), codex_tc(NOW, SECOND, TOTAL), parent="s-old", ts=FORKED),
    )
    data = watch("--format", "json").json()
    assert (data["totals"]["requests"], data["notes"]) == (2, [])
