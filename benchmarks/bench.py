"""TokenCost 壓力測試：產生大量模擬紀錄，量測解析耗時與峰值記憶體。

用法（在專案資料夾執行）：

    python benchmarks/bench.py                         # 預設 20 萬行、單一行程、跑 3 次取最佳
    python benchmarks/bench.py --lines 500000 --jobs 4
    python benchmarks/bench.py --impl 其他版本的資料夾     # 比較另一份 tokencost 程式（優化前後對比）
    python benchmarks/bench.py --max-mb 300 --max-seconds 30   # 超過門檻時結束代碼為 1（給 CI 用）
    python benchmarks/bench.py --cache warm                    # 量測沿用解析快取的情況（off／cold／warm）

模擬紀錄寫在系統暫存資料夾，跑完自動刪除（--keep 可以保留下來檢查）。
每次量測都在新的子行程裡執行 ``tokencost --format json``，所以峰值記憶體不會互相影響。
``--jobs 1`` 時峰值記憶體涵蓋全部工作；``--jobs`` 大於 1 時只量得到主行程（子行程另計）。
"""

from __future__ import annotations

import argparse
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent

# 子行程裡執行：載入指定版本的 tokencost，跑完印出耗時、峰值記憶體與總數
RUNNER = r"""
import contextlib, io, json, os, sys, time
sys.path.insert(0, sys.argv[1])
args = json.loads(sys.argv[2])

def peak_rss_bytes():
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        class PMC(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                        ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                        ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t)]
        pmc = PMC(); pmc.cb = ctypes.sizeof(PMC)
        k32 = ctypes.WinDLL("kernel32"); psapi = ctypes.WinDLL("psapi")
        k32.GetCurrentProcess.restype = wintypes.HANDLE
        psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(PMC), wintypes.DWORD]
        psapi.GetProcessMemoryInfo(k32.GetCurrentProcess(), ctypes.byref(pmc), pmc.cb)
        return pmc.PeakWorkingSetSize
    import resource
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak if sys.platform == "darwin" else peak * 1024

baseline = peak_rss_bytes()
from tokencost import cli
out = io.StringIO()
start = time.perf_counter()
with contextlib.redirect_stdout(out):
    code = cli.main(args)
elapsed = time.perf_counter() - start
data = json.loads(out.getvalue())
total = data["total"]
print(json.dumps({
    "code": code,
    "seconds": elapsed,
    "peak_mb": peak_rss_bytes() / 2**20,
    "startup_mb": baseline / 2**20,
    "requests": total["requests"],
    "cost_total": total["cost_total"],
    "files": data["scan"]["files"],
}))
"""

PROJECTS = [f"D:\\bench\\project-{i:02d}" for i in range(12)]
CLAUDE_MODELS = ["claude-opus-5-5", "claude-sonnet-5-5", "claude-fable-5-2", "claude-haiku-5-5"]
CODEX_MODELS = ["gpt-6.2-sol", "gpt-6.1-sol", "gpt-6.2-astra"]


@dataclass
class Dataset:
    root: Path
    lines: int
    bytes: int
    files: int


def _iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(ts)) + f".{int(ts * 1000) % 1000:03d}Z"


def _claude_session(rng: random.Random, start: float, n_lines: int, sid: str, project: str) -> list[str]:
    """一個 Claude Code session：使用者訊息、工具結果（長文字）、每個回應寫 2～3 行（串流途中＋最終）。"""
    lines: list[str] = []
    ts = start
    req = 0
    filler = "x" * rng.randint(300, 1500)
    while len(lines) < n_lines:
        ts += rng.uniform(2, 90)
        req += 1
        mid, rid = f"msg_{sid}_{req}", f"req_{sid}_{req}"
        lines.append(
            json.dumps(
                {
                    "type": "user",
                    "timestamp": _iso(ts),
                    "cwd": project,
                    "sessionId": sid,
                    "uuid": f"u{req}",
                    "message": {"role": "user", "content": filler},
                }
            )
        )
        model = rng.choice(CLAUDE_MODELS)
        usage = {
            "input_tokens": rng.randint(1, 50),
            "cache_creation_input_tokens": 0,
            "cache_read_input_tokens": rng.randint(10_000, 400_000),
            "output_tokens": rng.randint(50, 4000),
            "cache_creation": {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": rng.randint(0, 20_000)},
        }
        usage["cache_creation_input_tokens"] = usage["cache_creation"]["ephemeral_1h_input_tokens"]  # type: ignore[index]
        for part in range(rng.randint(2, 3)):
            u = dict(usage)
            if part == 0:
                u["output_tokens"] = 1
            lines.append(
                json.dumps(
                    {
                        "type": "assistant",
                        "timestamp": _iso(ts + part),
                        "cwd": project,
                        "sessionId": sid,
                        "requestId": rid,
                        "uuid": f"a{req}-{part}",
                        "message": {
                            "id": mid,
                            "type": "message",
                            "role": "assistant",
                            "model": model,
                            "content": [{"type": "text", "text": filler[:200]}],
                            "usage": u,
                        },
                    }
                )
            )
        lines.append(
            json.dumps(
                {
                    "type": "user",
                    "timestamp": _iso(ts + 5),
                    "cwd": project,
                    "sessionId": sid,
                    "message": {"role": "user", "content": [{"type": "tool_result", "content": filler}]},
                }
            )
        )
    return lines[:n_lines]


def _codex_session(rng: random.Random, start: float, n_lines: int, sid: str, project: str) -> list[str]:
    """一個 Codex session：session_meta、turn_context、回應內容與 token_count（含重複送出的事件）。"""
    lines = [json.dumps({"timestamp": _iso(start), "type": "session_meta", "payload": {"id": sid, "cwd": project}})]
    model = rng.choice(CODEX_MODELS)
    lines.append(
        json.dumps({"timestamp": _iso(start), "type": "turn_context", "payload": {"cwd": project, "model": model}})
    )
    ts = start
    total_in = total_out = 0
    filler = "y" * rng.randint(200, 1200)
    while len(lines) < n_lines:
        ts += rng.uniform(2, 60)
        lines.append(
            json.dumps(
                {
                    "timestamp": _iso(ts),
                    "type": "response_item",
                    "payload": {"type": "message", "role": "assistant", "content": filler},
                }
            )
        )
        inp = rng.randint(5_000, 300_000)
        cached = int(inp * rng.uniform(0.5, 0.95))
        out = rng.randint(50, 3000)
        total_in += inp
        total_out += out
        last = {
            "input_tokens": inp,
            "cached_input_tokens": cached,
            "output_tokens": out,
            "reasoning_output_tokens": out // 3,
        }
        total = {"input_tokens": total_in, "output_tokens": total_out}
        event = json.dumps(
            {
                "timestamp": _iso(ts),
                "type": "event_msg",
                "payload": {"type": "token_count", "info": {"last_token_usage": last, "total_token_usage": total}},
            }
        )
        lines.append(event)
        if rng.random() < 0.3:
            lines.append(event)  # 重複送出的事件
    return lines[:n_lines]


def generate(root: Path, lines: int, files: int, seed: int = 7) -> Dataset:
    """在 root 底下產生約 lines 行的 Claude Code（70%）與 Codex（30%）紀錄。"""
    rng = random.Random(seed)
    start = time.mktime((2026, 11, 1, 0, 0, 0, 0, 0, 0))
    claude_files = max(1, round(files * 0.7))
    codex_files = max(1, files - claude_files)
    per_claude = max(10, int(lines * 0.7) // claude_files)
    per_codex = max(10, (lines - per_claude * claude_files) // codex_files)
    total_lines = total_bytes = 0

    def write(path: Path, content: list[str]) -> None:
        nonlocal total_lines, total_bytes
        path.parent.mkdir(parents=True, exist_ok=True)
        data = ("\n".join(content) + "\n").encode("utf-8")
        path.write_bytes(data)
        total_lines += len(content)
        total_bytes += len(data)

    for i in range(claude_files):
        sid = f"c{i:05d}"
        project = rng.choice(PROJECTS)
        folder = project.replace(":", "-").replace("\\", "-")
        session_start = start + rng.uniform(0, 40 * 86_400)
        write(
            root / "claude" / "projects" / folder / f"{sid}.jsonl",
            _claude_session(rng, session_start, per_claude, sid, project),
        )
    for i in range(codex_files):
        sid = f"x{i:05d}"
        session_start = start + rng.uniform(0, 40 * 86_400)
        day = time.strftime("%Y/%m/%d", time.gmtime(session_start))
        write(
            root / "codex" / "sessions" / day / f"rollout-{sid}.jsonl",
            _codex_session(rng, session_start, per_codex, sid, rng.choice(PROJECTS)),
        )
    return Dataset(root, total_lines, total_bytes, claude_files + codex_files)


def run_once(impl: Path, data: Path, jobs: int, cache_dir: Path | None) -> dict[str, Any]:
    """在新的子行程跑一次。cache_dir 為 None 時加 --no-cache（舊版沒有快取，不能用這個模式）。"""
    args = [
        "--claude-dir",
        str(data / "claude"),
        "--codex-dir",
        str(data / "codex"),
        "--format",
        "json",
        "-q",
        "--jobs",
        str(jobs),
    ]
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "TOKENCOST_RATES": ""}
    if cache_dir is None:
        args.append("--no-cache")
    else:
        env["TOKENCOST_CACHE_DIR"] = str(cache_dir)
    done = subprocess.run(
        [sys.executable, "-c", RUNNER, str(impl), json.dumps(args)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        check=False,
        timeout=900,
    )
    if done.returncode != 0:
        raise SystemExit(f"量測失敗：\n{done.stderr}")
    result: dict[str, Any] = json.loads(done.stdout.strip().splitlines()[-1])
    return result


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="TokenCost 壓力測試")
    p.add_argument("--lines", type=int, default=200_000, help="總行數（預設 200,000）")
    p.add_argument("--files", type=int, default=40, help="檔案數（預設 40）")
    p.add_argument("--single-file", action="store_true", help="全部寫進一個 Claude Code 檔（測大檔串流）")
    p.add_argument("--jobs", type=int, default=1, help="tokencost 的 --jobs（預設 1，記憶體才量得完整）")
    p.add_argument("--repeat", type=int, default=3, help="重複幾次取最佳（預設 3）")
    p.add_argument("--impl", type=Path, default=ROOT, help="要量測的 tokencost 所在資料夾（預設本專案）")
    p.add_argument("--keep", action="store_true", help="不要刪除產生的模擬紀錄")
    p.add_argument(
        "--cache",
        choices=("cold", "warm", "off"),
        default="cold",
        help="cold：每次用空的快取（第一次執行，含寫入快取）；warm：先跑一次建好快取再量；off：--no-cache",
    )
    p.add_argument("--max-seconds", type=float, help="耗時超過就回傳 1")
    p.add_argument("--max-mb", type=float, help="峰值記憶體超過就回傳 1")
    p.add_argument("--json", action="store_true", help="以 JSON 輸出結果")
    a = p.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8", errors="replace")
    if a.lines < 1 or a.files < 1 or a.repeat < 1 or a.jobs < 1:
        p.error("--lines、--files、--repeat、--jobs 都要是正整數")

    tmp = Path(tempfile.mkdtemp(prefix="tokencost-bench-"))
    try:
        t0 = time.perf_counter()
        if a.single_file:
            rng = random.Random(7)
            lines = _claude_session(rng, time.mktime((2026, 11, 1, 0, 0, 0, 0, 0, 0)), a.lines, "big", PROJECTS[0])
            path = tmp / "claude" / "projects" / "big" / "big.jsonl"
            path.parent.mkdir(parents=True)
            data = ("\n".join(lines) + "\n").encode("utf-8")
            path.write_bytes(data)
            (tmp / "codex").mkdir()
            ds = Dataset(tmp, len(lines), len(data), 1)
        else:
            ds = generate(tmp, a.lines, a.files)
        gen_seconds = time.perf_counter() - t0
        runs = []
        for i in range(a.repeat):
            if a.cache == "off":
                runs.append(run_once(a.impl, tmp, a.jobs, None))
                continue
            cache_dir = tmp / f"cache-{i}"
            if a.cache == "warm":
                run_once(a.impl, tmp, a.jobs, cache_dir)  # 先建好快取
            runs.append(run_once(a.impl, tmp, a.jobs, cache_dir))
        best = min(runs, key=lambda r: r["seconds"])
        result = {
            "impl": str(a.impl),
            "lines": ds.lines,
            "files": ds.files,
            "megabytes": round(ds.bytes / 2**20, 1),
            "jobs": a.jobs,
            "cache": a.cache,
            "generate_seconds": round(gen_seconds, 2),
            "best_seconds": round(best["seconds"], 3),
            "all_seconds": [round(r["seconds"], 3) for r in runs],
            "lines_per_second": round(ds.lines / best["seconds"]),
            "peak_mb": round(max(r["peak_mb"] for r in runs), 1),
            "startup_mb": round(best["startup_mb"], 1),
            "requests": best["requests"],
            "cost_total": round(best["cost_total"], 4),
        }
    finally:
        if a.keep:
            print(f"模擬紀錄保留在：{tmp}", file=sys.stderr)
        else:
            shutil.rmtree(tmp, ignore_errors=True)

    if a.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        print(f"資料：{result['lines']:,} 行、{result['files']} 個檔、{result['megabytes']} MB")
        print(
            f"耗時：最佳 {result['best_seconds']} 秒（{result['all_seconds']}），每秒 {result['lines_per_second']:,} 行"
        )
        print(f"峰值記憶體：{result['peak_mb']} MB（Python 啟動時 {result['startup_mb']} MB）")
        print(f"結果：{result['requests']:,} 次請求，金額 {result['cost_total']}")
    failed = (a.max_seconds is not None and result["best_seconds"] > a.max_seconds) or (
        a.max_mb is not None and result["peak_mb"] > a.max_mb
    )
    if failed:
        print(f"超過門檻：--max-seconds {a.max_seconds}、--max-mb {a.max_mb}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
