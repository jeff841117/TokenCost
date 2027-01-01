"""整合測試：從命令列進入點跑完整流程（找檔、解析、去重、計價、輸出），含錯誤輸入。"""

from __future__ import annotations

import csv
import io
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from tests.conftest import (
    ROOT,
    SAMPLE_LOGS,
    TEST_RATES_TOML,
    Run,
    Runner,
    Writer,
    available_backends,
    claude_line,
    codex_tc,
    codex_turn,
    compress_bytes,
    gemini_message,
    gemini_meta,
)
from tokencost import __version__, cli
from tokencost import zstd as zstd_mod
from tokencost.rates import BUNDLED_NAME, user_rates_path

CLAUDE_DIR = str(SAMPLE_LOGS / "claude")
CODEX_DIR = str(SAMPLE_LOGS / "codex")


@pytest.fixture
def sample(run: Runner, sample_rates: Path) -> Runner:
    """用 examples/sample-logs 與測試費率跑 report。"""

    def _sample(*args: str) -> Run:
        command = [args[0]] if args and args[0] in cli.COMMANDS else []
        rest = args[len(command) :]
        return run(
            *command,
            "--claude-dir",
            CLAUDE_DIR,
            "--codex-dir",
            CODEX_DIR,
            "--rates",
            str(sample_rates),
            "--jobs",
            "1",
            *rest,
        )

    return _sample


# ---------------------------------------------------------------- 正常流程（標準答案是手算的）


class TestSampleLogs:
    """examples/sample-logs 的內容與手算結果：

    - msg_A（claude-opus-5-5，2026-12-01 台灣時間）：串流途中與最終各一行、續接 session 又複製一次 → 只算一次
      1,000×4 + 2,000×20 + 10,000×5 + 20,000×8 + 100,000×0.2（每百萬）= 0.274
    - msg_B（claude-sonnet-5-5，UTC 12-01 16:30 → 台灣 12-02）：輸入合計 300,500 > 20 萬，長上下文但不加價
      500×2 + 1,000×10 + 300,000×0.1 = 0.041
    - msg_C（claude-future-9）：費率表沒有 → 未定價
    - Codex 第 1 筆（gpt-6.2-sol）：input 50,000 含快取 40,000 → 10,000×2 + 1,000×10 + 40,000×0.1 = 0.034
      （下一個事件累計數字相同，是重複送出）
    - Codex 第 2 筆：輸入 250,000 > 20 萬 → 長上下文費率 50,000×4 + 2,000×15 + 200,000×0.2 = 0.27
    - session-1 最後一行寫到一半 → 壞行 1 行
    """

    def test_golden_totals_in_json(self, sample: Runner) -> None:
        r = sample("--format", "json")
        assert r.code == 0, r.err
        data = r.json()
        total = data["total"]
        assert total["cost_total"] == pytest.approx(0.274 + 0.041 + 0.034 + 0.27)
        assert (total["requests"], total["long_context_requests"], total["unpriced_requests"]) == (5, 2, 1)
        assert (total["input_tokens"], total["output_tokens"], total["cache_read_tokens"]) == (61_600, 6_100, 640_000)
        assert data["unpriced_models"] == {"claude-future-9": 1}
        scan = data["scan"]
        assert (scan["files"], scan["requests"], scan["duplicates_merged"], scan["bad_lines"]) == (3, 5, 3, 1)
        assert data["utc_offset"] == "+08:00"
        assert data["version"] == __version__

    def test_rows_split_by_taipei_date(self, sample: Runner) -> None:
        rows = sample("--format", "json", "--by", "date,model").json()["rows"]
        got = {(r["date"], r["model"]): round(r["cost_total"], 6) for r in rows}
        assert got == {
            ("2026-12-01", "claude-opus-5-5"): 0.274,
            ("2026-12-02", "claude-future-9"): 0.0,
            ("2026-12-02", "claude-sonnet-5-5"): 0.041,
            ("2026-12-02", "gpt-6.2-sol"): 0.304,
        }

    def test_default_table_and_notes(self, sample: Runner) -> None:
        r = sample()
        assert r.code == 0
        lines = r.out.splitlines()
        assert lines[0].split()[:3] == ["日期", "專案", "模型"]
        assert lines[-1].startswith("合計")
        assert "0.62*" in lines[-1]
        assert "alpha" in r.out  # 專案顯示資料夾名稱
        assert "beta" in r.out
        assert "掃描 3 個檔案（Claude Code 2、Codex 1），5 次請求（已合併 3 筆重複紀錄）" in r.err
        assert "claude-future-9（1 次）" in r.err
        assert "略過 1 行無法解析的紀錄" in r.err

    def test_utc_offset_changes_day(self, sample: Runner) -> None:
        rows = sample("--format", "json", "--by", "date", "--utc-offset", "0").json()["rows"]
        assert {r["date"]: r["requests"] for r in rows} == {"2026-12-01": 2, "2026-12-02": 3}

    @pytest.mark.parametrize("args", [("--utc-offset", "-05:00"), ("--utc-offset", "-5"), ("--utc-offset=-05:00",)])
    def test_negative_utc_offset(self, sample: Runner, args: tuple[str, ...]) -> None:
        r = sample(*args, "--format", "json", "--by", "date")
        assert {row["date"]: row["requests"] for row in r.json()["rows"]} == {"2026-11-30": 1, "2026-12-01": 4}
        assert r.json()["utc_offset"] == "-05:00"

    @pytest.mark.parametrize(
        ("args", "requests"),
        [
            (("--since", "2026-12-02"), 4),
            (("--until", "2026-12-01"), 1),
            (("--since", "2026-12-02", "--until", "2026-12-02"), 4),
            (("--project", "BETA"), 2),
            (("--model", "claude"), 3),
            (("--source", "codex"), 2),
            (("--source", "claude"), 3),
            (("--since", "2030-01-01"), 0),
        ],
    )
    def test_filters(self, sample: Runner, args: tuple[str, ...], requests: int) -> None:
        r = sample("--format", "json", *args)
        assert r.code == 0
        assert r.json()["total"]["requests"] == requests

    def test_sort_and_limit(self, sample: Runner) -> None:
        data = sample("--format", "json", "--by", "model", "--sort", "cost", "--limit", "2").json()
        assert [row["model"] for row in data["rows"]] == ["gpt-6.2-sol", "claude-opus-5-5"]
        assert data["omitted_rows"] == 2
        assert data["total"]["requests"] == 5

    def test_month_source_grouping_table(self, sample: Runner) -> None:
        r = sample("--by", "month,source")
        assert "2026-12  claude" in r.out
        assert "2026-12  codex" in r.out

    def test_quiet_suppresses_notes(self, sample: Runner) -> None:
        r = sample("-q")
        assert r.code == 0
        assert r.err == ""

    def test_empty_range_still_succeeds(self, sample: Runner) -> None:
        r = sample("--since", "2030-01-01")
        assert r.code == 0
        assert "沒有任何用量" in r.out


class TestOutputs:
    def test_csv_to_stdout(self, sample: Runner) -> None:
        r = sample("--format", "csv", "--by", "model", "-q")
        assert r.code == 0
        assert not r.out.startswith("﻿")  # 印在畫面上的 CSV 不加 BOM
        rows = list(csv.DictReader(io.StringIO(r.out)))
        assert {row["model"] for row in rows} == {
            "claude-opus-5-5",
            "claude-sonnet-5-5",
            "claude-future-9",
            "gpt-6.2-sol",
        }

    def test_csv_file_has_bom_for_excel(self, sample: Runner, tmp_path: Path) -> None:
        target = tmp_path / "out.csv"
        r = sample("--format", "csv", "--output", str(target))
        assert r.code == 0
        assert r.out == ""
        raw = target.read_bytes()
        assert raw.startswith(b"\xef\xbb\xbf")
        rows = list(csv.DictReader(io.StringIO(raw.decode("utf-8-sig"))))
        assert sum(int(row["requests"]) for row in rows) == 5
        assert f"已寫入：{target}" in r.err

    def test_json_file(self, sample: Runner, tmp_path: Path) -> None:
        target = tmp_path / "out.json"
        assert sample("--format", "json", "-o", str(target)).code == 0
        assert json.loads(target.read_text(encoding="utf-8"))["total"]["requests"] == 5

    def test_table_file(self, sample: Runner, tmp_path: Path) -> None:
        target = tmp_path / "out.txt"
        assert sample("-o", str(target), "-q").code == 0
        assert target.read_text(encoding="utf-8").splitlines()[-1].startswith("合計")

    def test_extra_csv_alongside_table(self, sample: Runner, tmp_path: Path) -> None:
        target = tmp_path / "extra.csv"
        r = sample("--csv", str(target), "--by", "source")
        assert r.code == 0
        assert r.out.splitlines()[-1].startswith("合計")
        rows = list(csv.DictReader(io.StringIO(target.read_text(encoding="utf-8-sig"))))
        assert {row["source"]: row["requests"] for row in rows} == {"claude": "3", "codex": "2"}

    def test_unwritable_output_is_runtime_error(self, sample: Runner, tmp_path: Path) -> None:
        r = sample("--output", str(tmp_path / "no-such-dir" / "out.json"), "--format", "json")
        assert r.code == 1
        assert "無法寫入" in r.err
        assert "Traceback" not in r.err


# ---------------------------------------------------------------- 錯誤輸入


class TestBadInput:
    @pytest.mark.parametrize(
        ("args", "message"),
        [
            (("--since", "2026-13-01"), "不存在的日期"),
            (("--since", "12/01/2026"), "YYYY-MM-DD"),
            (("--since", "2026-12-05", "--until", "2026-12-01"), "不可以晚於"),
            (("--by", "weekday"), "只能是"),
            (("--by", "date,date"), "不可重複"),
            (("--by", ""), "只能是"),
            (("--limit", "0"), "正整數"),
            (("--jobs", "abc"), "正整數"),
            (("--utc-offset", "+25"), "-14:00 到 +14:00"),
            (("--utc-offset", "+8:75"), "分鐘"),
            (("--utc-offset", "east"), "格式"),
            (("--format", "xml"), "xml"),
            (("--sort", "random"), "random"),
            (("--no-such-option",), "no-such-option"),
        ],
    )
    def test_usage_errors_exit_2_with_message(self, sample: Runner, args: tuple[str, ...], message: str) -> None:
        r = sample(*args)
        assert r.code == 2
        assert message in r.err
        assert "錯誤" in r.err
        assert "Traceback" not in r.err

    def test_invalid_rates_file(self, run: Runner, tmp_path: Path) -> None:
        bad = tmp_path / "bad.toml"
        bad.write_text('[models."x"]\ninput = 1\n', encoding="utf-8")
        r = run("--claude-dir", CLAUDE_DIR, "--rates", str(bad))
        assert r.code == 2
        assert "缺少欄位" in r.err
        assert str(bad) in r.err

    def test_missing_rates_file(self, run: Runner, tmp_path: Path) -> None:
        r = run("--claude-dir", CLAUDE_DIR, "--rates", str(tmp_path / "nope.toml"))
        assert r.code == 2
        assert "找不到費率表" in r.err

    def test_explicit_missing_directory(self, run: Runner, tmp_path: Path) -> None:
        r = run("--claude-dir", str(tmp_path / "nope"), "--source", "claude")
        assert r.code == 2
        assert "--claude-dir 指定的資料夾不存在" in r.err

    def test_directory_that_is_a_file(self, run: Runner, tmp_path: Path) -> None:
        f = tmp_path / "file.txt"
        f.write_text("x", encoding="utf-8")
        r = run("--codex-dir", str(f), "--source", "codex")
        assert r.code == 2
        assert "不是資料夾" in r.err

    def test_no_logs_found(self, run: Runner, tmp_path: Path) -> None:
        empty = tmp_path / "empty"
        empty.mkdir()
        r = run("--claude-dir", str(empty), "--codex-dir", str(empty))
        assert r.code == 1
        assert "找不到任何紀錄檔" in r.err

    def test_default_dirs_come_from_environment(self, run: Runner, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", CLAUDE_DIR)
        monkeypatch.setenv("CODEX_HOME", CODEX_DIR)
        r = run("--format", "json", "-q")
        assert r.code == 0
        assert r.json()["scan"]["files"] == 3

    def test_internal_error_is_reported_without_traceback(
        self, sample: Runner, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def boom(*args: object, **kwargs: object) -> None:
            raise RuntimeError("意外狀況")

        monkeypatch.setattr(cli, "scan", boom)
        r = sample()
        assert r.code == 1
        assert "內部錯誤：RuntimeError: 意外狀況" in r.err
        assert "TOKENCOST_DEBUG" in r.err
        monkeypatch.setenv("TOKENCOST_DEBUG", "1")
        with pytest.raises(RuntimeError):
            cli.main(["--claude-dir", CLAUDE_DIR, "--codex-dir", CODEX_DIR])

    def test_keyboard_interrupt(self, sample: Runner, monkeypatch: pytest.MonkeyPatch) -> None:
        def stop(*args: object, **kwargs: object) -> None:
            raise KeyboardInterrupt

        monkeypatch.setattr(cli, "scan", stop)
        r = sample()
        assert r.code == 130
        assert "已中斷" in r.err


# ---------------------------------------------------------------- 說明與其他指令


class TestHelpAndCommands:
    def test_top_level_help(self, run: Runner) -> None:
        r = run("--help")
        assert r.code == 0
        for word in ("report", "html", "rates", "formats", "init-rates"):
            assert word in r.out

    def test_report_help_lists_all_options(self, run: Runner) -> None:
        r = run("report", "--help")
        assert r.code == 0
        for option in (
            "--by",
            "--sort",
            "--limit",
            "--utc-offset",
            "--since",
            "--until",
            "--project",
            "--model",
            "--source",
            "--format",
            "--output",
            "--csv",
            "--quiet",
            "--rates",
            "--claude-dir",
            "--codex-dir",
            "--gemini-dir",
            "--input",
            "--adapter",
            "--currency",
            "--exchange-rate",
            "--no-cache",
            "--jobs",
        ):
            assert option in r.out
        assert "範例" in r.out

    def test_help_after_options_shows_report_help(self, run: Runner) -> None:
        r = run("--by", "model", "-h")
        assert r.code == 0
        assert "--utc-offset" in r.out

    def test_version(self, run: Runner) -> None:
        r = run("--version")
        assert r.code == 0
        assert __version__ in r.out

    def test_rates_table(self, run: Runner) -> None:
        r = run("rates")
        assert r.code == 0
        assert BUNDLED_NAME in r.out
        assert "claude-opus-5-5" in r.out
        assert "不加價" in r.out

    def test_rates_json(self, run: Runner, rates_file: Path) -> None:
        r = run("rates", "--rates", str(rates_file), "--format", "json")
        data = r.json()
        assert data["sources"][-1] == str(rates_file)
        exact = next(m for m in data["models"] if m["pattern"] == "m-exact")
        assert exact["long_context"]["output"] == 1000.0
        other = next(m for m in data["models"] if m["pattern"] == "m-*")
        assert other["long_context"] == "same"

    def test_rates_invalid(self, run: Runner, tmp_path: Path) -> None:
        bad = tmp_path / "bad.toml"
        bad.write_text("currency = 1\n", encoding="utf-8")
        r = run("rates", "--rates", str(bad))
        assert r.code == 2
        assert "currency" in r.err

    def test_init_rates_default_location_then_used_automatically(self, run: Runner) -> None:
        target = user_rates_path()
        r = run("init-rates")
        assert r.code == 0
        assert target.is_file()
        assert "自動疊上" in r.out
        again = run("init-rates")
        assert again.code == 1
        assert "已經存在" in again.err
        target.write_text(TEST_RATES_TOML, encoding="utf-8")
        assert run("init-rates", "--force").code == 0
        assert "claude-opus-5-5" in target.read_text(encoding="utf-8")
        used = run("--claude-dir", CLAUDE_DIR, "--codex-dir", CODEX_DIR, "--format", "json", "-q").json()
        assert used["rates_sources"][-1] == str(target)

    def test_init_rates_custom_path(self, run: Runner, tmp_path: Path) -> None:
        target = tmp_path / "sub" / "my.toml"
        r = run("init-rates", str(target))
        assert r.code == 0
        assert "--rates" in r.out
        assert run("rates", "--rates", str(target)).code == 0

    def test_init_rates_onto_directory(self, run: Runner, tmp_path: Path) -> None:
        r = run("init-rates", str(tmp_path))
        assert r.code == 2
        assert "是資料夾" in r.err


# ---------------------------------------------------------------- 壓縮紀錄與平行處理的完整流程


class TestEndToEnd:
    def _codex_with_zst(self, write: Writer, tmp_path: Path) -> Path:
        tc1 = {"input_tokens": 500, "cached_input_tokens": 200, "output_tokens": 30}
        tc2 = {"input_tokens": 700, "cached_input_tokens": 500, "output_tokens": 40}
        write(  # 未壓縮的 session
            "codex/sessions/2026/11/01/rollout-a.jsonl",
            [codex_turn("m-exact"), codex_tc("2026-11-01T00:00:01Z", tc1, {"input_tokens": 500})],
        )
        plain_b = write(  # 只有壓縮版的舊 session
            "tmp/rollout-b.jsonl",
            [codex_turn("m-exact"), codex_tc("2026-11-02T00:00:01Z", tc2, {"input_tokens": 700})],
        )
        packed = compress_bytes(plain_b.read_bytes())
        if packed is None:
            pytest.skip("沒有任何可以壓縮 zstd 的方式")
        target = tmp_path / "codex" / "archived_sessions" / "rollout-b.jsonl.zst"
        target.parent.mkdir(parents=True)
        target.write_bytes(packed)
        # 同一份 session 的壓縮副本：只能算一次
        (tmp_path / "codex" / "archived_sessions" / "rollout-a.jsonl.zst").write_bytes(packed)
        return tmp_path / "codex"

    @pytest.mark.skipif(not available_backends(), reason="這台電腦沒有任何 zstd 解壓方式")
    def test_zst_logs_counted_once(self, run: Runner, write: Writer, tmp_path: Path, rates_file: Path) -> None:
        codex = self._codex_with_zst(write, tmp_path)
        r = run("--source", "codex", "--codex-dir", str(codex), "--rates", str(rates_file), "--format", "json")
        assert r.code == 0, r.err
        data = r.json()
        assert data["total"]["requests"] == 2
        assert len(data["scan"]["shadowed_copies"]) == 1
        assert "重複副本" in r.err

    def test_zst_reported_when_no_decoder(
        self, run: Runner, write: Writer, tmp_path: Path, rates_file: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        codex = tmp_path / "codex"
        (codex / "sessions").mkdir(parents=True)
        (codex / "sessions" / "rollout-z.jsonl.zst").write_bytes(b"\x28\xb5\x2f\xfd")
        monkeypatch.setenv(zstd_mod.BACKEND_ENV, "none")
        zstd_mod.reset_backend_cache()
        r = run("--source", "codex", "--codex-dir", str(codex), "--rates", str(rates_file))
        assert r.code == 0
        assert "略過 1 個壓縮紀錄" in r.err
        assert "沒有任何用量" in r.out
        # uv 與 pipx 裝的工具有自己的環境，只說 pip install 的話照做也沒有用
        for command in ('uv tool install --force "tokencost[zst] @ ', "pipx inject tokencost zstandard"):
            assert command in r.err

    def test_parallel_run_matches_serial(self, run: Runner, write: Writer, tmp_path: Path, rates_file: Path) -> None:
        for i in range(12):
            write(f"claude/projects/p{i % 3}/s{i}.jsonl", [claude_line(mid=f"m{i}", rid=f"r{i}", out=i * 1000)])
        base = ["--source", "claude", "--claude-dir", str(tmp_path / "claude"), "--rates", str(rates_file)]
        serial = run(*base, "--jobs", "1", "--format", "json", "--by", "project").json()
        parallel = run(*base, "--jobs", "3", "--format", "json", "--by", "project").json()
        assert serial["rows"] == parallel["rows"]
        assert parallel["total"]["requests"] == 12

    def test_python_dash_m_entry_point(self, sample_rates: Path) -> None:
        env = {**os.environ, "PYTHONIOENCODING": "cp950"}  # 就算系統編碼不是 UTF-8，輸出仍是 UTF-8
        done = subprocess.run(
            [
                sys.executable,
                "-m",
                "tokencost",
                "--claude-dir",
                CLAUDE_DIR,
                "--codex-dir",
                CODEX_DIR,
                "--rates",
                str(sample_rates),
                "--by",
                "project",
            ],
            cwd=ROOT,
            env=env,
            capture_output=True,
            timeout=120,
            check=False,
        )
        assert done.returncode == 0, done.stderr.decode("utf-8", "replace")
        out = done.stdout.decode("utf-8")
        assert out.splitlines()[0].startswith("專案")
        assert "掃描 3 個檔案" in done.stderr.decode("utf-8")

    @pytest.mark.parametrize(
        "command", [("report", "--input", "LOGS"), ("watch", "LOGS", "--once"), ("doctor",), ("--help",)]
    )
    def test_reader_that_stops_early_is_not_an_error(self, command: tuple[str, ...]) -> None:
        """tokencost | head：另一端先關掉時安靜結束，不顯示內部錯誤或 Python 的錯誤訊息。"""
        reader, writer = os.pipe()
        os.close(reader)
        args = [str(SAMPLE_LOGS) if a == "LOGS" else a for a in command]
        try:
            done = subprocess.run(
                [sys.executable, "-m", "tokencost", *args],
                cwd=ROOT,
                stdout=writer,
                stderr=subprocess.PIPE,
                timeout=120,
                check=False,
            )
        finally:
            os.close(writer)
        err = done.stderr.decode("utf-8")
        assert done.returncode == 1
        assert not re.search("錯誤|Errno|Exception|Traceback", err), err


# ---------------------------------------------------------------- 幣別、快取指標、多格式、HTML、快取


class TestCurrencyAndCacheMetrics:
    def test_cache_metrics_golden(self, sample: Runner) -> None:
        data = sample("--format", "json").json()
        total = data["total"]
        # 快取省下：msg_A 130,000×4 − (10,000×5 + 20,000×8 + 100,000×0.2) = 0.29；msg_B 300,000×(2−0.1) = 0.57；
        # Codex 40,000×(2−0.1) = 0.076；Codex 長上下文 200,000×(4−0.2) = 0.76（每百萬）
        assert total["cache_savings"] == pytest.approx(0.29 + 0.57 + 0.076 + 0.76)
        assert total["cache_hit_rate"] == pytest.approx(640_000 / (61_600 + 30_000 + 640_000), abs=1e-6)
        assert data["savings_rate"] == pytest.approx(1.696 / (0.619 + 1.696), abs=1e-6)
        assert total["cost_without_cache"] == pytest.approx(0.619 + 1.696)

    def test_twd_uses_default_exchange_rate(self, sample: Runner) -> None:
        data = sample("--format", "json", "--currency", "twd").json()
        assert (data["currency"], data["rates_currency"], data["exchange_rate"]) == ("TWD", "USD", 33.0)
        assert data["total"]["cost_total"] == pytest.approx(0.619 * 33)
        r = sample("--currency", "TWD")
        assert "費用(TWD)" in r.out
        assert "1 USD = 33 TWD" in r.err

    def test_exchange_rate_override(self, sample: Runner) -> None:
        data = sample("--format", "json", "--currency", "TWD", "--exchange-rate", "30").json()
        assert data["total"]["cost_total"] == pytest.approx(0.619 * 30)

    @pytest.mark.parametrize(
        ("args", "message"),
        [
            (("--currency", "USD", "--exchange-rate", "30"), "不需要 --exchange-rate"),
            (("--currency", "JPY"), "--exchange-rate"),
            (("--currency", "NT"), "三個英文字母"),
            (("--exchange-rate", "0"), "大於 0"),
            (("--exchange-rate", "abc"), "大於 0"),
        ],
    )
    def test_currency_errors(self, sample: Runner, args: tuple[str, ...], message: str) -> None:
        r = sample(*args)
        assert r.code == 2
        assert message in r.err

    def test_group_by_session_and_top_sessions(self, sample: Runner) -> None:
        data = sample("--format", "json", "--by", "session").json()
        sessions = {row["session"] for row in data["rows"]}
        assert "demo-session" in sessions
        assert data["top_sessions"][0]["cost_total"] >= data["top_sessions"][-1]["cost_total"]


class TestInputs:
    def _mixed(self, write: Writer) -> Path:
        write("in/claude/session.jsonl", [claude_line(out=1_000_000)])
        write(
            "in/proxy/api.jsonl",
            [json.dumps({"id": "r1", "created": 1764633600, "model": "m-exact", "usage": {"prompt_tokens": 100_000}})],
        )
        write(
            "in/sheet/usage.csv",
            ["timestamp,model,input_tokens,output_tokens", "2026-12-01T00:00:00Z,m-exact,100000,0"],
        )
        write("in/misc/settings.json", ['{"theme": "dark"}'])
        return Path(write("in/x.txt", ["ignored"]).parent)

    def test_auto_detect_mixed_formats(self, run: Runner, write: Writer, rates_file: Path) -> None:
        root = self._mixed(write)
        r = run("--input", str(root), "--rates", str(rates_file), "--format", "json")
        assert r.code == 0, r.err
        data = r.json()
        assert data["scan"]["files_by_source"] == {"api": 1, "claude": 1, "csv": 1}
        assert len(data["scan"]["unrecognized_files"]) == 1
        assert data["total"]["requests"] == 3
        # Claude 輸出 1,000,000 × 10（另有少量快取）；API 與 CSV 各輸入 100,000 × 1（每百萬）
        assert data["total"]["cost_total"] == pytest.approx(10 + 0.1 + 0.1, abs=1e-3)
        assert "認不出格式" in r.err
        assert data["inputs"] == [str(root)]

    def test_source_filter_with_inputs(self, run: Runner, write: Writer, rates_file: Path) -> None:
        root = self._mixed(write)
        data = run("--input", str(root), "--rates", str(rates_file), "--source", "csv", "--format", "json", "-q").json()
        assert data["total"]["requests"] == 1

    def test_forced_adapter(self, run: Runner, write: Writer, rates_file: Path) -> None:
        log = write("in/usage.log", ["timestamp,model,input_tokens", "2026-12-01,m-exact,10"])
        auto = run("--input", str(log), "--rates", str(rates_file), "--format", "json", "-q").json()
        assert auto["total"]["requests"] == 0
        forced = run("--input", str(log), "--adapter", "csv", "--rates", str(rates_file), "--format", "json", "-q")
        assert forced.json()["total"]["requests"] == 1

    @pytest.mark.parametrize(
        ("args", "code", "message"),
        [
            (("--input", "MISSING"), 2, "指定的路徑不存在"),
            (("--input", ".", "--claude-dir", "."), 2, "--input 不能和 --claude-dir 一起使用"),
            (("--adapter", "csv"), 2, "--adapter 只能在指定檔案或資料夾時使用"),
            (("--source", "api"), 1, "沒有預設資料夾"),
        ],
    )
    def test_input_errors(self, run: Runner, tmp_path: Path, args: tuple[str, ...], code: int, message: str) -> None:
        resolved = [str(tmp_path / "missing") if a == "MISSING" else (str(tmp_path) if a == "." else a) for a in args]
        r = run(*resolved)
        assert r.code == code
        assert message in r.err

    def test_gemini_dir(self, run: Runner, write: Writer, rates_file: Path, tmp_path: Path) -> None:
        msg = gemini_message(model="m-exact", tokens={"input": 100_000, "output": 0})
        write("gem/tmp/proj/chats/session-1.jsonl", [gemini_meta(), json.dumps(msg)])
        gem = str(tmp_path / "gem")
        r = run("--source", "gemini", "--gemini-dir", gem, "--rates", str(rates_file), "--format", "json", "-q")
        assert r.code == 0, r.err
        data = r.json()
        assert data["total"]["requests"] == 1
        assert data["total"]["cost_total"] == pytest.approx(0.1)


class TestHtmlCommand:
    def test_writes_report(self, sample: Runner, tmp_path: Path) -> None:
        target = tmp_path / "out" / "report.html"
        target.parent.mkdir()
        r = sample("html", "-o", str(target), "--title", "我的報表", "--top", "1")
        assert r.code == 0, r.err
        html = target.read_text(encoding="utf-8")
        assert "<title>我的報表</title>" in html
        assert "前 1 名" in html
        assert "已產生 HTML 報表" in r.err
        assert r.out == ""

    def test_default_name_in_current_folder(
        self, run: Runner, sample_rates: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        r = run("html", "--claude-dir", CLAUDE_DIR, "--codex-dir", CODEX_DIR, "--rates", str(sample_rates), "-q")
        assert r.code == 0
        assert r.err == ""
        assert (tmp_path / "tokencost-report.html").is_file()

    def test_unwritable_target(self, sample: Runner, tmp_path: Path) -> None:
        r = sample("html", "-o", str(tmp_path / "missing-dir" / "r.html"))
        assert r.code == 1
        assert "無法寫入" in r.err

    def test_currency_in_report(self, sample: Runner, tmp_path: Path) -> None:
        target = tmp_path / "twd.html"
        assert sample("html", "-o", str(target), "--currency", "TWD", "-q").code == 0
        assert "NT$20.43" in target.read_text(encoding="utf-8")

    def test_html_help(self, run: Runner) -> None:
        r = run("html", "--help")
        assert r.code == 0
        for option in ("--output", "--top", "--title", "--input", "--currency"):
            assert option in r.out


class TestOtherCommands:
    def test_formats(self, run: Runner) -> None:
        r = run("formats")
        assert r.code == 0
        for name in ("claude", "codex", "gemini", "api", "csv"):
            assert name in r.out

    def test_rates_layers_show_source(self, run: Runner, tmp_path: Path) -> None:
        extra = tmp_path / "extra.toml"
        extra.write_text(
            '[models."my-model"]\ninput = 1\noutput = 2\ncache_write = 1\ncache_read = 0.1\n', encoding="utf-8"
        )
        r = run("rates", "--rates", str(extra))
        assert r.code == 0
        line = next(line for line in r.out.splitlines() if line.startswith("my-model"))
        assert str(extra) in line
        assert "1 USD = 33 TWD" in r.out
        data = run("rates", "--rates", str(extra), "--format", "json").json()
        assert data["exchange_rates"] == {"TWD": 33.0}
        assert next(m for m in data["models"] if m["pattern"] == "my-model")["reasoning"] == 2.0


class TestCacheFlag:
    def test_second_run_reuses_cache_and_no_cache_skips_it(self, sample: Runner, tmp_path: Path) -> None:
        first = sample("--format", "json")
        assert first.json()["scan"]["cache"] == {"enabled": True, "hits": 0, "misses": 3}
        second = sample("--format", "json")
        assert second.json()["scan"]["cache"]["hits"] == 3
        assert second.json()["total"] == first.json()["total"]
        assert "快取沿用 3 個檔案" in second.err
        off = sample("--format", "json", "--no-cache")
        assert off.json()["scan"]["cache"] == {"enabled": False, "hits": 0, "misses": 0}


# ---------------------------------------------------------------- compare、audit、watch


SAMPLE_CLAUDE = str(SAMPLE_LOGS / "claude")
SAMPLE_CODEX = str(SAMPLE_LOGS / "codex")


def _resolve(args: tuple[str, ...], tmp_path: Path) -> list[str]:
    return [str(tmp_path / "missing") if a == "MISSING" else a for a in args]


class TestCompareCommand:
    def _run(self, run: Runner, sample_rates: Path, *extra: str) -> Run:
        return run("compare", SAMPLE_CLAUDE, SAMPLE_CODEX, "--rates", str(sample_rates), "--jobs", "1", *extra)

    def test_table_default(self, run: Runner, sample_rates: Path) -> None:
        r = self._run(run, sample_rates, "--label-a", "Claude", "--label-b", "Codex")
        assert r.code == 0, r.err
        assert r.out.splitlines()[0].startswith("Codex 比 Claude 便宜")
        assert "A：Claude" in r.out
        assert "A（Claude）：掃描 2 個檔案" in r.err

    def test_default_labels_from_paths(self, run: Runner, sample_rates: Path) -> None:
        r = self._run(run, sample_rates, "-q")
        assert "A：claude" in r.out
        same = run("compare", SAMPLE_CLAUDE, SAMPLE_CLAUDE, "--rates", str(sample_rates), "-q")
        assert "claude（A）" in same.out

    def test_markdown_and_json(self, run: Runner, sample_rates: Path, tmp_path: Path) -> None:
        md = tmp_path / "c.md"
        assert self._run(run, sample_rates, "--format", "markdown", "-o", str(md), "-q").code == 0
        text = md.read_text(encoding="utf-8")
        assert text.startswith("## TokenCost 比較")
        assert "| 指標 |" in text
        data = self._run(run, sample_rates, "--format", "json", "-q").json()
        assert data["a"]["totals"]["cost_total"] == pytest.approx(0.274 + 0.041)
        assert data["b"]["totals"]["cost_total"] == pytest.approx(0.034 + 0.27)
        cost = next(m for m in data["metrics"] if m["key"] == "cost_total")
        assert cost["diff"] == pytest.approx(0.304 - 0.315)

    def test_html_default_name(
        self, run: Runner, sample_rates: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        r = self._run(run, sample_rates, "--format", "html", "--title", "兩邊比較")
        assert r.code == 0, r.err
        html = (tmp_path / "tokencost-compare.html").read_text(encoding="utf-8")
        assert "<title>兩邊比較</title>" in html
        assert "已寫入：tokencost-compare.html" in r.err

    def test_currency_and_idle_gap(self, run: Runner, sample_rates: Path) -> None:
        data = self._run(run, sample_rates, "--format", "json", "-q", "--currency", "TWD", "--idle-gap", "120").json()
        assert data["currency"] == "TWD"
        assert data["a"]["totals"]["cost_total"] == pytest.approx((0.274 + 0.041) * 33)
        assert data["idle_gap_minutes"] == 120

    @pytest.mark.parametrize(
        ("args", "message"),
        [
            (("compare", "MISSING", SAMPLE_CODEX), "指定的路徑不存在"),
            (("compare", SAMPLE_CLAUDE), "PATH_B"),
            (("compare", SAMPLE_CLAUDE, SAMPLE_CODEX, "--format", "pdf"), "pdf"),
            (("compare", SAMPLE_CLAUDE, SAMPLE_CODEX, "--idle-gap", "0"), "大於 0"),
        ],
    )
    def test_errors(self, run: Runner, tmp_path: Path, args: tuple[str, ...], message: str) -> None:
        r = run(*_resolve(args, tmp_path))
        assert r.code == 2
        assert message in r.err


class TestAuditCommand:
    def _loop_logs(self, write: Writer, tmp_path: Path) -> Path:
        lines = [claude_line(mid=f"m{i}", rid=f"r{i}", ts=f"2026-12-01T01:0{i}:00Z", out=432) for i in range(4)]
        lines.append(claude_line(mid="big", rid="big", ts="2026-12-01T01:10:00Z", inp=150_000, cw5=0, cw1h=0, cr=0))
        write("audit/projects/p/s.jsonl", lines)
        write("audit/projects/p/other.jsonl", [claude_line(mid="ok", rid="ok", out=999)])
        return tmp_path / "audit"

    def test_table_and_findings(self, run: Runner, write: Writer, rates_file: Path, tmp_path: Path) -> None:
        root = self._loop_logs(write, tmp_path)
        r = run("audit", str(root), "--rates", str(rates_file))
        assert r.code == 0, r.err
        assert "疑似死循環" in r.out
        assert "Context 膨脹" in r.out
        assert "建議：" in r.out
        assert "估算浪費是上限估計" in r.err

    def test_json_thresholds_and_markdown(self, run: Runner, write: Writer, rates_file: Path, tmp_path: Path) -> None:
        root = self._loop_logs(write, tmp_path)
        data = run(
            "audit", str(root), "--rates", str(rates_file), "--format", "json", "-q", "--context-threshold", "200000"
        ).json()
        assert data["config"]["context_threshold"] == 200_000
        assert {f["kind"] for f in data["findings"]} == {"loop"}
        out = tmp_path / "a.md"
        assert (
            run("audit", str(root), "--rates", str(rates_file), "--format", "markdown", "-o", str(out), "-q").code == 0
        )
        assert out.read_text(encoding="utf-8").startswith("## TokenCost 稽核報告")

    def test_default_sources(self, run: Runner, sample_rates: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", SAMPLE_CLAUDE)
        monkeypatch.setenv("CODEX_HOME", SAMPLE_CODEX)
        r = run("audit", "--rates", str(sample_rates), "-q", "--format", "json")
        assert r.code == 0
        assert r.json()["scope"]["requests"] == 5

    @pytest.mark.parametrize(
        ("args", "message"),
        [
            (("audit", "--cache-drop", "1.5"), "0 到 1"),
            (("audit", "--context-threshold", "-1"), "正整數"),
            (("audit", "MISSING"), "指定的路徑不存在"),
        ],
    )
    def test_errors(self, run: Runner, tmp_path: Path, args: tuple[str, ...], message: str) -> None:
        r = run(*_resolve(args, tmp_path))
        assert r.code == 2
        assert message in r.err


class TestWatchCommand:
    def test_once_with_fixed_time(self, run: Runner, sample_rates: Path) -> None:
        r = run(
            "watch",
            str(SAMPLE_LOGS),
            "--once",
            "--at",
            "2026-12-02T12:00",
            "--budget",
            "1",
            "--rates",
            str(sample_rates),
        )
        assert r.code == 4, r.err  # 範例紀錄有一個沒有費率的模型和一行壞行
        assert "claude-future-9" in r.err
        assert "09:00 開始 → 14:00 重置" in r.out
        assert "預算 $1.00" in r.out
        assert "\x1b[" not in r.out  # 不是終端機就不用顏色

    def test_once_over_budget_exit_code(self, run: Runner, sample_rates: Path) -> None:
        r = run(
            "watch",
            str(SAMPLE_LOGS),
            "--once",
            "--at",
            "2026-12-02T12:00+08:00",
            "--budget",
            "0.1",
            "--rates",
            str(sample_rates),
        )
        assert r.code == 3
        assert "已超過預算" in r.out

    def test_rolling_and_idle(self, run: Runner, sample_rates: Path) -> None:
        r = run(
            "watch",
            str(SAMPLE_LOGS),
            "--once",
            "--mode",
            "rolling",
            "--window",
            "48h",
            "--at",
            "2026-12-03T00:00",
            "--rates",
            str(sample_rates),
        )
        assert "（滾動視窗）" in r.out
        assert "請求：5 次" in r.out
        idle = run("watch", str(SAMPLE_LOGS), "--once", "--at", "2026-12-10T00:00", "--rates", str(sample_rates))
        assert "目前沒有進行中的區塊" in idle.out

    def test_loop_stops_cleanly(self, run: Runner, sample_rates: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        import time

        ticks: list[float] = []

        def fake_sleep(seconds: float) -> None:
            ticks.append(seconds)
            if len(ticks) == 2:
                raise KeyboardInterrupt

        monkeypatch.setattr(time, "sleep", fake_sleep)
        r = run("watch", str(SAMPLE_LOGS), "--interval", "2s", "--at", "2026-12-02T12:00", "--rates", str(sample_rates))
        assert r.code == 0
        assert r.out.count("TokenCost watch") == 2
        assert "每 2 秒更新" in r.out
        assert "已停止監控" in r.out
        assert ticks == [2, 2]

    @pytest.mark.parametrize(
        ("args", "message"),
        [
            (("watch", "--window", "0h"), "大於 0"),
            (("watch", "--window", "30s"), "1 分鐘到 30 天"),
            (("watch", "--window", "five"), "5h、90m"),
            (("watch", "--interval", "0.5"), "至少 1 秒"),
            (("watch", "--at", "tomorrow"), "2026-12-13T18:00"),
            (("watch", "--warn", "2"), "0 到 1"),
            (("watch", "MISSING", "--once"), "指定的路徑不存在"),
        ],
    )
    def test_errors(self, run: Runner, tmp_path: Path, args: tuple[str, ...], message: str) -> None:
        r = run(*_resolve(args, tmp_path))
        assert r.code == 2
        assert message in r.err


@pytest.mark.parametrize(
    ("value", "seconds"), [("5h", 18000), ("90m", 5400), ("30s", 30), ("2.5h", 9000), ("3", 10800), (" 10M ", 600)]
)
def test_parse_duration(value: str, seconds: float) -> None:
    assert cli.parse_duration(value) == seconds


@pytest.mark.parametrize("name", ["README.md", "README.en.md"])
def test_readme_installs_this_version(name: str) -> None:
    """升版時忘了改 README，會教人裝到舊版。"""
    pinned = re.findall(r"TokenCost@v(\d+\.\d+\.\d+)", (ROOT / name).read_text(encoding="utf-8"))
    assert set(pinned) == {__version__}


def test_help_lists_new_commands(run: Runner) -> None:
    r = run("--help")
    for word in ("compare", "audit", "watch"):
        assert word in r.out
    for command in ("compare", "audit", "watch"):
        assert run(command, "--help").code == 0
