"""Channel-level Hermes policy helpers for Mattermost gateway checks."""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from copy import deepcopy
from typing import Any

from hermes_constants import get_hermes_home

logger = logging.getLogger(__name__)


DEFAULT_CHANNEL_POLICY: dict[str, Any] = {
    "open_bot_access": False,
    "max_triggers_per_message": 1,
    "max_collaboration_agents_per_message": 8,
    "paused_all_agents": False,
    "paused_bot_ids": [],
    "agentic_auto_trigger_enabled": True,
    "auto_trigger_intents": ["requirement", "bug", "followup", "excel_update"],
    "auto_trigger_min_confidence": 0.8,
    "auto_trigger_max_per_message": 1,
    "auto_collaboration_enabled": True,
    "auto_collaboration_intents": ["requirement", "bug", "followup", "excel_update"],
    "auto_collaboration_max_agents": 4,
    "channel_manager": {
        "enabled": False,
        "actor_username": "hermesadmin",
        "actor_user_id": "",
        "mode": "no_mention_orchestrator",
        "candidate_scope": "recent_channel_bots",
        "recent_bot_limit": 5,
        "fallback_scope": "channel_bot_roster",
        "default_visible_mode": "final_only",
        "memory_enabled": False,
    },
    "agent_roster": {
        "mode": "channel_bots",
        "bot_ids": [],
        "pinned_bot_ids": [],
        "excluded_bot_ids": [],
    },
    "collaboration": {
        "enabled": True,
        "max_agents": 4,
        "default_collaborator_visibility": "internal",
        "publish_final_summary": True,
    },
}

_CACHE_TTL_SECONDS = 1.0
_registry_cache: tuple[float, dict[str, dict[str, Any]]] = (0.0, {})


def _json_path(name: str) -> Path:
    return get_hermes_home() / name


def _coerce_channel_policy(policy: dict[str, Any] | None) -> dict[str, Any]:
    merged = deepcopy(DEFAULT_CHANNEL_POLICY)
    if isinstance(policy, dict):
        for key in DEFAULT_CHANNEL_POLICY:
            if key in policy:
                merged[key] = deepcopy(policy[key])
    merged["open_bot_access"] = bool(merged["open_bot_access"])
    merged["paused_all_agents"] = bool(merged["paused_all_agents"])
    merged["agentic_auto_trigger_enabled"] = bool(merged["agentic_auto_trigger_enabled"])
    merged["auto_collaboration_enabled"] = bool(merged["auto_collaboration_enabled"])
    try:
        merged["max_triggers_per_message"] = max(0, int(merged["max_triggers_per_message"]))
    except (TypeError, ValueError):
        merged["max_triggers_per_message"] = DEFAULT_CHANNEL_POLICY["max_triggers_per_message"]
    try:
        merged["max_collaboration_agents_per_message"] = max(1, int(merged["max_collaboration_agents_per_message"]))
    except (TypeError, ValueError):
        merged["max_collaboration_agents_per_message"] = DEFAULT_CHANNEL_POLICY["max_collaboration_agents_per_message"]
    try:
        merged["auto_trigger_min_confidence"] = float(merged["auto_trigger_min_confidence"])
    except (TypeError, ValueError):
        merged["auto_trigger_min_confidence"] = DEFAULT_CHANNEL_POLICY["auto_trigger_min_confidence"]
    try:
        merged["auto_trigger_max_per_message"] = max(1, int(merged["auto_trigger_max_per_message"]))
    except (TypeError, ValueError):
        merged["auto_trigger_max_per_message"] = DEFAULT_CHANNEL_POLICY["auto_trigger_max_per_message"]
    try:
        merged["auto_collaboration_max_agents"] = max(2, int(merged["auto_collaboration_max_agents"]))
    except (TypeError, ValueError):
        merged["auto_collaboration_max_agents"] = DEFAULT_CHANNEL_POLICY["auto_collaboration_max_agents"]
    paused = merged.get("paused_bot_ids")
    if isinstance(paused, (list, tuple, set)):
        merged["paused_bot_ids"] = [str(bot_id) for bot_id in paused if str(bot_id).strip()]
    else:
        merged["paused_bot_ids"] = []
    intents = merged.get("auto_trigger_intents")
    if isinstance(intents, str):
        merged["auto_trigger_intents"] = [item.strip() for item in intents.split(",") if item.strip()]
    elif isinstance(intents, (list, tuple, set)):
        merged["auto_trigger_intents"] = [str(item).strip() for item in intents if str(item).strip()]
    else:
        merged["auto_trigger_intents"] = list(DEFAULT_CHANNEL_POLICY["auto_trigger_intents"])
    collab_intents = merged.get("auto_collaboration_intents")
    if isinstance(collab_intents, str):
        merged["auto_collaboration_intents"] = [item.strip() for item in collab_intents.split(",") if item.strip()]
    elif isinstance(collab_intents, (list, tuple, set)):
        merged["auto_collaboration_intents"] = [str(item).strip() for item in collab_intents if str(item).strip()]
    else:
        merged["auto_collaboration_intents"] = list(DEFAULT_CHANNEL_POLICY["auto_collaboration_intents"])
    manager = merged.get("channel_manager")
    if not isinstance(manager, dict):
        manager = {}
    default_manager = DEFAULT_CHANNEL_POLICY["channel_manager"]
    merged["channel_manager"] = {
        "enabled": _as_policy_bool(manager.get("enabled"), bool(default_manager["enabled"])),
        "actor_username": str(manager.get("actor_username") or default_manager["actor_username"]).strip().lstrip("@"),
        "actor_user_id": str(manager.get("actor_user_id") or "").strip(),
        "mode": _choice(
            manager.get("mode"),
            {"no_mention_orchestrator"},
            str(default_manager["mode"]),
        ),
        "candidate_scope": _choice(
            manager.get("candidate_scope"),
            {"recent_channel_bots", "channel_bot_roster", "pinned", "global"},
            str(default_manager["candidate_scope"]),
        ),
        "recent_bot_limit": _int_between(manager.get("recent_bot_limit"), 1, 20, int(default_manager["recent_bot_limit"])),
        "fallback_scope": _choice(
            manager.get("fallback_scope"),
            {"channel_bot_roster", "pinned", "global"},
            str(default_manager["fallback_scope"]),
        ),
        "default_visible_mode": _choice(
            manager.get("default_visible_mode"),
            {"final_only", "primary_and_final", "all_visible", "primary_only"},
            str(default_manager["default_visible_mode"]),
        ),
        "memory_enabled": _as_policy_bool(manager.get("memory_enabled"), bool(default_manager["memory_enabled"])),
    }
    roster = merged.get("agent_roster")
    if not isinstance(roster, dict):
        roster = {}
    merged["agent_roster"] = {
        "mode": _choice(roster.get("mode"), {"channel_bots", "pinned", "manual", "global"}, "channel_bots"),
        "bot_ids": _string_list(roster.get("bot_ids")),
        "pinned_bot_ids": _string_list(roster.get("pinned_bot_ids")),
        "excluded_bot_ids": _string_list(roster.get("excluded_bot_ids")),
    }
    collab = merged.get("collaboration")
    if not isinstance(collab, dict):
        collab = {}
    default_collab = DEFAULT_CHANNEL_POLICY["collaboration"]
    merged["collaboration"] = {
        "enabled": _as_policy_bool(collab.get("enabled"), bool(default_collab["enabled"])),
        "max_agents": _int_between(collab.get("max_agents"), 2, 20, int(default_collab["max_agents"])),
        "default_collaborator_visibility": _choice(
            collab.get("default_collaborator_visibility"),
            {"internal", "public"},
            str(default_collab["default_collaborator_visibility"]),
        ),
        "publish_final_summary": _as_policy_bool(
            collab.get("publish_final_summary"),
            bool(default_collab["publish_final_summary"]),
        ),
    }
    return merged


def _as_policy_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return default


def _choice(value: Any, allowed: set[str], default: str) -> str:
    text = str(value or "").strip()
    return text if text in allowed else default


def _int_between(value: Any, minimum: int, maximum: int, default: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, parsed))


def _string_list(value: Any) -> list[str]:
    if isinstance(value, str):
        raw = [item.strip() for item in value.split(",")]
    elif isinstance(value, (list, tuple, set)):
        raw = [str(item).strip() for item in value]
    else:
        raw = []
    seen: set[str] = set()
    result: list[str] = []
    for item in raw:
        if not item or item in seen:
            continue
        seen.add(item)
        result.append(item)
    return result


def load_channel_registry(*, force: bool = False) -> dict[str, dict[str, Any]]:
    global _registry_cache
    now = time.monotonic()
    cached_at, cached = _registry_cache
    if not force and now - cached_at < _CACHE_TTL_SECONDS:
        return cached

    path = _json_path("channel_registry.json")
    if not path.exists():
        _registry_cache = (now, {})
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8") or "{}")
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("Failed to read channel registry %s: %s", path, exc)
        _registry_cache = (now, {})
        return {}

    registry: dict[str, dict[str, Any]] = {}
    if isinstance(raw, dict):
        for channel_id, entry in raw.items():
            if isinstance(entry, dict):
                registry[str(channel_id)] = _coerce_channel_policy(entry.get("policy"))
    _registry_cache = (now, registry)
    return registry


def get_channel_policy(channel_id: str | None) -> dict[str, Any]:
    if not channel_id:
        return dict(DEFAULT_CHANNEL_POLICY)
    return _coerce_channel_policy(load_channel_registry().get(str(channel_id)))


def has_channel_policy(channel_id: str | None) -> bool:
    return bool(channel_id) and str(channel_id) in load_channel_registry()


def record_storm_alert(
    *,
    channel_id: str,
    post_id: str,
    bot_id: str,
    bot_username: str,
    accepted_count: int,
    max_triggers: int,
) -> None:
    if not channel_id:
        return
    path = _json_path("channel_storm_alerts.json")
    try:
        raw = json.loads(path.read_text(encoding="utf-8") or "{}") if path.exists() else {}
    except (OSError, json.JSONDecodeError):
        raw = {}
    if not isinstance(raw, dict):
        raw = {}
    raw[channel_id] = {
        "active": True,
        "timestamp": time.time(),
        "post_id": post_id,
        "bot_id": bot_id,
        "bot_username": bot_username,
        "accepted_count": accepted_count,
        "max_triggers_per_message": max_triggers,
        "reason": "max_triggers_per_message",
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(raw, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(path)


def record_drop_notice(
    *,
    channel_id: str,
    post_id: str,
    bot_id: str,
    bot_username: str,
    code: str,
    message: str,
) -> None:
    if not channel_id:
        return
    path = _json_path("channel_drop_notices.json")
    try:
        raw = json.loads(path.read_text(encoding="utf-8") or "{}") if path.exists() else {}
    except (OSError, json.JSONDecodeError):
        raw = {}
    if not isinstance(raw, dict):
        raw = {}
    raw[channel_id] = {
        "active": True,
        "timestamp": time.time(),
        "post_id": post_id,
        "bot_id": bot_id,
        "bot_username": bot_username,
        "code": code,
        "message": message,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(raw, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(path)
