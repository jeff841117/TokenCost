"""TokenCost 正確性壓測：用獨立帳本核對大量請求的金額，並測試同時執行與長時間監控。

和 ``bench.py``（量速度）不同，這裡核對的是「算得對不對、撐不撐得住」：

1. ``ledger``：產生五種格式的紀錄（含壓縮檔、重複行、分叉複製、各種計價方案、調價前後、長上下文），
   產生時就用整數運算另外記帳——記帳的程式不引用 tokencost。再逐組比對 token 數與金額，並量整個行程樹的記憶體
2. ``concurrent``：紀錄持續寫入時，多個 tokencost 同時執行；不能有錯誤，不能殘留暫存檔，寫完後金額要和帳本一致
3. ``watch``：紀錄持續寫入時長時間執行 ``watch``，比較前後的記憶體

用法（需要 ``pip install -e ".[dev]"``）：

    python benchmarks/stress.py                                  # 小規模，約半分鐘
    python benchmarks/stress.py ledger --requests 1000000 --max-mb 2048
    python benchmarks/stress.py concurrent --seconds 60
    python benchmarks/stress.py watch --seconds 600 --max-growth 10

模擬紀錄寫在系統暫存資料夾（``--dir`` 可以改），跑完自動刪除。沒有達到標準時結束代碼為 1。
"""

from __future__ import annotations

import argparse
import importlib
import importlib.util
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections import defaultdict
from collections.abc import Callable, Iterable
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime
from fractions import Fraction
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
START = 1_795_000_000  # 2026-11-18
END = 1_800_200_000  # 2027-01-17，跨過 2027-01-01 的調價
CHANGE_AT = 1_798_761_600  # 2027-01-01T00:00:00Z
THRESHOLD = 200_000
FIELDS = ("input", "output", "reasoning", "cache_write_5m", "cache_write_1h", "cache_read")
FILLER = "這是一段工具輸出 lorem ipsum dolor sit amet " * 40

# 每百萬 token 的價格：(輸入, 輸出, 推理, 快取寫入 5m, 快取寫入 1h, 快取讀取)
SMALL = (3, 15, 12, 4, 6, 1)
LARGE = (5, 25, 25, 7, 10, 2)
LARGE_LONG = (10, 40, 40, 13, 20, 3)
LARGE_2027 = (4, 20, 20, 5, 8, 1)
TIERS = {"fast": Fraction(2), "batch": Fraction(1, 2), "us": Fraction(11, 10), "priority": Fraction(2)}
FLEX = (Fraction(1, 2),) * 5 + (Fraction(1),)  # 快取讀取不打折

RATES = f"""\
replace_defaults = true
long_context_threshold = {THRESHOLD}

[models."s-small"]
input = {SMALL[0]}
output = {SMALL[1]}
reasoning = {SMALL[2]}
cache_write_5m = {SMALL[3]}
cache_write_1h = {SMALL[4]}
cache_read = {SMALL[5]}
service_tiers = {{ fast = 2, batch = 0.5, us = 1.1, priority = 2, flex = {{ default = 0.5, cache_read = 1 }} }}

[models."s-large"]
input = {LARGE[0]}
output = {LARGE[1]}
cache_write_5m = {LARGE[3]}
cache_write_1h = {LARGE[4]}
cache_read = {LARGE[5]}
service_tiers = {{ fast = 2, batch = 0.5, us = 1.1, priority = 2, flex = {{ default = 0.5, cache_read = 1 }} }}

[models."s-large".long_context]
input = {LARGE_LONG[0]}
output = {LARGE_LONG[1]}
cache_write_5m = {LARGE_LONG[3]}
cache_write_1h = {LARGE_LONG[4]}
cache_read = {LARGE_LONG[5]}

[[models."s-large".price_changes]]
effective_from = 2027-01-01
input = {LARGE_2027[0]}
output = {LARGE_2027[1]}
cache_write_5m = {LARGE_2027[3]}
cache_write_1h = {LARGE_2027[4]}
cache_read = {LARGE_2027[5]}
long_context = "same"
"""


# ---------------------------------------------------------------- 獨立帳本


@dataclass
class Request:
    n: int
    model: str
    ts: int
    tier: str
    tokens: tuple[int, int, int, int, int, int]  # 輸出已含推理

    @property
    def iso(self) -> str:
        return datetime.fromtimestamp(self.ts, UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def cost_of(r: Request) -> Fraction:
    """用分數精確計算一次請求的金額（單位：百萬分之一元）。"""
    inp, out, reasoning, w5, w1, read = r.tokens
    if r.model == "s-small":
        prices = SMALL
    elif r.ts >= CHANGE_AT:
        prices = LARGE_2027
    else:
        prices = LARGE_LONG if inp + w5 + w1 + read > THRESHOLD else LARGE
    parts = [n * p for n, p in zip((inp, out - reasoning, reasoning, w5, w1, read), prices, strict=True)]
    total = Fraction(0)
    for i, part in enumerate(parts):
        factor = Fraction(1)
        for name in r.tier.split("+"):
            if name == "flex":
                factor *= FLEX[i]
            elif name != "standard":
                factor *= TIERS[name]
        total += part * factor
    return total


Key = tuple[str, str, str, str]  # 日期（UTC）, 來源, 模型, 方案


class Ledger:
    def __init__(self) -> None:
        self.rows: dict[Key, list[Any]] = {}

    def add(self, source: str, r: Request) -> None:
        row = self.rows.setdefault((r.iso[:10], source, r.model, r.tier), [0, [0] * 6, Fraction(0)])
        row[0] += 1
        row[1] = [a + b for a, b in zip(row[1], r.tokens, strict=True)]
        row[2] += cost_of(r)

    def merge(self, other: Ledger) -> None:
        for key, (n, tokens, cost) in other.rows.items():
            row = self.rows.setdefault(key, [0, [0] * 6, Fraction(0)])
            row[0] += n
            row[1] = [a + b for a, b in zip(row[1], tokens, strict=True)]
            row[2] += cost

    @property
    def requests(self) -> int:
        return sum(row[0] for row in self.rows.values())


# ---------------------------------------------------------------- 產生紀錄


class Maker:
    def __init__(self, seed: int, first: int) -> None:
        self.rng = random.Random(seed)
        self.n = first

    def request(
        self, tiers: tuple[str, ...] = ("standard",), long_write: bool = True, now: int | None = None
    ) -> Request:
        rng = self.rng
        self.n += 1
        out = rng.randint(1, 4000)
        read = rng.choice((0, rng.randint(1, 60_000), rng.randint(100_000, 400_000)))
        return Request(
            self.n,
            rng.choice(("s-small", "s-large")),
            now or rng.randint(START, END),
            tiers[0] if rng.random() < 0.8 else rng.choice(tiers),
            (
                rng.randint(1, 20_000),
                out,
                rng.randint(0, out) if rng.random() < 0.5 else 0,
                rng.choice((0, rng.randint(1, 30_000))),
                rng.choice((0, rng.randint(1, 30_000))) if long_write else 0,
                read,
            ),
        )

    def filler(self) -> str:
        return FILLER[: self.rng.randint(100, 1200)]


def dumps(obj: object) -> str:
    return json.dumps(obj, ensure_ascii=False)


ANTHROPIC_TIERS = ("standard", "fast", "batch", "us", "fast+us", "batch+us")


def anthropic_usage(r: Request, output: int | None = None) -> dict[str, Any]:
    inp, out, reasoning, w5, w1, read = r.tokens
    names = r.tier.split("+")
    shown = out if output is None else output
    return {
        "input_tokens": inp,
        "output_tokens": shown,
        "output_tokens_details": {"thinking_tokens": min(reasoning, shown)},
        "cache_read_input_tokens": read,
        "cache_creation_input_tokens": w5 + w1,
        "cache_creation": {"ephemeral_5m_input_tokens": w5, "ephemeral_1h_input_tokens": w1},
        "service_tier": "batch" if "batch" in names else "standard",
        "speed": "fast" if "fast" in names else "standard",
        "inference_geo": "us" if "us" in names else "global",
    }


def claude_lines(m: Maker, count: int, ledger: Ledger, now: int | None = None) -> list[str]:
    lines = []
    for _ in range(count):
        r = m.request(ANTHROPIC_TIERS, now=now)
        ledger.add("claude", r)
        lines.append(dumps({"type": "user", "uuid": f"u{r.n}", "message": {"content": m.filler()}}))
        # 同一個回應寫好幾行，串流途中的輸出比較少
        for output in (*sorted(m.rng.randint(0, r.tokens[1]) for _ in range(m.rng.randint(0, 2))), None):
            lines.append(
                dumps(
                    {
                        "type": "assistant",
                        "timestamp": r.iso,
                        "cwd": f"/work/p{m.rng.randint(1, 5)}" if output is None else "/work/p1",
                        "sessionId": f"s{r.n % 7}",
                        "requestId": f"req_{r.n}",
                        "message": {"id": f"msg_{r.n}", "model": r.model, "usage": anthropic_usage(r, output)},
                    }
                )
            )
    return lines


def codex_line(ts: str, kind: str, payload: dict[str, Any]) -> str:
    return dumps({"timestamp": ts, "type": kind, "payload": payload})


class CodexFile:
    """一個 Codex session。modern：每次請求另有 token_usage_record，壓縮請求只出現在那裡。"""

    def __init__(self, m: Maker, session: str, modern: bool, parent: str | None = None) -> None:
        self.m, self.session, self.modern, self.model = m, session, modern, ""
        self.total: dict[str, int] = defaultdict(int)
        meta = {"id": session, "cwd": "/work/codex", **({"forked_from_id": parent} if parent else {})}
        self.lines = [codex_line("2026-11-18T00:00:00Z", "session_meta", meta)]
        self.history: list[tuple[str, dict[str, Any]]] = []

    def request(self, ledger: Ledger, now: int | None = None) -> None:
        r = self.m.request(long_write=False, now=now)
        ledger.add("codex", r)
        inp, out, reasoning, w5, _, read = r.tokens
        usage = {
            "input_tokens": inp + w5 + read,
            "cached_input_tokens": read,
            "cache_write_input_tokens": w5,
            "output_tokens": out,
            "reasoning_output_tokens": reasoning,
            "total_tokens": inp + w5 + read + out,
        }
        if r.model != self.model:
            self.model = r.model
            self.lines.append(codex_line(r.iso, "turn_context", {"cwd": "/work/codex", "model": r.model}))
            self.history.append(("turn_context", {"cwd": "/work/codex", "model": r.model}))
        self.lines.append(codex_line(r.iso, "response_item", {"type": "message", "text": self.m.filler()}))
        if self.modern:
            record = {"response_id": f"resp_{r.n}", "model": r.model, "usage": usage}
            self.lines.append(codex_line(r.iso, "token_usage_record", record))
            self.history.append(("token_usage_record", record))
            if self.m.rng.random() < 0.05:
                return  # 壓縮脈絡的請求沒有 token_count 事件
        for k, v in usage.items():
            self.total[k] += v
        info = {"last_token_usage": usage, "total_token_usage": dict(self.total)}
        event: dict[str, Any] = {"type": "token_count", "info": info}
        self.lines += [codex_line(r.iso, "event_msg", event)] * (2 if self.m.rng.random() < 0.3 else 1)
        self.history.append(("event_msg", event))

    def fork(self, session: str) -> CodexFile:
        """分叉：複製全部歷史，時間改成分叉當下（比原本晚）。"""
        child = CodexFile(self.m, session, self.modern, self.session)
        child.model = self.model
        child.total = defaultdict(int, self.total)
        when = datetime.fromtimestamp(END + 1000, UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        child.lines += [codex_line(when, kind, payload) for kind, payload in self.history]
        child.history = list(self.history)
        return child


def gemini_lines(m: Maker, count: int, ledger: Ledger, session: str) -> list[str]:
    head = {"sessionId": session, "projectHash": "abc", "startTime": "2026-11-18T00:00:00Z", "kind": "main"}
    lines = [dumps(head)]
    for _ in range(count):
        r = m.request(long_write=False)
        inp, out, reasoning, _, _, read = r.tokens
        r.tokens = (inp, out, reasoning, 0, 0, read)
        ledger.add("gemini", r)
        tool = min(inp, 7)
        tokens = {
            "input": inp + read - tool,
            "tool": tool,
            "cached": read,
            "output": out - reasoning,
            "thoughts": reasoning,
        }
        line = {"id": f"g{r.n}", "timestamp": r.iso, "type": "gemini", "content": m.filler(), "model": r.model}
        lines.append(dumps({**line, "tokens": tokens}))
    return lines


def api_lines(m: Maker, count: int, ledger: Ledger) -> list[str]:
    lines = []
    for _ in range(count):
        kind = m.rng.randrange(4)
        if kind == 0:  # Anthropic
            r = m.request(ANTHROPIC_TIERS)
            body: dict[str, Any] = {"id": f"msg_api_{r.n}", "model": r.model, "usage": anthropic_usage(r)}
            line = dumps({"timestamp": r.iso, "response": body})
        elif kind == 1:  # OpenAI Responses
            r = m.request(("standard", "flex", "priority"))
            inp, out, reasoning, w5, w1, read = r.tokens
            usage: dict[str, Any] = {
                "input_tokens": inp + w5 + w1 + read,
                "input_tokens_details": {
                    "cached_tokens": read,
                    "cache_write_tokens": w5 + w1,
                    "cache_write_tokens_details": {"ttl_12h_tokens": w1},
                },
                "output_tokens": out,
                "output_tokens_details": {"reasoning_tokens": reasoning},
            }
            tier = "default" if r.tier == "standard" else r.tier
            line = dumps({"id": f"r_{r.n}", "created_at": r.ts, "model": r.model, "service_tier": tier, "usage": usage})
        elif kind == 2:  # OpenAI 批次結果
            r = m.request(("batch",), long_write=False)
            inp, out, reasoning, w5, _, read = r.tokens
            usage = {
                "prompt_tokens": inp + w5 + read,
                "prompt_tokens_details": {"cached_tokens": read, "cache_write_tokens": w5},
                "completion_tokens": out,
                "completion_tokens_details": {"reasoning_tokens": reasoning},
            }
            body = {"id": f"c_{r.n}", "created": r.ts, "model": r.model, "usage": usage}
            line = dumps({"custom_id": str(r.n), "response": {"status_code": 200, "body": body}})
        else:  # DeepSeek
            r = m.request(long_write=False)
            inp, out, reasoning, w5, _, read = r.tokens
            r.tokens = (inp + w5, out, reasoning, 0, 0, read)
            usage = {
                "prompt_cache_hit_tokens": read,
                "prompt_cache_miss_tokens": inp + w5,
                "completion_tokens": out,
                "completion_tokens_details": {"reasoning_tokens": reasoning},
            }
            line = dumps({"id": f"d_{r.n}", "created": r.ts, "model": r.model, "usage": usage})
        ledger.add("api", r)
        lines += [line] * (2 if m.rng.random() < 0.05 else 1)  # 同一個回應記了兩次
    return lines


def csv_lines(m: Maker, count: int, ledger: Ledger) -> list[str]:
    names = "timestamp,model,input_tokens,output_tokens,reasoning_tokens,cache_write_tokens,cache_write_1h_tokens"
    lines = [names + ",cache_read_tokens,service_tier"]
    for _ in range(count):
        r = m.request(("standard", "batch", "flex", "priority"))
        ledger.add("csv", r)
        lines.append(",".join([r.iso, r.model, *map(str, r.tokens), r.tier]))
    return lines


def save(path: Path, lines: Iterable[str], compress: bool) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = ("\n".join(lines) + "\n").encode("utf-8")
    if compress:
        zstandard: Any = importlib.import_module("zstandard")
        path = path.with_name(path.name + ".zst")
        path.write_bytes(zstandard.ZstdCompressor(level=3).compress(data))
    else:
        path.write_bytes(data)
    return len(data)


def generate_part(root: str, part: int, requests: int, compress: bool) -> tuple[Ledger, int]:
    """一個行程產生一組檔案：每種格式一份，另加分叉與續接的副本。"""
    ledger = Ledger()
    m = Maker(part, part * 10_000_000)
    folder = Path(root)
    size = 0

    lines = claude_lines(m, requests * 40 // 100, ledger)
    size += save(folder / "claude" / f"s{part}.jsonl", lines, False)
    size += save(folder / "claude" / f"s{part}-resumed.jsonl", lines[: len(lines) // 10], False)  # 續接時複製的歷史

    codex = CodexFile(m, f"c{part}", modern=part % 2 == 0)
    first = requests * 25 // 100
    for _ in range(first // 10):
        codex.request(ledger)
    child = codex.fork(f"c{part}-fork")
    for _ in range(first - first // 10):
        codex.request(ledger)
    for _ in range(requests * 10 // 100):
        child.request(ledger)
    size += save(folder / "codex" / f"rollout-{part}.jsonl", codex.lines, compress)
    size += save(folder / "codex" / f"rollout-{part}-fork.jsonl", child.lines, compress and part % 3 == 0)

    size += save(folder / "gemini" / f"g{part}.jsonl", gemini_lines(m, requests * 5 // 100, ledger, f"g{part}"), False)
    size += save(
        folder / "api" / f"a{part}.jsonl", api_lines(m, requests * 15 // 100, ledger), compress and part % 2 == 1
    )
    size += save(folder / "csv" / f"u{part}.csv", csv_lines(m, requests * 5 // 100, ledger), False)
    return ledger, size


def generate(root: Path, requests: int, parts: int, jobs: int) -> tuple[Ledger, int]:
    compress = importlib.util.find_spec("zstandard") is not None
    if not compress:
        print("  沒有安裝 zstandard，這次不含壓縮檔")
    ledger, size = Ledger(), 0
    with ProcessPoolExecutor(jobs) as ex:
        futures = [ex.submit(generate_part, str(root), i, requests // parts, compress) for i in range(parts)]
        for f in futures:
            part, n = f.result()
            ledger.merge(part)
            size += n
    return ledger, size


# ---------------------------------------------------------------- 執行與比對


@dataclass
class Outcome:
    code: int
    out: str
    err: str
    seconds: float
    peak: int  # 整個行程樹的峰值（位元組）


@dataclass
class Checks:
    failed: list[str] = field(default_factory=list)

    def check(self, ok: bool, what: str) -> None:
        print(f"  {'通過' if ok else '未過'}  {what}")
        if not ok:
            self.failed.append(what)


def environment(work: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("TOKENCOST_")}
    path = os.pathsep.join(p for p in (str(ROOT), env.get("PYTHONPATH", "")) if p)
    home = work / "home"
    home.mkdir(exist_ok=True)
    return {
        **env,
        "PYTHONPATH": path,
        "PYTHONUTF8": "1",
        "TOKENCOST_CACHE_DIR": str(work / "cache"),
        "HOME": str(home),
        "USERPROFILE": str(home),
    }


def tree_memory(psutil: Any, pid: int) -> int:
    """行程與所有子行程的記憶體合計。共用的部分會重複計算，所以是偏高的估計。"""
    total = 0
    try:
        parent = psutil.Process(pid)
        members = [parent, *parent.children(recursive=True)]
    except psutil.Error:
        return 0
    for p in members:
        try:
            total += p.memory_info().rss
        except psutil.Error:
            continue
    return total


def tokencost(work: Path, *args: str) -> Outcome:
    psutil: Any = importlib.import_module("psutil")
    command = [sys.executable, "-m", "tokencost", *args]
    started = time.perf_counter()
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        proc = subprocess.Popen(command, stdout=out, stderr=err, env=environment(work), cwd=work)
        peak = 0
        while proc.poll() is None:
            peak = max(peak, tree_memory(psutil, proc.pid))
            time.sleep(0.03)
        seconds = time.perf_counter() - started
        out.seek(0)
        err.seek(0)
        return Outcome(proc.returncode, out.read().decode("utf-8"), err.read().decode("utf-8"), seconds, peak)


def compare(ledger: Ledger, data: dict[str, Any]) -> list[str]:
    """逐組比對請求數、六種 token 與金額。金額輸出到小數第 6 位，差距不能超過最後一位。"""
    problems = []
    got = {(r["date"], r["source"], r["model"], r["tier"]): r for r in data["rows"]}
    for key in sorted(ledger.rows.keys() | got.keys()):
        want, row = ledger.rows.get(key), got.get(key)
        if want is None or row is None:
            problems.append(f"{key}：{'多出' if want is None else '缺少'}這一組")
            continue
        requests, tokens, cost = want
        if row["requests"] != requests:
            problems.append(f"{key}：請求數 {row['requests']}，帳本 {requests}")
        for name, n in zip(FIELDS, tokens, strict=True):
            if row[f"{name}_tokens"] != n:
                problems.append(f"{key}：{name} {row[f'{name}_tokens']}，帳本 {n}")
        if abs(Fraction(str(row["cost_total"])) - cost / 1_000_000) > Fraction(1, 1_000_000):
            problems.append(f"{key}：金額 {row['cost_total']}，帳本 {float(cost / 1_000_000):.6f}")
    total = sum((row[2] for row in ledger.rows.values()), Fraction(0)) / 1_000_000
    if abs(Fraction(str(data["total"]["cost_total"])) - total) > Fraction(1, 1_000_000):
        problems.append(f"總金額 {data['total']['cost_total']}，帳本 {float(total):.6f}")
    return problems


REPORT = ("--by", "date,source,model,tier", "--utc-offset", "+0", "--format", "json", "--rates", "rates.toml")


def check_report(checks: Checks, name: str, ledger: Ledger, run: Outcome, max_mb: float | None) -> None:
    mb = run.peak / 2**20
    print(f"  {name}：{run.seconds:.1f} 秒，行程樹峰值記憶體 {mb:,.0f} MB")
    checks.check(run.code == 0, f"{name}：正常結束{'' if run.code == 0 else f'（代碼 {run.code}：{run.err[-500:]}）'}")
    if run.code != 0:
        return
    data = json.loads(run.out)
    scan = data["scan"]
    problems = compare(ledger, data)
    checks.check(not problems, f"{name}：{len(ledger.rows):,} 組的 token 數與金額和獨立帳本一致")
    for p in problems[:10]:
        print(f"        {p}")
    clean = not (scan["bad_lines"] or scan["file_errors"] or scan["unrecognized_files"] or data["unknown_tiers"])
    checks.check(clean, f"{name}：沒有壞行、讀取錯誤或認不出的檔案")
    if max_mb is not None:
        checks.check(mb < max_mb, f"{name}：峰值記憶體低於 {max_mb:,.0f} MB")


def run_ledger(args: argparse.Namespace, work: Path, checks: Checks) -> None:
    logs = work / "logs"
    started = time.perf_counter()
    ledger, size = generate(logs, args.requests, args.parts, args.jobs)
    files = [p for p in logs.rglob("*") if p.is_file()]
    disk = sum(p.stat().st_size for p in files)
    print(
        f"  產生 {ledger.requests:,} 次請求、{len(files):,} 個檔案，內容 {size / 2**20:,.0f} MB"
        f"（磁碟上 {disk / 2**20:,.0f} MB，{sum(p.suffix == '.zst' for p in files)} 個壓縮檔），"
        f"{time.perf_counter() - started:.0f} 秒"
    )
    for name, extra in (
        ("不用快取", ("--no-cache",)),
        ("建立快取", ()),
        ("沿用快取", ()),
    ):
        run = tokencost(work, "report", "--input", str(logs), *REPORT, *extra)
        check_report(checks, name, ledger, run, args.max_mb)


class Writer(threading.Thread):
    """持續把新的請求附加到幾個紀錄檔後面，一次寫半行，模擬正在使用中的工具。"""

    def __init__(self, folder: Path, now: Callable[[], int] | None = None, pause: float = 0.01) -> None:
        super().__init__(daemon=True)
        self.folder, self.now, self.pause = folder, now, pause
        self.ledger, self.stop = Ledger(), threading.Event()
        self.maker = Maker(991, 900_000_000)

    def run(self) -> None:
        self.folder.mkdir(parents=True, exist_ok=True)
        i = 0
        while not self.stop.is_set():
            i += 1
            lines = claude_lines(self.maker, 2, self.ledger, self.now() if self.now else None)
            data = ("\n".join(lines) + "\n").encode("utf-8")
            with open(self.folder / f"live{i % 5}.jsonl", "ab", buffering=0) as fh:
                fh.write(data[: len(data) // 2])
                time.sleep(self.pause)
                fh.write(data[len(data) // 2 :])


def leftovers(work: Path) -> list[str]:
    return [p.name for p in work.rglob("*.tmp")]


def run_concurrent(args: argparse.Namespace, work: Path, checks: Checks) -> None:
    logs = work / "logs"
    ledger, _ = generate(logs, args.live_requests, 10, args.jobs)
    writer = Writer(logs / "live")
    writer.start()
    deadline = time.monotonic() + args.seconds
    failures: list[str] = []
    runs = [0] * args.processes

    def worker(i: int) -> None:
        target = work / f"out{i % 2}.json"  # 兩兩寫同一個輸出檔
        while time.monotonic() < deadline:
            r = tokencost(work, "report", "--input", str(logs), *REPORT, "-o", str(target), "--jobs", "2")
            runs[i] += 1
            if r.code != 0 or "內部錯誤" in r.err or "Traceback" in r.err:
                failures.append(f"代碼 {r.code}：{r.err[-400:]}")
                continue
            try:
                json.loads(target.read_text(encoding="utf-8"))
            except PermissionError:
                continue  # Windows：另一個行程正在換檔
            except ValueError as e:
                failures.append(f"輸出檔不完整：{e}")

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(args.processes)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    writer.stop.set()
    writer.join()
    ledger.merge(writer.ledger)
    print(f"  {args.processes} 個行程共執行 {sum(runs)} 次，期間另外寫入 {writer.ledger.requests:,} 次請求")
    checks.check(min(runs) >= 2 and not failures, f"同時執行沒有錯誤{'' if not failures else f'：{failures[:3]}'}")
    checks.check(not leftovers(work), f"沒有殘留暫存檔{''.join(f' {n}' for n in leftovers(work)[:5])}")
    check_report(checks, "寫入停止後", ledger, tokencost(work, "report", "--input", str(logs), *REPORT), None)


def run_watch(args: argparse.Namespace, work: Path, checks: Checks) -> None:
    psutil: Any = importlib.import_module("psutil")
    logs = work / "logs"
    generate(logs, args.live_requests, 10, args.jobs)
    writer = Writer(logs / "live", now=lambda: int(time.time()), pause=0.2)
    writer.start()
    command = [sys.executable, "-m", "tokencost", "watch", str(logs), "--interval", "1s", "--budget", "1000000"]
    out_path = work / "watch.txt"
    samples: list[int] = []
    with open(out_path, "wb") as out:
        proc = subprocess.Popen(
            [*command, "--rates", "rates.toml", "--no-color"], stdout=out, stderr=out, env=environment(work), cwd=work
        )
        deadline = time.monotonic() + args.seconds
        while time.monotonic() < deadline and proc.poll() is None:
            time.sleep(1)
            samples.append(tree_memory(psutil, proc.pid))
        alive = proc.poll() is None
        for child in psutil.Process(proc.pid).children(recursive=True) if alive else []:
            child.kill()
        proc.kill()
        proc.wait()
    writer.stop.set()
    writer.join()
    text = out_path.read_text(encoding="utf-8", errors="replace")
    updates = text.count("依模型：")
    checks.check(alive and "Traceback" not in text, "watch 全程正常執行" + ("" if alive else f"：{text[-400:]}"))
    if not alive or len(samples) < 20:
        checks.check(False, "時間太短，無法比較記憶體")
        return
    tenth = len(samples) // 10
    early = sorted(samples[tenth : tenth * 3])  # 前 10% 還在暖機，不算
    late = sorted(samples[-tenth * 2 :])
    before, after = early[len(early) // 2], late[len(late) // 2]
    growth = (after - before) / before * 100
    print(
        f"  執行 {args.seconds:.0f} 秒、更新 {updates} 次，期間寫入 {writer.ledger.requests:,} 次請求；"
        f"記憶體 {before / 2**20:.1f} → {after / 2**20:.1f} MB（{growth:+.1f}%）"
    )
    checks.check(growth < args.max_growth, f"記憶體成長低於 {args.max_growth:g}%")


SCENARIOS: dict[str, tuple[str, Callable[[argparse.Namespace, Path, Checks], None]]] = {
    "ledger": ("和獨立帳本核對", run_ledger),
    "concurrent": ("紀錄持續寫入時同時執行", run_concurrent),
    "watch": ("長時間監控", run_watch),
}


def main() -> int:
    parser = argparse.ArgumentParser(description="TokenCost 正確性壓測")
    parser.add_argument("scenario", nargs="*", metavar="SCENARIO", help=f"{'、'.join(SCENARIOS)}（預設全部）")
    parser.add_argument("--requests", type=int, default=50_000, help="ledger 的請求數（預設 50000）")
    parser.add_argument("--parts", type=int, default=40, help="ledger 分成幾組檔案，每組 7 個（預設 40）")
    parser.add_argument("--live-requests", type=int, default=20_000, help="concurrent 與 watch 一開始就有的請求數")
    parser.add_argument("--processes", type=int, default=4, help="concurrent 同時執行幾個 tokencost（預設 4）")
    parser.add_argument("--seconds", type=float, default=30, help="concurrent 與 watch 執行多久（預設 30 秒）")
    parser.add_argument("--max-mb", type=float, default=2048, help="ledger 的行程樹記憶體上限（預設 2048 MB）")
    parser.add_argument("--max-growth", type=float, default=10, help="watch 的記憶體成長上限（預設 10%%）")
    parser.add_argument("--jobs", type=int, default=min(os.cpu_count() or 1, 10), help="產生紀錄用幾個行程")
    parser.add_argument("--dir", help="模擬紀錄放在哪個資料夾底下（預設系統暫存資料夾）")
    args = parser.parse_args()
    unknown = [s for s in args.scenario if s not in SCENARIOS]
    if unknown:
        parser.error(f"沒有這個項目：{'、'.join(unknown)}（可用：{'、'.join(SCENARIOS)}）")
    checks = Checks()
    for name in args.scenario or SCENARIOS:
        title, scenario = SCENARIOS[name]
        print(f"[{name}] {title}")
        work = Path(tempfile.mkdtemp(prefix="tokencost-stress-", dir=args.dir))
        try:
            (work / "rates.toml").write_text(RATES, encoding="utf-8")
            scenario(args, work, checks)
        finally:
            shutil.rmtree(work, ignore_errors=True)
    print("全部通過" if not checks.failed else f"{len(checks.failed)} 項未過")
    return 1 if checks.failed else 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
