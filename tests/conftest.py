"""測試共用的工具：產生假紀錄、隔離環境變數。"""

from __future__ import annotations

import importlib
import json
import shutil
import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from tokencost import cli
from tokencost import zstd as zstd_mod

ROOT = Path(__file__).resolve().parent.parent
SAMPLE_LOGS = ROOT / "examples" / "sample-logs"

# 數字好算的測試費率：一般價、長上下文價、萬用字元規則
TEST_RATES_TOML = """\
long_context_threshold = 200000

[models."m-exact"]
input = 1.0
output = 10.0
cache_write_5m = 2.0
cache_write_1h = 3.0
cache_read = 0.5

[models."m-exact".long_context]
input = 100.0
output = 1000.0
cache_write_5m = 200.0
cache_write_1h = 300.0
cache_read = 50.0

[models."m-*"]
input = 7.0
output = 7.0
cache_write_5m = 7.0
cache_write_1h = 7.0
cache_read = 7.0

[models."m-ex*"]
input = 9.0
output = 9.0
cache_write_5m = 9.0
cache_write_1h = 9.0
cache_read = 9.0
"""

# 與 examples/sample-logs 搭配的費率（和內建費率表相同的數字，但寫死在測試裡，
# 內建費率日後調價也不會影響手算的標準答案）
SAMPLE_RATES_TOML = """\
long_context_threshold = 200000

[models."claude-opus-5-5"]
input = 4
output = 20
cache_write_5m = 5
cache_write_1h = 8
cache_read = 0.20

[models."claude-sonnet-5-5"]
input = 2
output = 10
cache_write_5m = 2.5
cache_write_1h = 4
cache_read = 0.10

[models."gpt-6.2-sol"]
input = 2
output = 10
cache_write_5m = 2.5
cache_write_1h = 5
cache_read = 0.10

[models."gpt-6.2-sol".long_context]
input = 4
output = 15
cache_write_5m = 5
cache_write_1h = 10
cache_read = 0.20
"""


def claude_line(
    mid: str | None = "msg_1",
    rid: str | None = "req_1",
    model: Any = "m-exact",
    ts: Any = "2026-12-01T20:35:11.955Z",
    inp: Any = 10,
    out: Any = 20,
    cw5: int = 30,
    cw1h: int = 40,
    cr: Any = 50,
    cwd: Any = "C:\\proj\\alpha",
    split: bool = True,
    session: str | None = None,
) -> str:
    usage: dict[str, Any] = {
        "input_tokens": inp,
        "output_tokens": out,
        "cache_read_input_tokens": cr,
        "cache_creation_input_tokens": cw5 + cw1h,
    }
    if split:
        usage["cache_creation"] = {"ephemeral_5m_input_tokens": cw5, "ephemeral_1h_input_tokens": cw1h}
    line: dict[str, Any] = {"type": "assistant", "message": {"model": model, "role": "assistant", "usage": usage}}
    if ts is not None:
        line["timestamp"] = ts
    if cwd is not None:
        line["cwd"] = cwd
    if rid is not None:
        line["requestId"] = rid
    if mid is not None:
        line["message"]["id"] = mid
    if session is not None:
        line["sessionId"] = session
    return json.dumps(line, ensure_ascii=False)


def codex_event(ts: str, kind: str, payload: Any) -> str:
    return json.dumps({"timestamp": ts, "type": kind, "payload": payload}, ensure_ascii=False)


def codex_turn(model: str = "m-exact", cwd: str = "D:\\proj\\gamma", ts: str = "2026-12-03T00:00:01Z") -> str:
    return codex_event(ts, "turn_context", {"cwd": cwd, "model": model})


def codex_tc(ts: str, last: dict[str, Any] | None, total: dict[str, Any] | None) -> str:
    info = None if last is None and total is None else {"last_token_usage": last, "total_token_usage": total}
    return codex_event(ts, "event_msg", {"type": "token_count", "info": info})


def gemini_meta(session: str = "gem-session-1", project_hash: str = "abc123def4567890") -> str:
    return json.dumps(
        {
            "sessionId": session,
            "projectHash": project_hash,
            "startTime": "2026-12-01T00:00:00.000Z",
            "lastUpdated": "2026-12-01T00:00:00.000Z",
            "kind": "main",
        }
    )


def gemini_message(
    mid: str = "m1",
    ts: str = "2026-12-01T01:00:00.000Z",
    model: Any = "gemini-4-carbon",
    tokens: dict[str, Any] | None = None,
    kind: str = "gemini",
) -> dict[str, Any]:
    msg: dict[str, Any] = {"id": mid, "timestamp": ts, "type": kind, "content": "…"}
    if kind == "gemini":
        msg["model"] = model
        msg["tokens"] = tokens or {
            "input": 1000,
            "output": 200,
            "cached": 600,
            "thoughts": 50,
            "tool": 10,
            "total": 1260,
        }
    return msg


Writer = Callable[..., Path]


class Run:
    def __init__(self, code: int, out: str, err: str) -> None:
        self.code, self.out, self.err = code, out, err

    def json(self) -> Any:
        return json.loads(self.out)


Runner = Callable[..., Run]


@pytest.fixture
def run(capsys: pytest.CaptureFixture[str]) -> Runner:
    """從命令列進入點執行，和使用者實際打的指令相同：run("report", "--input", …)。"""

    def _run(*args: str) -> Run:
        code = cli.main(list(args))
        captured = capsys.readouterr()
        return Run(code, captured.out, captured.err)

    return _run


@pytest.fixture
def write(tmp_path: Path) -> Writer:
    """在暫存資料夾寫一個 jsonl 檔：write("相對路徑", [行, ...], tail=b"結尾沒換行的殘行")。"""

    def _write(rel: str, lines: list[str], tail: bytes = b"") -> Path:
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(("\n".join(lines) + "\n").encode("utf-8") + tail)
        return p

    return _write


@pytest.fixture(autouse=True)
def _isolate(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """不讓測試讀到使用者真實的費率表、紀錄與環境變數。"""
    home = tmp_path / "home"
    home.mkdir()
    for name in ("TOKENCOST_RATES", "TOKENCOST_ZSTD", "TOKENCOST_DEBUG", "CLAUDE_CONFIG_DIR", "CODEX_HOME"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("TOKENCOST_CACHE_DIR", str(tmp_path / "cache"))
    zstd_mod.reset_backend_cache()
    yield
    zstd_mod.reset_backend_cache()


@pytest.fixture
def rates_file(tmp_path: Path) -> Path:
    p = tmp_path / "rates.toml"
    p.write_text(TEST_RATES_TOML, encoding="utf-8")
    return p


@pytest.fixture
def sample_rates(tmp_path: Path) -> Path:
    p = tmp_path / "sample-rates.toml"
    p.write_text(SAMPLE_RATES_TOML, encoding="utf-8")
    return p


def available_backends() -> list[str]:
    zstd_mod.reset_backend_cache()
    found = [name for name in zstd_mod.BACKENDS if zstd_mod._probe(name) is not None]
    zstd_mod.reset_backend_cache()
    return found


def compress_bytes(data: bytes) -> bytes | None:
    """用手邊任何一種方式壓成 zstd；都沒有就回傳 None。"""
    for module in ("compression.zstd", "zstandard"):
        try:
            mod: Any = importlib.import_module(module)
        except ImportError:
            continue
        if module == "zstandard":
            return bytes(mod.ZstdCompressor().compress(data))
        return bytes(mod.compress(data))
    exe = shutil.which("zstd")
    if exe:
        done = subprocess.run([exe, "-q", "-c"], input=data, capture_output=True, check=True)
        return done.stdout
    return None
