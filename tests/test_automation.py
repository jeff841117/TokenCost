"""給排程、CI 與其他程式用的功能：金額上限、通知指令、遮蔽、正式格式、健檢與快取指令。

一律從命令列進入點操作，和使用者實際打的指令相同。
"""

from __future__ import annotations

import csv
import io
import json
import re
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from tests.conftest import SAMPLE_LOGS, Runner, Writer, claude_line
from tokencost import zstd as zstd_mod
from tokencost.gate import Gate
from tokencost.rates import PRICE_FIELDS, RateTable, bundled_layer, user_rates_path
from tokencost.schemas import SCHEMA_VERSION, SCHEMAS
from tokencost.usage import Usage
from tokencost.watch import OK, OVER, WARN, Alerter, compute_status, run_alert

jsonschema = pytest.importorskip("jsonschema")

CLAUDE_DIR, CODEX_DIR = str(SAMPLE_LOGS / "claude"), str(SAMPLE_LOGS / "codex")
SAMPLES = ("--claude-dir", CLAUDE_DIR, "--codex-dir", CODEX_DIR)


@pytest.fixture
def logs(write: Writer, tmp_path: Path) -> Path:
    """兩次請求，各 100 萬輸入 token；測試費率 m-exact 在長上下文是每百萬 100 元，所以一次剛好 100。"""
    for i in (1, 2):
        line = claude_line(
            mid=f"m{i}",
            rid=f"r{i}",
            inp=1_000_000,
            out=0,
            cw5=0,
            cw1h=0,
            cr=0,
            cwd=f"C:\\work\\secret-{i}",
            session=f"chat-{i}",
        )
        write(f"side{i}/a.jsonl", [line])
    return tmp_path


def inputs(logs: Path) -> tuple[str, ...]:
    return ("--input", str(logs / "side1"), "--input", str(logs / "side2"))


def strict(schema: Any) -> Any:
    """把格式定義收緊成「不允許沒寫到的欄位」，用來抓輸出了卻忘記寫進定義的欄位。"""
    if isinstance(schema, list):
        return [strict(x) for x in schema]
    if not isinstance(schema, dict):
        return schema
    out = {k: strict(v) for k, v in schema.items()}
    if "properties" in schema and "細節欄位" not in schema.get("description", ""):
        out["additionalProperties"] = False
    return out


def check_schema(name: str, data: Any) -> None:
    validator = jsonschema.Draft202012Validator(
        strict(SCHEMAS[name]), format_checker=jsonschema.Draft202012Validator.FORMAT_CHECKER
    )
    assert [f"{list(e.path)}: {e.message}" for e in validator.iter_errors(data)] == []


# ---------------------------------------------------------------- 正式格式


@pytest.mark.parametrize("name", list(SCHEMAS))
def test_schema_command_prints_a_valid_schema(run: Runner, name: str) -> None:
    schema = run("schema", name).json()
    jsonschema.Draft202012Validator.check_schema(schema)
    assert schema["properties"]["schema_version"] == {"const": SCHEMA_VERSION}
    assert schema["properties"]["command"] == {"const": name}


@pytest.mark.parametrize("extra", [(), ("--redact",), ("--fail-over", "0.01"), ("--project", "alpha")])
def test_report_audit_and_compare_match_their_schema(run: Runner, sample_rates: Path, extra: tuple[str, ...]) -> None:
    rates = ("--rates", str(sample_rates), "--format", "json")
    by = ("--by", "date,month,project,model,source,session,tier")
    check_schema("report", run("report", *SAMPLES, *rates, *by, *extra).json())
    check_schema("audit", run("audit", CLAUDE_DIR, CODEX_DIR, *rates, *extra).json())
    check_schema("compare", run("compare", CLAUDE_DIR, CODEX_DIR, *rates, *extra).json())


def test_outputs_with_every_kind_of_problem_match_the_schema(
    run: Runner, write: Writer, rates_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(zstd_mod.BACKEND_ENV, "none")
    zstd_mod.reset_backend_cache()
    fast = json.loads(claude_line(mid="f"))
    fast["message"]["usage"]["speed"] = "fast"
    root = write("p/a.jsonl", [json.dumps(fast), claude_line(mid="n", model="nobody"), claude_line(ts="?")]).parent
    write("p/b.jsonl", ["這不是紀錄"])
    write("p/c.csv", ["timestamp,model"])
    write("p/d.jsonl.zst", ["x"])
    out = run("report", "--input", str(root), "--rates", str(rates_file), "--format", "json", "--fail-over", "1e6")
    data = out.json()
    check_schema("report", data)
    assert data["unknown_tiers"] == [{"model": "m-exact", "tier": "fast", "requests": 1}]
    assert out.code == 4
    assert data["gate"]["status"] == "incomplete"
    assert len(data["gate"]["problems"]) >= 4


@pytest.mark.parametrize("extra", [(), ("--budget", "1"), ("--mode", "rolling"), ("--at", "2020-01-01T00:00")])
def test_watch_matches_its_schema(run: Runner, logs: Path, rates_file: Path, extra: tuple[str, ...]) -> None:
    at = () if "--at" in extra else ("--at", "2026-12-01T21:00Z")
    out = run("watch", str(logs), "--once", "--format", "json", "--rates", str(rates_file), *at, *extra)
    check_schema("watch", out.json())
    assert out.code == (3 if "--budget" in extra else 0)


def test_rates_and_doctor_match_their_schema(run: Runner) -> None:
    check_schema("rates", run("rates", "--format", "json").json())
    check_schema("doctor", run("doctor", "--format", "json", *SAMPLES).json())


# ---------------------------------------------------------------- 上限


@pytest.mark.parametrize(("limit", "code", "word"), [("199.99", 3, "超過"), ("200", 0, "通過"), ("201", 0, "通過")])
def test_report_limit(run: Runner, logs: Path, rates_file: Path, limit: str, code: int, word: str) -> None:
    out = run("report", *inputs(logs), "--rates", str(rates_file), "--fail-over", limit)
    assert out.code == code
    assert f"上限檢查：{word}" in out.err


def test_limit_uses_the_requested_currency(run: Runner, logs: Path, rates_file: Path) -> None:
    args = ("report", "--input", str(logs / "side1"), "--rates", str(rates_file), "-q", "--fail-over", "150")
    assert run(*args).code == 0
    assert run(*args, "--currency", "TWD", "--exchange-rate", "30").code == 3


def test_limit_with_incomplete_data(run: Runner, logs: Path, rates_file: Path) -> None:
    bad = logs / "side1" / "b.jsonl"
    bad.write_text(claude_line(ts="壞掉的時間") + "\n", encoding="utf-8")
    args = ("report", "--input", str(logs / "side1"), "--rates", str(rates_file), "-q", "--fail-over")
    out = run(*args, "500")
    assert (out.code, "無法判定" in out.err, "1 行紀錄無法解析" in out.err) == (4, True, True)
    assert run(*args, "500", "--allow-incomplete").code == 0
    assert run(*args, "50").code == 3  # 已經超過了，資料補齊只會更多


@pytest.mark.parametrize(("limit", "code"), [("99", 3), ("100", 0)])
def test_compare_limit_is_a_percentage(run: Runner, logs: Path, rates_file: Path, limit: str, code: int) -> None:
    both = logs / "both"
    both.mkdir()
    for i in (1, 2):
        (both / f"{i}.jsonl").write_bytes((logs / f"side{i}" / "a.jsonl").read_bytes())
    out = run("compare", str(logs / "side1"), str(both), "--rates", str(rates_file), "--fail-over", limit)
    assert out.code == code  # 100 → 200，剛好多 100%
    assert run("compare", str(both), str(logs / "side1"), "--rates", str(rates_file), "--fail-over", "0").code == 0


def test_limit_ignores_floating_point_noise() -> None:
    assert Gate("cost_change_percent", 10, (0.11 - 0.1) / 0.1 * 100 + 1e-12).status == "pass"
    assert Gate("cost_total", 0.3, 0.1 + 0.2).status == "pass"
    assert Gate("cost_total", 0.3, 0.300001).status == "exceeded"


def test_empty_files_do_not_make_the_data_incomplete(run: Runner, logs: Path, rates_file: Path) -> None:
    args = ("report", "--input", str(logs / "side1"), "--rates", str(rates_file), "-q", "--fail-over", "500")
    (logs / "side1" / "rotated.jsonl").write_bytes(b"")
    assert run(*args).code == 0
    (logs / "side1" / "other.jsonl").write_bytes(b"what is this")
    assert run(*args).code == 4


def test_compare_limit_without_a_baseline_cannot_pass(run: Runner, logs: Path, rates_file: Path, write: Writer) -> None:
    free = write("free/a.jsonl", [claude_line(inp=0, out=0, cw5=0, cw1h=0, cr=0)]).parent
    args = ("compare", str(free), str(logs / "side1"), "--rates", str(rates_file), "-q", "--fail-over", "10")
    for bad in (False, True):
        if bad:
            (logs / "side1" / "other.jsonl").write_bytes(b"what is this")
        out = run(*args)
        assert out.code == 4
        assert "A 的金額是 0，算不出增減百分比" in out.err
        assert ("資料不完整" in out.err) is bad
        assert "--allow-incomplete" not in out.err  # 加了也算不出來，不要那樣建議
    assert run(*args, "--allow-incomplete").code == 4


def test_audit_limit(run: Runner, sample_rates: Path) -> None:
    args = ("audit", CLAUDE_DIR, CODEX_DIR, "--rates", str(sample_rates), "--format", "json", "-q")
    waste = run(*args).json()["waste_total"]
    assert waste > 0
    assert run(*args, "--fail-over", str(waste * 0.9)).code == 3
    assert run(*args, "--fail-over", str(waste * 1.1)).code == 4  # 範例紀錄裡有一行壞行
    assert run(*args, "--fail-over", str(waste * 1.1), "--allow-incomplete").code == 0


@pytest.mark.parametrize("value", ["-1", "nan", "inf", "x"])
def test_invalid_limits(run: Runner, value: str) -> None:
    assert run("report", f"--fail-over={value}").code == 2


# ---------------------------------------------------------------- 遮蔽


def outputs(run: Runner, logs: Path, rates: Path, tmp_path: Path, *extra: str) -> dict[str, str]:
    sides, sources = (str(logs / "side1"), str(logs / "side2")), inputs(logs)
    common = ("--rates", str(rates), *extra)
    html, cmp_html = tmp_path / "o1.html", tmp_path / "o2.html"
    found: dict[str, str] = {}
    for name, args in {
        "table": ("report", *sources, "--by", "project,session"),
        "json": ("report", *sources, "--by", "project,session", "--format", "json"),
        "csv": ("report", *sources, "--by", "project,session", "--format", "csv"),
        "html": ("html", *sources, "-o", str(html)),
        "compare": ("compare", *sides),
        "compare_json": ("compare", *sides, "--format", "json"),
        "compare_md": ("compare", *sides, "--format", "markdown"),
        "compare_html": ("compare", *sides, "--format", "html", "-o", str(cmp_html)),
        "audit": ("audit", *sides, "--format", "json"),
    }.items():
        r = run(*args, *common)
        assert r.code == 0, r.err
        found[name] = r.out + r.err.replace(str(html), "").replace(str(cmp_html), "")
    found["html_file"] = html.read_text(encoding="utf-8")
    found["compare_html_file"] = cmp_html.read_text(encoding="utf-8")
    return found


def test_redact_hides_names_everywhere(run: Runner, logs: Path, rates_file: Path, tmp_path: Path) -> None:
    (logs / "side1" / "private-notes.jsonl").write_text(claude_line(ts="?") + "\n", encoding="utf-8")
    secret = re.compile(r"secret-\d|chat-\d|private-notes|side[12]|" + re.escape(tmp_path.name))
    plain = outputs(run, logs, rates_file, tmp_path)
    assert all(secret.search(text) for name, text in plain.items() if name != "audit")  # 平常確實會出現
    hidden = outputs(run, logs, rates_file, tmp_path, "--redact")
    assert {name: secret.findall(text) for name, text in hidden.items() if secret.search(text)} == {}
    assert json.loads(hidden["json"].split("\n掃描")[0])["total"]["cost_total"] == 200


def test_redact_filters_by_the_real_project_name(run: Runner, logs: Path, rates_file: Path) -> None:
    args = ("report", *inputs(logs), "--rates", str(rates_file))
    out = run(*args, "--project", "SECRET-1", "--redact", "--format", "json", "-q").json()
    assert out["total"]["requests"] == 1
    assert out["filters"]["project"] == "(已遮蔽)"


def test_redacted_names_are_stable_only_with_a_key(
    run: Runner, logs: Path, rates_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def names() -> str:
        args = ("report", "--input", str(logs / "side1"), "--rates", str(rates_file), "--by", "project")
        return str(run(*args, "--redact", "--format", "json", "-q").json()["rows"][0]["project"])

    assert names() != names()
    monkeypatch.setenv("TOKENCOST_REDACT_KEY", "測試用")
    first = names()
    assert first == names()
    monkeypatch.setenv("TOKENCOST_REDACT_KEY", "另一把")
    assert first != names()


# ---------------------------------------------------------------- 名稱裡夾帶的公式與控制字元


def test_spreadsheet_formulas_and_escape_codes_in_names(run: Runner, write: Writer, rates_file: Path) -> None:
    evil = ['=HYPERLINK("http://x","y")', "+1", "@SUM(1)", "-2", "\x1b[2J\x07清畫面"]
    root = write("e/a.jsonl", [claude_line(mid=f"m{i}", rid=f"r{i}", cwd=c) for i, c in enumerate(evil)]).parent
    args = ("report", "--input", str(root), "--rates", str(rates_file), "--by", "project")
    rows = list(csv.reader(io.StringIO(run(*args, "--format", "csv").out)))[1:]
    assert not [r[0] for r in rows if r[0].startswith(("=", "+", "-", "@"))]
    assert "'+1" in {r[0] for r in rows}
    assert "\x1b" not in run(*args).out
    names = {r["project"] for r in run(*args, "--format", "json").json()["rows"]}
    assert "+1" in names  # JSON 保留原文
    for fmt in ("table", "markdown"):
        assert "\x1b" not in run("compare", str(root), str(root), "--rates", str(rates_file), "--format", fmt).out


# ---------------------------------------------------------------- 通知

RT = RateTable.from_dict({"models": {"m": {"input": 1, "output": 1, "cache_write": 1, "cache_read": 1}}})


def status_at(cost: float, budget: float = 10.0) -> Any:
    now = datetime(2026, 12, 1, 5, tzinfo=UTC).timestamp()
    usage = Usage(None, "claude", now - 60, "p", "m", "s", int(cost * 1e6), 0, 0, 0, 0, 0)
    return compute_status([usage], RT, mode="block", window=18000, now=now, budget=budget)


def test_alert_fires_once_per_level_and_again_after_dropping() -> None:
    sent: list[str] = []
    alert = Alerter(lambda s: sent.append(s.level))
    for cost in (1, 8.5, 9, 10.5, 12):
        alert(status_at(cost))
    assert sent == [WARN, OVER]
    for cost in (9.9, 10.1, 9.5, 11):  # 在門檻附近來回：不重複通知
        alert(status_at(cost))
    assert sent == [WARN, OVER]
    alert(status_at(1))  # 新的區塊，重新開始
    alert(status_at(8.5))
    assert sent == [WARN, OVER, WARN]


def test_alert_jumping_straight_to_over_sends_one() -> None:
    sent: list[str] = []
    alert = Alerter(lambda s: sent.append(s.level))
    assert alert(status_at(1)) is None
    alert(status_at(20))
    assert sent == [OVER]
    assert status_at(1).level == OK


def test_failed_alert_is_retried() -> None:
    results = iter(["連不上", None, None])
    alert = Alerter(lambda s: next(results))
    assert "連不上" in str(alert(status_at(11)))
    assert alert(status_at(11)) == "已執行通知指令。"
    assert alert(status_at(11)) is None


def test_on_alert_command_receives_the_status(run: Runner, logs: Path, rates_file: Path, tmp_path: Path) -> None:
    script = tmp_path / "notify.py"
    target = tmp_path / "got.json"
    script.write_text(
        "import json, os, pathlib\n"
        "data = {k: v for k, v in os.environ.items() if k.startswith('TOKENCOST_')}\n"
        f"pathlib.Path({str(target)!r}).write_text(json.dumps(data), encoding='utf-8')\n",
        encoding="utf-8",
    )
    out = run(
        "watch", str(logs), "--once", "--budget", "100", "--rates", str(rates_file), "--at", "2026-12-01T21:00Z",
        "--on-alert", f'"{sys.executable}" "{script}"',
    )  # fmt: skip
    assert out.code == 3
    assert "已執行通知指令" in out.err
    got = json.loads(target.read_text(encoding="utf-8"))
    assert got["TOKENCOST_LEVEL"] == "over"
    assert float(got["TOKENCOST_COST"]) == 200
    assert (got["TOKENCOST_BUDGET"], got["TOKENCOST_USED_PERCENT"]) == ("100.000000", "200.0")


def test_failing_and_slow_alert_commands(monkeypatch: pytest.MonkeyPatch) -> None:
    assert run_alert("exit 3", {}) == "結束代碼 3"
    monkeypatch.setattr("tokencost.watch.ALERT_TIMEOUT", 0.5)
    slow = run_alert(f'"{sys.executable}" -c "import time; time.sleep(3)"', {})
    assert slow is not None
    assert "沒有結束" in slow


@pytest.mark.parametrize("args", [("--format", "json"), ("--on-alert", "x")])
def test_watch_rejects_meaningless_combinations(run: Runner, logs: Path, args: tuple[str, ...]) -> None:
    assert run("watch", str(logs), *args).code == 2


def test_watch_keeps_running_when_the_folder_disappears(
    run: Runner, logs: Path, rates_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = logs / "side1"
    moved = logs / "gone"
    steps = iter([(folder, moved), (moved, folder)])

    def fake_sleep(_: float) -> None:
        source, target = next(steps, (None, None))
        if source is None or target is None:
            raise KeyboardInterrupt
        source.rename(target)

    monkeypatch.setattr("tokencost.watch.time.sleep", fake_sleep)
    out = run("watch", str(folder), "--rates", str(rates_file), "--no-color")
    assert out.code == 0
    assert out.out.count("這次更新讀不到紀錄") == 1
    assert "已停止監控" in out.out


# ---------------------------------------------------------------- 提醒


def test_missing_information_is_reported(run: Runner, write: Writer, rates_file: Path) -> None:
    fast = json.loads(claude_line())
    fast["message"]["usage"]["speed"] = "fast"
    boundary = json.dumps({"type": "system", "subtype": "compact_boundary", "uuid": "u1"})
    root = write("p/a.jsonl", [json.dumps(fast), boundary]).parent
    batch = {"key": "k", "response": {"modelVersion": "m-exact", "usageMetadata": {"promptTokenCount": 5}}}
    write("p/b.jsonl", [json.dumps(batch)])
    err = run("report", "--input", str(root), "--rates", str(rates_file)).err
    assert "m-exact 的 fast（1 次）" in err
    assert "1 次對話壓縮沒有留下用量" in err
    assert "1 筆批次結果沒有時間" in err


def test_old_price_list_is_reported(run: Runner, logs: Path, tmp_path: Path) -> None:
    rates = tmp_path / "old.toml"
    text = 'prices_checked = 2020-01-01\n[models."m-exact"]\ninput = 1\noutput = 1\ncache_write = 1\ncache_read = 1\n'
    rates.write_text(text, encoding="utf-8")
    err = run("report", "--input", str(logs / "side1"), "--rates", str(rates)).err
    assert "查價日期是 2020-01-01" in err
    doctor = run("doctor", "--rates", str(rates), *SAMPLES)
    assert doctor.code == 0
    assert "[注意]" in doctor.out


def full_copy(factor: float = 1, day: str = "") -> str:
    """像 2.1.0 的 init-rates 那樣，把每個模型照當時（2026-12-17）的價格寫出來；那時候還沒有查價日期。"""
    when = datetime(2026, 12, 17, tzinfo=UTC).timestamp()
    lines = [day]
    for m in bundled_layer().models:
        lines.append(f'[models."{m.pattern}"]')
        lines += [f"{name} = {getattr(m.at(when).base, name) * factor}" for name in PRICE_FIELDS]
    return "\n".join(lines)


@pytest.mark.parametrize(
    ("text", "warned"),
    [
        (full_copy(), True),
        (full_copy(day="prices_checked = 2026-12-17"), True),
        (full_copy(0.8), False),  # 自己談的合約價：八折
        (full_copy(day=f"prices_checked = {bundled_layer().prices_checked}"), False),  # 和內建同一天，沒有比較舊
    ],
    ids=["undated", "older", "contract", "same-day"],
)
def test_old_full_copy_of_the_price_list_is_reported(run: Runner, logs: Path, text: str, warned: bool) -> None:
    """以前 init-rates 產生的整份複本會蓋掉內建的調價與門檻更正；使用者通常不記得自己有這個檔案。"""
    user_rates_path().parent.mkdir(parents=True)
    user_rates_path().write_text(text, encoding="utf-8")
    err = run("report", "--input", str(logs / "side1")).err
    # 調過價的模型也要算進去：複本裡的價格和內建的任何一段相同都算
    assert (f"有 {len(bundled_layer().models)} 個模型的價格和內建價目表一樣" in err) is warned
    assert ("和內建價目表一樣" in err) is warned
    checks = run("doctor", "--format", "json", *SAMPLES).json()["checks"]
    assert [c["status"] for c in checks if c["name"] == "rates_copy"] == ["warn"] * warned
    found = sum(c["status"] == "warn" for c in checks)
    assert found >= warned
    last = run("doctor", *SAMPLES).out.splitlines()[-1]
    assert last == (f"可以統計，但有 {found} 項注意，請看上面的說明。" if found else "可以正常統計。")


# ---------------------------------------------------------------- doctor、cache


def test_doctor_reports_problems_with_exit_code(run: Runner, tmp_path: Path) -> None:
    bad = tmp_path / "bad.toml"
    bad.write_text("nope = 1", encoding="utf-8")
    out = run("doctor", "--rates", str(bad), *SAMPLES)
    assert out.code == 1
    assert "[錯誤]" in out.out
    assert "nope" in out.out


def test_doctor_finds_unreadable_compressed_logs(run: Runner, write: Writer, monkeypatch: pytest.MonkeyPatch) -> None:
    home = write("codex/sessions/a.jsonl.zst", ["x"]).parent.parent
    monkeypatch.setenv(zstd_mod.BACKEND_ENV, "none")
    zstd_mod.reset_backend_cache()
    out = run("doctor", "--claude-dir", CLAUDE_DIR, "--codex-dir", str(home), "--format", "json")
    assert out.code == 1
    assert [c["name"] for c in out.json()["checks"] if c["status"] == "fail"] == ["zstd"]


def test_cache_command(run: Runner, logs: Path, rates_file: Path) -> None:
    assert "還沒有快取" in run("cache").out
    run("report", "--input", str(logs / "side1"), "--rates", str(rates_file))
    assert "存了 1 個紀錄檔" in run("cache").out
    assert "已清除" in run("cache", "--clear").out
    assert "沒有快取可以清除" in run("cache", "--clear").out
