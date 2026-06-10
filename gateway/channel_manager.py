"""Channel Manager orchestration for no-mention Mattermost Agent routing."""

from __future__ import annotations

from typing import Any, Iterable

from gateway.agent_task_ledger import list_agent_tasks
from gateway.mention_router import RouteDecision, infer_route_decision


def manager_enabled(channel_policy: dict[str, Any] | None) -> bool:
    manager = (channel_policy or {}).get("channel_manager")
    return isinstance(manager, dict) and bool(manager.get("enabled"))


def filter_candidate_bots(
    *,
    channel_id: str,
    channel_policy: dict[str, Any] | None,
    available_bots: Iterable[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Return the bots eligible for Channel Manager no-mention dispatch."""
    bots = [
        bot
        for bot in available_bots
        if isinstance(bot, dict) and (str(bot.get("bot_id") or "").strip() or str(bot.get("username") or "").strip())
    ]
    policy = channel_policy or {}
    manager = policy.get("channel_manager") if isinstance(policy.get("channel_manager"), dict) else {}
    roster = policy.get("agent_roster") if isinstance(policy.get("agent_roster"), dict) else {}
    scope = str(manager.get("candidate_scope") or "recent_channel_bots")
    fallback_scope = str(manager.get("fallback_scope") or "channel_bot_roster")
    excluded = {str(bot_id) for bot_id in roster.get("excluded_bot_ids") or [] if str(bot_id).strip()}

    bots = [bot for bot in bots if str(bot.get("bot_id") or "").strip() not in excluded]
    scoped = _apply_scope(
        channel_id=channel_id,
        bots=bots,
        roster=roster,
        scope=scope,
        recent_limit=_safe_int(manager.get("recent_bot_limit"), 5),
    )
    if scoped:
        return scoped
    fallback = _apply_scope(
        channel_id=channel_id,
        bots=bots,
        roster=roster,
        scope=fallback_scope,
        recent_limit=_safe_int(manager.get("recent_bot_limit"), 5),
    )
    return fallback or bots


def decide_no_mention_route(
    *,
    channel_id: str,
    message_text: str,
    channel_policy: dict[str, Any],
    available_bots: Iterable[dict[str, Any]],
) -> RouteDecision:
    candidates = filter_candidate_bots(
        channel_id=channel_id,
        channel_policy=channel_policy,
        available_bots=available_bots,
    )
    decision = infer_route_decision(
        message_text=message_text,
        mentions=[],
        available_bots=candidates,
        channel_policy=channel_policy,
    )
    if not decision.triggered:
        return decision
    manager = channel_policy.get("channel_manager") if isinstance(channel_policy.get("channel_manager"), dict) else {}
    visible_mode = str(manager.get("default_visible_mode") or decision.visible_mode or "final_only")
    if decision.route.value == "collaborative":
        return RouteDecision(
            triggered=decision.triggered,
            route=decision.route,
            trigger_kind=decision.trigger_kind,
            intent=decision.intent,
            confidence=decision.confidence,
            primary_bot_id=decision.primary_bot_id,
            primary_username=decision.primary_username,
            targets=decision.targets,
            finalizer_bot_id=decision.finalizer_bot_id,
            finalizer_username=decision.finalizer_username,
            finalizer_instruction=decision.finalizer_instruction,
            finalizer_needs_callback=decision.finalizer_needs_callback,
            visible_mode=visible_mode,
            reason=f"channel_manager:{decision.reason}",
        )
    return RouteDecision(
        triggered=decision.triggered,
        route=decision.route,
        trigger_kind=decision.trigger_kind,
        intent=decision.intent,
        confidence=decision.confidence,
        primary_bot_id=decision.primary_bot_id,
        primary_username=decision.primary_username,
        targets=decision.targets,
        finalizer_bot_id=decision.finalizer_bot_id,
        finalizer_username=decision.finalizer_username,
        finalizer_instruction=decision.finalizer_instruction,
        finalizer_needs_callback=decision.finalizer_needs_callback,
        visible_mode=decision.visible_mode,
        reason=f"channel_manager:{decision.reason}",
    )


def _apply_scope(
    *,
    channel_id: str,
    bots: list[dict[str, Any]],
    roster: dict[str, Any],
    scope: str,
    recent_limit: int,
) -> list[dict[str, Any]]:
    if scope == "global":
        return bots
    if scope == "recent_channel_bots":
        recent_ids = _recent_channel_bot_ids(channel_id, recent_limit)
        recent = _filter_by_ids(bots, recent_ids)
        if recent:
            return recent
        scope = "channel_bot_roster"
    if scope == "pinned":
        return _filter_by_ids(bots, [str(bot_id) for bot_id in roster.get("pinned_bot_ids") or []])
    return _filter_by_ids(bots, [str(bot_id) for bot_id in roster.get("bot_ids") or []])


def _filter_by_ids(bots: list[dict[str, Any]], bot_ids: list[str]) -> list[dict[str, Any]]:
    ordered_ids = [bot_id for bot_id in bot_ids if bot_id]
    if not ordered_ids:
        return []
    by_id = {str(bot.get("bot_id") or ""): bot for bot in bots}
    return [by_id[bot_id] for bot_id in ordered_ids if bot_id in by_id]


def _recent_channel_bot_ids(channel_id: str, limit: int) -> list[str]:
    if not channel_id:
        return []
    try:
        tasks = list_agent_tasks(channel_id=channel_id, limit=max(limit * 4, 20))
    except Exception:
        return []
    result: list[str] = []
    seen: set[str] = set()
    for task in tasks:
        if not isinstance(task, dict):
            continue
        bot_id = str(task.get("bot_id") or "").strip()
        if not bot_id or bot_id in seen:
            continue
        seen.add(bot_id)
        result.append(bot_id)
        if len(result) >= limit:
            break
    return result


def _safe_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default
