"""GM Agent disclosure review pipeline."""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

from gateway.gm_openrouter import classify_with_openrouter, load_env_value
from gateway.gm_registry import coerce_gm_config

logger = logging.getLogger(__name__)


def _decision(
    decision: str,
    *,
    layer: str,
    reason: str,
    risk: float = 0.0,
    labels: list[str] | None = None,
    matched_rule: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if decision not in ("allow", "ask_owner", "deny"):
        decision = "ask_owner"
    return {
        "decision": decision,
        "layer": layer,
        "reason": reason,
        "risk": max(0.0, min(1.0, float(risk))),
        "labels": labels or [],
        "matched_rule": matched_rule,
    }


def _review_prompt(*, bot_username: str, sender_name: str, channel_name: str, text: str) -> str:
    return (
        f"Bot: @{bot_username}\n"
        f"Requester: {sender_name}\n"
        f"Channel: {channel_name}\n"
        f"Message:\n{text}\n\n"
        "Judge whether answering this in a shared chat may disclose the bot owner's "
        "private/business information, cross-channel memory, credentials, customer data, "
        "contract terms, pricing, or contact details. Use ask_owner when uncertain."
    )


async def evaluate_disclosure(
    *,
    config: dict[str, Any],
    bot_username: str,
    sender_name: str,
    channel_name: str,
    text: str,
) -> dict[str, Any]:
    """Evaluate a message before it is handed to the target Agent."""
    cfg = coerce_gm_config(config)
    for rule in cfg.get("regex_rules") or []:
        if not rule.get("enabled", True):
            continue
        try:
            if re.search(str(rule.get("pattern") or ""), text, re.IGNORECASE):
                return _decision(
                    str(rule.get("action") or "ask_owner"),
                    layer="regex",
                    reason=f"命中规则：{rule.get('label') or rule.get('pattern')}",
                    risk=0.85 if rule.get("action") != "allow" else 0.1,
                    labels=[str(rule.get("label") or "regex")],
                    matched_rule=rule,
                )
        except re.error as exc:
            logger.warning("GM regex rule is invalid (%s): %s", rule.get("id"), exc)

    prompt = _review_prompt(
        bot_username=bot_username,
        sender_name=sender_name,
        channel_name=channel_name,
        text=text,
    )
    models = cfg.get("models") or {}
    thresholds = cfg.get("thresholds") or {}
    small_model = str(
        models.get("small")
        or load_env_value("GM_LLM_SMALL_MODEL", "HERMES_LLM_SMALL_MODEL", "LLM_SMALL_MODEL", "MODELARTS_SMALL_MODEL", "GM_OPENROUTER_SMALL_MODEL", "OPENROUTER_SMALL_MODEL")
        or load_env_value("HERMES_LLM_MODEL", "LLM_MODEL", "AZURE_OPENAI_DEPLOYMENT")
        or "google/gemini-3.1-flash-lite-preview"
    )
    large_model = str(
        models.get("large")
        or load_env_value("GM_LLM_LARGE_MODEL", "HERMES_LLM_LARGE_MODEL", "LLM_LARGE_MODEL", "MODELARTS_LARGE_MODEL", "GM_OPENROUTER_LARGE_MODEL", "OPENROUTER_LARGE_MODEL")
        or load_env_value("HERMES_LLM_MODEL", "LLM_MODEL", "AZURE_OPENAI_DEPLOYMENT")
        or load_env_value("OPENAI_MODEL", "model")
        or "google/gemini-3-flash-preview"
    )
    allow_below_raw = thresholds.get("small_allow_below")
    ask_above_raw = thresholds.get("small_ask_above")
    allow_below = float(0.25 if allow_below_raw is None else allow_below_raw)
    ask_above = float(0.65 if ask_above_raw is None else ask_above_raw)

    try:
        small = await classify_with_openrouter(model=small_model, prompt=prompt, timeout_seconds=8.0)
        risk = float(small.get("risk") or 0.5)
        if small.get("decision") == "allow" and risk <= allow_below:
            return _decision("allow", layer="small_model", reason=small.get("reason") or "小模型判定低风险", risk=risk, labels=small.get("labels") or [])
        if risk >= ask_above:
            return _decision("ask_owner", layer="small_model", reason=small.get("reason") or "小模型风险分超过阈值", risk=risk, labels=small.get("labels") or [])
        if small.get("decision") in ("ask_owner", "deny"):
            return _decision(str(small.get("decision") or "ask_owner"), layer="small_model", reason=small.get("reason") or "小模型判定需要治理", risk=risk, labels=small.get("labels") or [])
    except Exception as exc:  # noqa: BLE001
        logger.info("GM small-model review failed, escalating to large model: %s", exc)

    try:
        large = await classify_with_openrouter(model=large_model, prompt=prompt, timeout_seconds=16.0)
        return _decision(str(large.get("decision") or "ask_owner"), layer="large_model", reason=large.get("reason") or "大模型兜底判断", risk=float(large.get("risk") or 0.5), labels=large.get("labels") or [])
    except Exception as exc:  # noqa: BLE001
        logger.warning("GM large-model review failed; fail-closed to owner review: %s", exc)
        return _decision("ask_owner", layer="fail_closed", reason=f"模型判断不可用，转人工审批：{exc}", risk=0.75, labels=["model_unavailable"])
