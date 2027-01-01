"""金額正確性：各家紀錄的新格式、計價方案、去重規則。

每個案例的預期數字都是照官方文件的規則手算的，不是把程式的輸出抄過來。
"""

from __future__ import annotations

import json
import os
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest

from tests.conftest import TEST_RATES_TOML, Runner, Writer, codex_event, codex_tc, codex_turn
from tokencost.adapters import parse_job
from tokencost.adapters.anthropic_usage import anthropic_parts
from tokencost.rates import RatesError, RateTable, bundled_layer, resolve_rates
from tokencost.report import build_report
from tokencost.scanner import ScanResult, merge_results
from tokencost.usage import STANDARD, Usage

import tomllib  # isort: skip


def usage(
    model: str = "m-exact",
    tier: str = STANDARD,
    inp: int = 1_000_000,
    out: int = 0,
    cr: int = 0,
    ts: float = 1796083200.0,
) -> Usage:
    return Usage(None, "api", ts, "p", model, "s", inp, 0, 0, 0, 0, cr, tier)


def table(extra: str = "") -> RateTable:
    return RateTable.from_dict(tomllib.loads(TEST_RATES_TOML + extra))


def parse(adapter: str, *paths: Path) -> ScanResult:
    return merge_results([parse_job((adapter, str(p))) for p in paths])


# ---------------------------------------------------------------- Codex


def meta(sid: str, ts: str = "2026-12-03T00:00:00Z", **more: Any) -> str:
    return codex_event(ts, "session_meta", {"id": sid, "cwd": "D:\\p", **more})


def counts(inp: int, cached: int = 0, out: int = 1, reasoning: int = 0, write: int = 0) -> dict[str, int]:
    return {
        "input_tokens": inp,
        "cached_input_tokens": cached,
        "cache_write_input_tokens": write,
        "output_tokens": out,
        "reasoning_output_tokens": reasoning,
    }


def record(rid: str | None, block: dict[str, int], ts: str = "2026-12-03T00:00:05Z", model: str | None = None) -> str:
    payload: dict[str, Any] = {"usage": block}
    if rid:
        payload["response_id"] = rid
    if model:
        payload["model"] = model
    return codex_event(ts, "token_usage_record", payload)


def test_codex_record_and_event_of_the_same_request_count_once(write: Writer) -> None:
    a, b = counts(100, 40, 10, 3), counts(200, 90, 20)
    p = write(
        "r.jsonl",
        [
            meta("s1"),
            codex_turn(),
            record("resp_1", a),
            codex_tc("2026-12-03T00:00:06Z", a, a),
            record("resp_2", b),
            codex_tc("2026-12-03T00:00:07Z", b, counts(300, 130, 30, 3)),
        ],
    )
    r = parse("codex", p)
    assert sorted((u.input, u.output, u.reasoning, u.cache_read) for u in r.usages) == [
        (60, 10, 3, 40),
        (110, 20, 0, 90),
    ]


def test_codex_compaction_request_only_in_records_is_counted(write: Writer) -> None:
    a, compact = counts(100, 0, 10), counts(5000, 0, 800)
    p = write(
        "r.jsonl",
        [meta("s1"), codex_turn(), record("r1", a), codex_tc("2026-12-03T00:00:06Z", a, a), record("r2", compact)],
    )
    assert sum(u.output for u in parse("codex", p).usages) == 810


def test_codex_file_continued_by_a_newer_version_keeps_the_old_part(write: Writer) -> None:
    old, new = counts(100, 0, 10), counts(200, 0, 20)
    p = write(
        "r.jsonl",
        [
            meta("s1"),
            codex_turn(),
            codex_tc("2026-12-03T00:00:01Z", old, old),  # 舊版只寫事件
            record("r1", new),
            codex_tc("2026-12-03T00:00:06Z", new, counts(300, 0, 30)),
        ],
    )
    assert sorted(u.output for u in parse("codex", p).usages) == [10, 20]


def test_codex_two_requests_with_identical_counts_are_both_counted(write: Writer) -> None:
    a = counts(100, 0, 10)
    p = write(
        "r.jsonl",
        [
            meta("s1"),
            codex_turn(),
            record("r1", a),
            codex_tc("2026-12-03T00:00:06Z", a, a),
            codex_tc("2026-12-03T00:00:09Z", a, counts(200, 0, 20)),  # 另一次請求，數字剛好相同，沒有 record
        ],
    )
    assert [u.output for u in parse("codex", p).usages] == [10, 10]


def test_codex_repeated_record_id_counts_once_and_missing_id_is_kept(write: Writer) -> None:
    a = counts(100, 0, 10)
    p = write("r.jsonl", [meta("s1"), codex_turn(), record("r1", a), record("r1", a), record(None, a)])
    r = parse("codex", p)
    assert len(r.usages) == 2
    assert r.duplicates == 1


def test_codex_record_uses_its_own_model(write: Writer) -> None:
    p = write("r.jsonl", [meta("s1"), codex_turn("m-exact"), record("r1", counts(1), model="m-other")])
    assert parse("codex", p).usages[0].model == "m-other"


@pytest.mark.parametrize("with_source", [True, False])
def test_codex_fork_does_not_count_copied_history_again(write: Writer, with_source: bool) -> None:
    a, b, c = counts(100, 0, 10), counts(200, 0, 20), counts(300, 0, 30)
    total_b, total_c = counts(300, 0, 30), counts(600, 0, 60)
    source = write(
        "a.jsonl",
        [
            meta("s1"),
            codex_turn(),
            codex_tc("2026-12-01T00:00:01Z", a, a),
            codex_tc("2026-12-01T00:00:02Z", b, total_b),
        ],
    )
    forks = [
        write(
            f"{name}.jsonl",
            [
                meta(name, forked_from_id="s1"),
                meta("s1"),
                codex_turn(),
                codex_tc("2026-12-05T00:00:01Z", a, a),  # 複製過來的歷史，時間改成分叉當下
                codex_tc("2026-12-05T00:00:01Z", b, total_b),
                codex_tc(f"2026-12-05T00:01:0{i}Z", c, {**total_c, "x": i}),  # 分叉之後自己的請求
            ],
        )
        for i, name in enumerate(("s2", "s3"))
    ]
    r = parse("codex", *([source] if with_source else []), *forks)
    assert sorted(u.output for u in r.usages) == [10, 20, 30, 30]
    if with_source:  # 保留原本發生的時間，不是分叉的時間
        assert min(u.ts for u in r.usages) == pytest.approx(1796083201.0)


def test_codex_siblings_without_fork_are_not_merged(write: Writer) -> None:
    a = counts(100, 0, 10)
    files = [
        write(f"{n}.jsonl", [meta(n, parent_thread_id="s1"), codex_turn(), codex_tc("2026-12-03T00:00:01Z", a, a)])
        for n in ("s2", "s3")
    ]
    assert [u.output for u in parse("codex", *files).usages] == [10, 10]


def test_codex_subagent_snapshot_of_the_parent_is_not_counted(write: Writer) -> None:
    inherited, own = counts(100, 0, 10), counts(50, 0, 7)
    p = write(
        "sub.jsonl",
        [
            meta("s2", parent_thread_id="s1"),
            codex_turn(),
            codex_tc("2026-12-03T00:00:01Z", inherited, counts(9000, 0, 900)),  # 來源的累計
            record("r1", own),
            codex_tc("2026-12-03T00:00:02Z", own, own),
        ],
    )
    r = parse("codex", p)
    assert [u.output for u in r.usages] == [7]
    assert r.duplicates == 1


# ---------------------------------------------------------------- Anthropic


def anthropic_block(inp: int = 10, out: int = 20, **more: Any) -> dict[str, Any]:
    return {
        "input_tokens": inp,
        "output_tokens": out,
        "cache_read_input_tokens": 0,
        "cache_creation_input_tokens": 0,
        **more,
    }


def claude_message(block: dict[str, Any], **message: Any) -> str:
    return json.dumps(
        {
            "type": "assistant",
            "timestamp": "2026-12-01T00:00:00Z",
            "requestId": "req_1",
            "message": {"id": "msg_1", "model": "m-exact", "role": "assistant", "usage": block, **message},
        }
    )


def test_claude_thinking_tokens_are_reported_as_reasoning(write: Writer) -> None:
    p = write("c.jsonl", [claude_message(anthropic_block(out=100, output_tokens_details={"thinking_tokens": 70}))])
    [u] = parse("claude", p).usages
    assert (u.output, u.reasoning) == (100, 70)


@pytest.mark.parametrize(
    ("fields", "tier"),
    [
        ({}, "standard"),
        ({"service_tier": "standard", "speed": "standard", "inference_geo": "global"}, "standard"),
        ({"service_tier": "priority"}, "standard"),
        ({"speed": "fast"}, "fast"),
        ({"service_tier": "batch"}, "batch"),
        ({"inference_geo": "us"}, "us"),
        ({"speed": "fast", "inference_geo": "us"}, "fast+us"),
        ({"service_tier": "batch", "inference_geo": "us"}, "batch+us"),
    ],
)
def test_claude_pricing_tier(write: Writer, fields: dict[str, Any], tier: str) -> None:
    [u] = parse("claude", write("c.jsonl", [claude_message(anthropic_block(**fields))])).usages
    assert u.tier == tier


def test_server_side_compaction_and_advisor_are_billed_separately(write: Writer) -> None:
    block = anthropic_block(
        inp=5,
        out=6,
        iterations=[
            {"type": "compaction", "input_tokens": 1000, "output_tokens": 100},
            {"type": "advisor_message", "model": "m-advisor", "input_tokens": 300, "output_tokens": 30},
            {"type": "message", "model": "m-exact", "input_tokens": 5, "output_tokens": 6},
        ],
        speed="fast",
    )
    line = claude_message(block)
    r = parse("claude", write("c.jsonl", [line, line]))  # 同一個回應寫了兩行
    got = sorted((u.model, u.input, u.output, u.tier) for u in r.usages)
    assert got == [("m-advisor", 300, 30, "standard"), ("m-exact", 5, 6, "fast"), ("m-exact", 1000, 100, "fast")]


def test_extra_usage_in_a_reply_is_not_a_cache_break(run: Runner, write: Writer, rates_file: Path) -> None:
    """顧問模型與自動壓縮的用量沒有命中快取，但它們不是對話的下一個回合；真正的快取失效照樣要抓到。"""
    extra = [
        {"type": "compaction", "input_tokens": 60_000, "output_tokens": 900},
        {"type": "advisor_message", "model": "m-exact", "input_tokens": 60_000, "output_tokens": 800},
        {"type": "message", "input_tokens": 10, "output_tokens": 500},
    ]
    turns: list[dict[str, Any]] = [
        {"cache_creation_input_tokens": 50_000},
        {"cache_read_input_tokens": 50_000, "iterations": extra},
        {"cache_read_input_tokens": 50_000, "iterations": extra},
        {"cache_read_input_tokens": 50_000, "iterations": extra},
    ]

    def breaks(*args: str) -> list[int]:
        lines = [
            claude_message(anthropic_block(out=500 + i, **turn), id=f"msg_{i}").replace("T00:00:", f"T00:0{i}:")
            for i, turn in enumerate(turns)
        ]
        folder = write("logs/a.jsonl", lines).parent
        found = run("audit", str(folder), "--rates", str(rates_file), "--format", "json", *args).json()["findings"]
        return [f["previous_cache_tokens"] for f in found if f["kind"] == "cache_break"]

    assert breaks() == breaks("--redact") == []
    turns.append({"inp": 50_000, "iterations": extra})
    assert breaks() == breaks("--redact") == [50_000]


def test_single_iteration_is_not_counted_twice() -> None:
    block = anthropic_block(iterations=[{"type": "message", "input_tokens": 10, "output_tokens": 20}])
    assert [p.tokens.output for p in anthropic_parts({}, block)] == [20]


@pytest.mark.parametrize(
    ("category", "out", "billed"), [("cyber", 0, False), ("cyber", 5, True), ("bio", 0, True), (None, 0, False)]
)
def test_refused_requests_are_billed_by_category(category: str | None, out: int, billed: bool) -> None:
    message = {"stop_reason": "refusal", "stop_details": {"category": category}}
    assert bool(anthropic_parts(message, anthropic_block(out=out))) is billed


@pytest.mark.parametrize(("category", "expected"), [("cyber", ["m-b"]), ("frontier_llm", ["m-a", "m-b"])])
def test_fallback_attempts(write: Writer, category: str, expected: list[str]) -> None:
    block = anthropic_block(
        iterations=[
            {"type": "message", "model": "m-a", "input_tokens": 10, "output_tokens": 0},
            {"type": "fallback_message", "model": "m-b", "input_tokens": 10, "output_tokens": 20},
        ]
    )
    content = [{"type": "fallback", "trigger": {"category": category}}]
    r = parse("claude", write("c.jsonl", [claude_message(block, model="m-b", content=content)]))
    assert sorted(u.model for u in r.usages) == expected


def test_client_compactions_without_usage_are_counted_once(write: Writer) -> None:
    line = json.dumps({"type": "system", "subtype": "compact_boundary", "uuid": "u1"})
    other = line.replace("u1", "u2")
    message = claude_message(anthropic_block())
    r = parse("claude", write("a.jsonl", [message, line]), write("b.jsonl", [message, line, other]))
    assert r.unmetered == 2
    assert len(r.usages) == 1


# ---------------------------------------------------------------- API 回應與批次結果


def test_openai_tier_reasoning_and_cache_writes(write: Writer) -> None:
    line = json.dumps(
        {
            "id": "resp_1",
            "created_at": 1796083200,
            "model": "m-exact",
            "service_tier": "flex",
            "usage": {
                "input_tokens": 1000,
                "input_tokens_details": {
                    "cached_tokens": 300,
                    "cache_write_tokens": 200,
                    "cache_write_tokens_details": {"ttl_12h_tokens": 50},
                },
                "output_tokens": 80,
                "output_tokens_details": {"reasoning_tokens": 60},
            },
        }
    )
    [u] = parse("api", write("o.jsonl", [line])).usages
    assert u[6:] == (500, 80, 60, 150, 50, 300, "flex")


@pytest.mark.parametrize(
    ("reported", "tier"), [("default", STANDARD), ("auto", STANDARD), ("priority", "priority"), ("fast", "fast")]
)
def test_openai_tier_names(write: Writer, reported: str, tier: str) -> None:
    line = json.dumps(
        {
            "created": 1796083200,
            "model": "m-exact",
            "service_tier": reported,
            "usage": {"prompt_tokens": 5, "completion_tokens": 1},
        }
    )
    assert parse("api", write("o.jsonl", [line])).usages[0].tier == tier


OPENAI_BATCH = {
    "id": "batch_req_1",
    "custom_id": "a",
    "response": {
        "status_code": 200,
        "body": {
            "id": "chatcmpl-1",
            "created": 1796083200,
            "model": "m-exact",
            "usage": {"prompt_tokens": 100, "completion_tokens": 7},
        },
    },
}
ANTHROPIC_BATCH = {
    "custom_id": "a",
    "result": {"type": "succeeded", "message": {"id": "msg_9", "model": "m-exact", "usage": anthropic_block(100, 7)}},
}
GEMINI_BATCH = {
    "key": "a",
    "response": {"modelVersion": "m-exact", "usageMetadata": {"promptTokenCount": 100, "candidatesTokenCount": 7}},
}


@pytest.mark.parametrize(
    ("result", "undated"),
    [(OPENAI_BATCH, 0), (ANTHROPIC_BATCH, 1), (GEMINI_BATCH, 1)],
    ids=["openai", "claude", "gemini"],
)
def test_batch_result_files(write: Writer, result: dict[str, Any], undated: int) -> None:
    p = write("batch/out.jsonl", [json.dumps(result)])
    os.utime(p, (1796083200, 1796083200))
    r = parse("auto", p)
    [u] = r.usages
    assert (u.source, u.input, u.output, u.tier, u.ts) == ("api", 100, 7, "batch", 1796083200.0)
    assert (r.undated, r.bad_lines) == (undated, 0)


def test_failed_batch_items_are_ignored(write: Writer) -> None:
    errored = {"custom_id": "b", "result": {"type": "errored", "error": {"type": "invalid_request"}}}
    r = parse("api", write("out.jsonl", [json.dumps(ANTHROPIC_BATCH), json.dumps(errored)]))
    assert (len(r.usages), r.bad_lines) == (1, 0)


def test_ordinary_response_without_time_is_still_a_bad_line(write: Writer) -> None:
    line = json.dumps({"model": "m-exact", "usage": {"prompt_tokens": 5, "completion_tokens": 1}})
    r = parse("api", write("o.jsonl", [line]))
    assert (len(r.usages), r.bad_lines) == (0, 1)


# ---------------------------------------------------------------- CSV


def test_csv_bad_encoding_only_affects_that_row(tmp_path: Path) -> None:
    rows = [
        b"timestamp,model,input_tokens,output_tokens,project,note",
        "2026-12-01,m-exact,10,1,一,正常".encode(),
        "2026-12-01,m-exact,20,2,專案,x".encode("big5"),
        "2026-12-01,m-exact,40,4,三,".encode() + "備註".encode("big5"),  # 壞在沒有用到的欄位
    ]
    p = tmp_path / "u.csv"
    p.write_bytes(b"\r\n".join(rows))
    r = parse("csv", p)
    assert [u.input for u in r.usages] == [10, 40]
    assert (r.bad_lines, r.file_errors) == (1, [])


def test_csv_tier_column(write: Writer) -> None:
    p = write(
        "u.csv", ["date,model,input_tokens,service_tier", "2026-12-01,m-exact,10,Batch", "2026-12-01,m-exact,10,"]
    )
    assert [u.tier for u in parse("csv", p).usages] == ["batch", STANDARD]


# ---------------------------------------------------------------- 方案倍率

TIERS = """
[models."t"]
input = 10
output = 100
cache_write = 20
cache_read = 1
service_tiers = { batch = 0.5, us = 1.1, flex = { default = 0.5, cache_read = 1 } }

[models."t".long_context]
input = 20
output = 200
cache_write = 40
cache_read = 2

[[models."t".price_changes]]
effective_from = 2027-01-01
input = 30
output = 300
cache_write = 60
cache_read = 3
long_context = "same"
"""


def cost(rates: RateTable, u: Usage) -> float:
    return build_report([u], rates, ("model",)).total.cost_total


def test_tier_multiplies_list_price() -> None:
    rates = table(TIERS)
    assert cost(rates, usage("t", inp=100_000)) == pytest.approx(1.0)
    assert cost(rates, usage("t", "batch", inp=100_000)) == pytest.approx(0.5)
    assert cost(rates, usage("t", "batch+us", inp=100_000)) == pytest.approx(0.55)
    # Flex 的快取讀取不打折：10 萬輸入 × 5 ＋ 10 萬讀取 × 1（每百萬）
    assert cost(rates, usage("t", "flex", inp=100_000, cr=100_000)) == pytest.approx(0.5 + 0.1)


def test_tier_applies_on_top_of_long_context_and_price_change() -> None:
    rates = table(TIERS)
    before, after = 1796083200.0, 1798761600.0  # 2026-12-01、2027-01-01（UTC）
    assert cost(rates, usage("t", "batch", ts=before)) == pytest.approx(10.0)  # 長上下文 20 × 0.5
    assert cost(rates, usage("t", "batch", ts=after - 1)) == pytest.approx(10.0)
    assert cost(rates, usage("t", "batch", ts=after)) == pytest.approx(15.0)  # 調價後沿用原本的倍率


def test_unknown_tier_is_billed_at_list_price_and_reported() -> None:
    rates = table(TIERS)
    report = build_report([usage("t", "fast", inp=100_000), usage("t", "batch+fast", inp=100_000)], rates, ("tier",))
    assert report.total.cost_total == pytest.approx(1.0 + 0.5)
    assert report.unknown_tiers == {("t", "fast"): 2}


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("0.5", "這樣的格式"),
        ("{ batch = -1 }", "不小於 0"),
        ('{ batch = "x" }', "必須是數字"),
        ("{ standard = 1 }", "方案名稱"),
        ("{ Batch = 1 }", "方案名稱"),
        ("{ batch = { input = 1 } }", "default"),
        ("{ batch = { default = 1, nope = 1 } }", "nope"),
    ],
)
def test_invalid_tiers_name_the_field(value: str, message: str) -> None:
    text = f'[models."t"]\ninput = 1\noutput = 1\ncache_write = 1\ncache_read = 1\nservice_tiers = {value}\n'
    with pytest.raises(RatesError, match=message):
        RateTable.from_dict(tomllib.loads(text))


def test_dated_model_names_use_the_undated_price() -> None:
    rates = table('\n[models."solo"]\ninput = 4\noutput = 4\ncache_write = 4\ncache_read = 4\n')
    assert cost(rates, usage("solo-2026-01-31", inp=100_000)) == pytest.approx(0.4)
    assert cost(rates, usage("solo-20260131", inp=100_000)) == pytest.approx(0.4)
    assert build_report([usage("solo-mini")], rates, ("model",)).unpriced_models == {"solo-mini": 1}


# ---------------------------------------------------------------- 內建費率表

BUNDLED = bundled_layer()


def bundled() -> RateTable:
    return RateTable.from_layers([BUNDLED])


def test_bundled_table_is_dated_and_goes_stale_after_ninety_days() -> None:
    rates = bundled()
    checked = BUNDLED.prices_checked
    assert checked is not None
    assert rates.stale_sources(date.fromordinal(checked.toordinal() + 90)) == []
    assert [day for _, day in rates.stale_sources(date.fromordinal(checked.toordinal() + 91))] == [checked]


@pytest.mark.parametrize(
    ("model", "tier", "expected"),
    [  # 每百萬輸入 token 的官方價（2027-01-01 查）；都在長上下文門檻以下
        ("claude-opus-5-5", "standard", 4.0),
        ("claude-opus-5-5", "fast", 8.0),
        ("claude-opus-5-6", "batch", 2.0),
        ("claude-opus-5-6", "us", 4.4),
        ("claude-opus-4-8", "fast", 10.0),  # 2026-11-30 移除，之前的用量仍要算得對
        ("claude-opus-4-7", "fast", 30.0),  # 2026-07-24 移除
        ("claude-opus-4-6", "fast", 30.0),  # 2026-06-29 移除
        ("claude-opus-4-7", "fast+us", 33.0),
        ("claude-sonnet-5-6", "standard", 2.0),
        ("claude-haiku-4-5-20251001", "standard", 1.0),
        ("gpt-6.2-sol", "standard", 2.0),
        ("gpt-6.2-sol", "priority", 4.0),
        ("gpt-6.2-sol", "batch", 1.0),
        ("gpt-6.1-sol", "ultrafast", 12.0),
        ("gpt-6-astra", "ultrafast", 60.0),
        ("gpt-5.3-codex", "fast", 3.5),
        ("gpt-5.3-codex", "priority", 3.5),
        ("gpt-4o-2024-05-13", "priority", 8.75),
    ],
)
def test_bundled_prices_match_the_published_ones(model: str, tier: str, expected: float) -> None:
    assert cost(bundled(), usage(model, tier, inp=10_000)) * 100 == pytest.approx(expected)


@pytest.mark.parametrize(
    ("model", "standard", "batch"),
    [  # 每百萬快取讀取 token 的官方價；Batch 表的快取欄是「-」，也就是和批次的輸入同價
        ("gpt-4.1", 0.50, 1.00),
        ("gpt-4.1-mini", 0.10, 0.20),
        ("gpt-4o", 1.25, 1.25),
        ("gpt-4o-mini", 0.075, 0.075),
        ("gpt-5.2", 0.175, 0.0875),  # 之後的模型在 Batch 也有快取折扣
    ],
)
def test_batch_cache_discount_of_older_gpt_models(model: str, standard: float, batch: float) -> None:
    for tier, expected in ((STANDARD, standard), ("batch", batch)):
        assert cost(bundled(), usage(model, tier, inp=0, cr=10_000)) * 100 == pytest.approx(expected)


@pytest.mark.parametrize(("model", "promo", "usual"), [("gpt-6.2-astra", 24.0, 48.0), ("gpt-6.2-sol", 6.0, 12.0)])
def test_ultrafast_promotion_ends_in_march_pacific_time(model: str, promo: float, usual: float) -> None:
    end = datetime(2027, 3, 1, 8, tzinfo=UTC).timestamp()  # 太平洋時間 3 月 1 日 00:00
    for ts, expected in ((end - 1, promo), (end, usual)):
        assert cost(bundled(), usage(model, "ultrafast", inp=10_000, ts=ts)) * 100 == pytest.approx(expected)
        assert cost(bundled(), usage(model, "fast", inp=10_000, ts=ts)) * 100 == pytest.approx(promo * 2 / 3)


def test_fingerprint_changes_only_when_prices_change(tmp_path: Path) -> None:
    base = resolve_rates([])
    assert base.fingerprint == resolve_rates([]).fingerprint
    extra = tmp_path / "x.toml"
    extra.write_text('[models."x"]\ninput = 1\noutput = 1\ncache_write = 1\ncache_read = 1\n', encoding="utf-8")
    one = resolve_rates([str(extra)]).fingerprint
    moved = tmp_path / "y.toml"
    moved.write_bytes(extra.read_bytes())
    assert one != base.fingerprint
    assert resolve_rates([str(moved)]).fingerprint == one  # 只和價格有關，和檔案放哪裡無關
    extra.write_text(extra.read_text(encoding="utf-8").replace("input = 1", "input = 2"), encoding="utf-8")
    assert resolve_rates([str(extra)]).fingerprint != one
