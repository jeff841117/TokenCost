"""壓測腳本本身：能跑完、結果合理、不留下暫存檔、超過門檻時回報失敗。"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from tests.conftest import ROOT

sys.path.insert(0, str(ROOT / "benchmarks"))
import bench


def _leftovers() -> set[str]:
    return {p.name for p in Path(tempfile.gettempdir()).glob("tokencost-bench-*")}


def test_generate_produces_requested_lines(tmp_path: Path) -> None:
    ds = bench.generate(tmp_path, lines=2_000, files=10)
    assert 1_900 <= ds.lines <= 2_100
    assert ds.files == 10
    assert len(list((tmp_path / "claude").rglob("*.jsonl"))) == 7
    assert len(list((tmp_path / "codex").rglob("*.jsonl"))) == 3


@pytest.mark.parametrize("cache", ["off", "warm"])
def test_bench_runs_and_cleans_up(cache: str) -> None:
    before = _leftovers()
    done = subprocess.run(
        [
            sys.executable,
            str(ROOT / "benchmarks" / "bench.py"),
            "--lines",
            "3000",
            "--files",
            "6",
            "--repeat",
            "1",
            "--cache",
            cache,
            "--json",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=300,
        check=False,
        cwd=ROOT,
    )
    assert done.returncode == 0, done.stderr
    result = json.loads(done.stdout.strip().splitlines()[-1])
    assert result["requests"] > 0
    assert result["cost_total"] > 0
    assert result["peak_mb"] > 0
    assert result["cache"] == cache
    assert _leftovers() == before


def test_threshold_failure_returns_1() -> None:
    done = subprocess.run(
        [
            sys.executable,
            str(ROOT / "benchmarks" / "bench.py"),
            "--lines",
            "500",
            "--files",
            "2",
            "--repeat",
            "1",
            "--max-mb",
            "1",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=300,
        check=False,
        cwd=ROOT,
    )
    assert done.returncode == 1
    assert "超過門檻" in done.stderr
