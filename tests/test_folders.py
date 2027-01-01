"""用資料夾路徑讀紀錄：本機工具放在旁邊的其他檔案不是紀錄，列不出內容的資料夾不能無聲無息地少算。"""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from tests.conftest import Run, Runner, Writer, claude_line, codex_tc, codex_turn, gemini_message, gemini_meta
from tokencost.adapters import get
from tokencost.discovery import discover_inputs

SID = "33333333-aaaa-4bbb-8ccc-000000000003"
SESSION = f".claude/projects/p/{SID}"
NOW = "2026-12-01T20:35:00Z"
AT = "2026-12-01T21:00Z"
Check = Callable[..., Run]

# 照各工具實際的資料夾結構，每個紀錄檔有一次請求
LOGS = {
    f"{SESSION}.jsonl": [claude_line(mid="m1")],
    f"{SESSION}/subagents/agent-a.jsonl": [claude_line(mid="m2")],
    f"{SESSION}/subagents/workflows/wf_1/agent-b.jsonl": [claude_line(mid="m3")],
    ".codex/archived_sessions/rollout-b.jsonl": [codex_turn(), codex_tc(NOW, {"input_tokens": 9}, None)],
    ".codex/sessions/2026/12/01/rollout-a.jsonl": [codex_turn(), codex_tc(NOW, {"input_tokens": 9}, None)],
    ".gemini/tmp/p/chats/session-1.jsonl": [gemini_meta(), json.dumps(gemini_message(ts=NOW, model="m-exact"))],
}
# 設定、登入資料、輸入歷史、清單與附屬檔。內容故意放有用量數字的壞紀錄：讀了任何一個就會被發現
OTHERS = [
    ".claude/.credentials.json",
    ".claude/history.jsonl",
    ".claude/plugins/x/plugin.json",
    ".claude/settings.json",
    ".claude/projects/p/sessions-index.json",
    f"{SESSION}/custom-title.json",
    f"{SESSION}/subagents/agent-a.meta.json",
    f"{SESSION}/subagents/agent-a.prefix.json",
    f"{SESSION}/subagents/workflows/wf_1/journal.jsonl",
    f"{SESSION}/tool-results/toolu_1.json",
    f"{SESSION}/workflows/wf_1.json",
    ".codex/auth.json",
    ".codex/history.jsonl",
    ".codex/log/x.jsonl",
    ".gemini/oauth_creds.json",
    ".gemini/settings.json",
    ".gemini/tmp/p/checkpoint-a.json",
    ".gemini/tmp/p/checkpoints/c.json",
    ".gemini/tmp/p/logs.json",
]
NOT_A_LOG = ['{"model": "m-exact", "usage": {"input_tokens": 1, "x": ']


def found_in(root: Path, base: Path) -> list[str]:
    return sorted(Path(f.path).relative_to(base).as_posix() for f in discover_inputs([root]).files)


@pytest.mark.parametrize(
    "root",
    [
        "",  # 好幾個工具的資料夾放在一起（例如從別台機器複製過來）
        ".claude",
        ".claude/projects",
        SESSION,
        f"{SESSION}/subagents",
        ".codex",
        ".gemini",
        ".gemini/tmp",
        ".gemini/tmp/p",
    ],
)
def test_only_logs_are_read_from_tool_folders(
    run: Runner, write: Writer, tmp_path: Path, rates_file: Path, root: str
) -> None:
    base = tmp_path / "machine"
    for rel, lines in LOGS.items():
        write(f"machine/{rel}", lines)
    for rel in OTHERS:
        write(f"machine/{rel}", NOT_A_LOG)
    expected = sorted(rel for rel in LOGS if rel.startswith(f"{root}/" if root else ""))
    assert found_in(base / root, base) == expected
    common = ("--rates", str(rates_file), "--no-cache")
    out = run("report", "--input", str(base / root), *common, "-q", "--format", "json", "--fail-over", "500")
    assert (out.code, out.json()["total"]["requests"]) == (0, len(expected))
    assert run("watch", str(base / root), "--once", "--at", AT, "--budget", "500", *common).code == 0


def test_local_mode_skips_the_workflow_journal(write: Writer, tmp_path: Path) -> None:
    for rel in [*LOGS, *OTHERS]:
        write(f"machine/{rel}", NOT_A_LOG)
    files = get("claude").find_logs(tmp_path / "machine" / ".claude", True).files
    assert sorted(Path(p).name for p in files) == [f"{SID}.jsonl", "agent-a.jsonl", "agent-b.jsonl"]


@pytest.mark.parametrize(
    "rel",
    [
        f"{SID}/a.json",  # 每次執行一個資料夾，名稱剛好也是這種編號
        f"{SID}/workflows/a.json",
        f"x{SID}/subagents/a.json",
        "run/subagents/a.json",
        "run/tool-results/a.json",
        "app/chats/a.json",
        "app/logs.json",
        "tmp/p/logs.json",
        "journal.jsonl",
    ],
)
def test_own_logs_are_never_mistaken_for_tool_files(write: Writer, tmp_path: Path, rel: str) -> None:
    """自己的程式記下的 API 紀錄，資料夾名稱再像也要照讀：略過就是少算，而且不會有人發現。"""
    write(f"logs/{rel}", [json.dumps({"model": "m", "created": 1, "usage": {"prompt_tokens": 1}})])
    assert found_in(tmp_path / "logs", tmp_path / "logs") == [rel]


def test_a_folder_given_inside_a_tool_folder_is_read(write: Writer, tmp_path: Path) -> None:
    write(".claude/my-proxy/a.json", ["{}"])
    assert found_in(tmp_path / ".claude" / "my-proxy", tmp_path) == [".claude/my-proxy/a.json"]


def test_attachments_are_recognized_after_the_main_log_is_gone(write: Writer, tmp_path: Path) -> None:
    """Claude Code 會定期清掉舊紀錄，留下的附屬檔不能讓上限檢查每次都無法判定。"""
    write(f"p/{SID}/tool-results/toolu_1.json", NOT_A_LOG)
    write(f"p/{SID}/subagents/agent-a.meta.json", NOT_A_LOG)
    log = write(f"p/{SID}/subagents/agent-a.jsonl", ["{}"])
    assert [f.path for f in discover_inputs([tmp_path / "p"]).files] == [str(log)]


# ---------------------------------------------------------------- 列不出內容的資料夾


@pytest.fixture
def lock(monkeypatch: pytest.MonkeyPatch) -> Callable[[Path, type[OSError]], None]:
    """讓列出某個資料夾的內容時出錯。"""

    def _lock(folder: Path, error: type[OSError] = PermissionError) -> None:
        real = os.scandir

        def scandir(path: Any = ".") -> Any:
            if os.path.abspath(path) == str(folder):
                raise error(13, "被拒絕了。", str(path))
            return real(path)

        monkeypatch.setattr(os, "scandir", scandir)

    return _lock


@pytest.fixture
def home(write: Writer) -> Path:
    """主對話 1 次請求，子代理另外 1 次。"""
    write(f"claude/projects/p/{SID}/subagents/agent-a.jsonl", [claude_line(mid="m2")])
    return write(f"claude/projects/p/{SID}.jsonl", [claude_line(mid="m1")]).parent.parent.parent


def test_unlistable_folders_make_the_data_incomplete(
    run: Runner, home: Path, rates_file: Path, lock: Callable[..., None]
) -> None:
    hidden = home / "projects" / "p" / SID / "subagents"
    os.utime(hidden, (1, 1))  # 資料夾的修改時間很舊，裡面的檔案可能是新的：--since 不能因此放過
    lock(hidden)
    common = ("--rates", str(rates_file), "--no-cache")
    local = ("--claude-dir", str(home), "--source", "claude")
    for args in (
        ("report", *local, "--since", "2026-12-01"),
        ("report", "--input", str(home)),
        ("audit", str(home)),
        ("compare", str(home), str(home)),
    ):
        out = run(*args, *common, "--fail-over", "500")
        assert (out.code, "1 個資料夾列不出內容" in out.err) == (4, True), args
        assert str(hidden) in out.err
    out = run("watch", str(home), "--once", "--at", AT, "--budget", "500", *common)
    assert (out.code, f"1 個資料夾列不出內容，例如 {hidden}" in out.err) == (4, True)
    shown = run("report", *local, *common)
    assert shown.code == 0
    assert f"  {hidden}：列不出內容：被拒絕了\n" in shown.err
    assert run("report", *local, *common, "-q", "--format", "json").json()["scan"]["file_errors"] == [
        {"path": str(hidden), "error": "列不出內容：被拒絕了"}
    ]
    masked = run("report", *local, *common, "--redact", "--fail-over", "500", "--format", "json")
    assert masked.code == 4
    assert SID not in masked.out + masked.err
    checks = {c["name"]: c for c in run("doctor", "--claude-dir", str(home), "--format", "json").json()["checks"]}
    assert checks["logs_folders"]["status"] == "fail"
    assert str(hidden) in checks["logs_folders"]["message"]


def test_nothing_listable_is_not_reported_as_no_logs(
    run: Runner, home: Path, rates_file: Path, lock: Callable[..., None]
) -> None:
    lock(home / "projects")
    args = ("--claude-dir", str(home), "--source", "claude", "--rates", str(rates_file))
    out = run("report", *args, "--fail-over", "500")
    assert (out.code, "找不到任何紀錄檔" in out.err) == (4, False)
    out = run("watch", str(home), "--once", "--at", AT, "--budget", "500", "--rates", str(rates_file))
    assert (out.code, "1 個資料夾列不出內容" in out.err, "找不到任何紀錄檔" in out.err) == (4, True, False)


def test_folders_that_just_disappeared_are_not_a_problem(
    run: Runner, home: Path, rates_file: Path, lock: Callable[..., None]
) -> None:
    """列出上一層之後、進去之前被刪掉（例如工具清掉舊紀錄）：裡面已經沒有東西可以算。"""
    lock(home / "projects" / "p" / SID / "subagents", FileNotFoundError)
    out = run("report", "--input", str(home), "--rates", str(rates_file), "--fail-over", "500")
    assert (out.code, "列不出內容" in out.err) == (0, False)


@pytest.mark.skipif(os.name != "nt", reason="只有 Windows 會把太長的路徑說成不存在")
def test_windows_paths_that_are_too_long_never_pass_silently(
    run: Runner, tmp_path: Path, rates_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """子代理的資料夾路徑剛好 259 個字元。有開啟長路徑支援時讀得到（3），沒有時要說資料不完整（4）。"""
    base, tail = tmp_path / "logs", f"{SID}\\subagents"
    folder = f"{base}\\{'x' * (259 - len(str(base)) - len(tail) - 2)}\\{tail}"
    assert len(folder) == 259
    os.makedirs(f"\\\\?\\{folder}")
    for path, mid, tokens in ((os.path.dirname(folder) + ".jsonl", "m1", 1), (f"{folder}\\agent-a.jsonl", "m2", 10**6)):
        Path(f"\\\\?\\{path}").write_text(claude_line(mid=mid, inp=tokens) + "\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    for root in (str(base), "logs"):  # 相對路徑看起來很短，實際上一樣太長
        assert run("report", "--input", root, "--rates", str(rates_file), "--fail-over", "50").code in (3, 4)


# ---------------------------------------------------------------- 指定好幾個資料夾，其中一個沒有紀錄


def test_folders_without_any_logs_are_mentioned(run: Runner, write: Writer, tmp_path: Path, rates_file: Path) -> None:
    """彙整好幾台機器時，其中一台同步失敗就會少算：金額照算，但要說出來。"""
    full, empty = write("a/s.jsonl", [claude_line()]).parent, tmp_path / "b"
    empty.mkdir()
    note = f"在 {empty} 沒有找到紀錄檔"
    common = ("--rates", str(rates_file), "--no-cache")
    for args in (
        ("report", "--input", str(full), "--input", str(empty), "--fail-over", "500"),
        ("audit", str(full), str(empty), "--fail-over", "500"),
    ):
        out = run(*args, *common)
        assert (out.code, note in out.err) == (0, True), args
        masked = run(*args, *common, "--redact")
        assert (masked.code, "沒有找到紀錄檔" in masked.err, str(empty) in masked.err) == (0, True, False), args
    watch = run("watch", str(full), str(empty), "--once", "--at", AT, "--budget", "500", "--format", "json", *common)
    assert (watch.code, watch.json()["problems"]) == (0, [])
    assert watch.json()["notes"] == [f"注意：{note}。"]
