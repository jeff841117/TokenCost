"""Anthropic 用量區塊的共用規則：Claude Code 紀錄與 API 回應紀錄都用這一份。

最上層的 ``usage`` 不一定是全部要付的錢。官方文件寫明，下面幾種用量只出現在 ``usage.iterations``：

- ``compaction``：對話太長時伺服器自動壓縮，用同一個模型計價
- ``advisor_message``：顧問模型的回答，用它自己的 ``model`` 計價
- 有 ``fallback_message`` 時（第一個模型拒答、改由另一個模型回答），最上層只有回答的那一次；
  前面被拒答的嘗試，有輸出或屬於特定類別時照樣收費

拒答（``stop_reason: "refusal"``）而且還沒有任何輸出時，只有 :data:`BILLED_REFUSALS` 這幾類收費。

來源：platform.claude.com/docs/en/build-with-claude 的 compaction-threshold、refusals-and-fallback/pricing、
refusals-and-fallback/server-side-fallback/pricing，以及 agents-and-tools/tool-use/advisor-tool（查閱日期 2026-12-24）。
"""

from __future__ import annotations

from typing import Any, NamedTuple

from ..usage import EXTRA_MARK, STANDARD, clamp_reasoning, tier_name, token_count

# 還沒輸出就拒答時，仍然收費的類別
BILLED_REFUSALS = frozenset(("bio", "frontier_llm", "reasoning_extraction"))


class Tokens(NamedTuple):
    input: int
    output: int
    reasoning: int
    cache_write_5m: int
    cache_write_1h: int
    cache_read: int


class Part(NamedTuple):
    """一次回應裡要分開計價的一部分。"""

    suffix: str  # 接在去重識別碼後面；主要的那一筆是空字串
    model: str | None  # None：和回應的模型相同
    tokens: Tokens
    tier: str


def anthropic_tokens(block: dict[str, Any]) -> Tokens:
    out = token_count(block.get("output_tokens"))
    details = block.get("output_tokens_details")
    thinking = token_count(details.get("thinking_tokens")) if isinstance(details, dict) else 0
    cc = block.get("cache_creation")
    if isinstance(cc, dict) and ("ephemeral_5m_input_tokens" in cc or "ephemeral_1h_input_tokens" in cc):
        cw5 = token_count(cc.get("ephemeral_5m_input_tokens"))
        cw1h = token_count(cc.get("ephemeral_1h_input_tokens"))
    else:
        # 舊版紀錄只有總數，沒有拆 5 分鐘／1 小時，全部視為 5 分鐘快取
        cw5, cw1h = token_count(block.get("cache_creation_input_tokens")), 0
    return Tokens(
        token_count(block.get("input_tokens")),
        out,
        clamp_reasoning(thinking, out),
        cw5,
        cw1h,
        token_count(block.get("cache_read_input_tokens")),
    )


def anthropic_tier(block: dict[str, Any]) -> str:
    """計價方案。``service_tier: "priority"`` 是預先承諾用量的方案，不影響每個 token 的牌價，當作標準。"""
    speed, service, geo = block.get("speed"), block.get("service_tier"), block.get("inference_geo")
    if speed != "fast" and service != "batch" and geo != "us":
        return STANDARD  # 絕大多數的請求走這裡
    return tier_name(
        "fast" if speed == "fast" else None,
        "batch" if service == "batch" else None,
        "us" if geo == "us" else None,
    )


def _without_fast(tier: str) -> str:
    return tier_name(*(part for part in tier.split("+") if part != "fast"))


def _refusal_is_billed(category: object, output: int) -> bool:
    return output > 0 or category in BILLED_REFUSALS


def _category(details: object) -> object:
    return details.get("category") if isinstance(details, dict) else None


def _declined_categories(message: dict[str, Any]) -> list[object]:
    """每一次改由其他模型回答之前，被拒答的類別（依發生順序）。"""
    content = message.get("content")
    if not isinstance(content, list):
        return []
    return [_category(b.get("trigger")) for b in content if isinstance(b, dict) and b.get("type") == "fallback"]


def anthropic_parts(message: dict[str, Any], block: dict[str, Any]) -> list[Part]:
    """一次回應 → 要分開計價的各部分。沒有任何要計價的 token 時回傳空清單。"""
    tier = anthropic_tier(block)
    main = anthropic_tokens(block)
    parts: list[Part] = []
    refused = message.get("stop_reason") == "refusal"
    if any(main) and (not refused or _refusal_is_billed(_category(message.get("stop_details")), main.output)):
        parts.append(Part("", None, main, tier))
    iterations = block.get("iterations")
    if not isinstance(iterations, list) or len(iterations) < 2:  # 只有一次推論時和最上層的數字相同
        return parts
    rows = [it for it in iterations if isinstance(it, dict)]
    last = max((i for i, it in enumerate(rows) if it.get("type") == "fallback_message"), default=-1)
    answered_by = rows[last].get("model") if last >= 0 else None
    declined = _declined_categories(message)
    attempt, previous = -1, object()
    for i, it in enumerate(rows):
        kind, name = it.get("type"), it.get("model")
        part_tier = tier
        if kind in ("message", "fallback_message"):
            if i >= last or name == answered_by:
                continue  # 回答的那一次（或根本沒有換模型）：已經在最上層的數字裡
            if name != previous:  # 同一個模型連續好幾次推論，算同一次嘗試
                attempt, previous = attempt + 1, name
            category = declined[attempt] if attempt < len(declined) else None
            if not _refusal_is_billed(category, token_count(it.get("output_tokens"))):
                continue
        elif kind == "advisor_message":
            part_tier = _without_fast(tier)
        elif kind != "compaction":
            continue
        tokens = anthropic_tokens(it)
        if any(tokens):
            parts.append(Part(f"{EXTRA_MARK}{i}", name if isinstance(name, str) and name else None, tokens, part_tier))
    return parts
