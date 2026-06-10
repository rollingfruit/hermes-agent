"""Shared Agent management registry helpers for Gateway runtime checks."""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Any

from hermes_constants import get_hermes_home

logger = logging.getLogger(__name__)


DEFAULT_AGENT_POLICY: dict[str, Any] = {
    "allow_non_owner_channel_invite": False,
    "allow_non_owner_dm": False,
    "allow_a2a": False,
    "reply_on_all_mentions": False,
    "reply_in_threads": True,
}

AGENT_PROFILE_KEYS = (
    "display_name",
    "description",
    "role",
    "role_tags",
    "capabilities",
    "domains",
    "routing_examples",
)

_CACHE_TTL_SECONDS = 1.0
_registry_cache: tuple[float, dict[str, dict[str, Any]]] = (0.0, {})


def _registry_path() -> Path:
    return get_hermes_home() / "agent_registry.json"


def stop_requests_path() -> Path:
    return get_hermes_home() / ".stop_requests"


def _coerce_policy(policy: dict[str, Any] | None) -> dict[str, Any]:
    merged = dict(DEFAULT_AGENT_POLICY)
    if isinstance(policy, dict):
        for key in DEFAULT_AGENT_POLICY:
            if key in policy:
                merged[key] = policy[key]
    for key in (
        "allow_non_owner_channel_invite",
        "allow_non_owner_dm",
        "allow_a2a",
        "reply_on_all_mentions",
        "reply_in_threads",
    ):
        merged[key] = bool(merged[key])
    return merged


def load_agent_registry(*, force: bool = False) -> dict[str, dict[str, Any]]:
    global _registry_cache
    now = time.monotonic()
    cached_at, cached = _registry_cache
    if not force and now - cached_at < _CACHE_TTL_SECONDS:
        return cached

    path = _registry_path()
    if not path.exists():
        _registry_cache = (now, {})
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8") or "{}")
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("Failed to read agent registry %s: %s", path, exc)
        _registry_cache = (now, {})
        return {}

    registry: dict[str, dict[str, Any]] = {}
    if isinstance(raw, dict):
        for bot_id, entry in raw.items():
            if not isinstance(entry, dict):
                continue
            normalized: dict[str, Any] = {
                "provider": str(entry.get("provider") or "Hermes"),
                "policy": _coerce_policy(entry.get("policy")),
            }
            profile = entry.get("profile") if isinstance(entry.get("profile"), dict) else entry
            for key in AGENT_PROFILE_KEYS:
                value = profile.get(key) if isinstance(profile, dict) else None
                if value is not None:
                    normalized[key] = value
            registry[str(bot_id)] = normalized
    _registry_cache = (now, registry)
    return registry


def get_agent_policy(bot_id: str | None) -> dict[str, Any]:
    if not bot_id:
        return dict(DEFAULT_AGENT_POLICY)
    entry = load_agent_registry().get(str(bot_id), {})
    return _coerce_policy(entry.get("policy") if isinstance(entry, dict) else None)


def get_agent_profile(bot_id: str | None) -> dict[str, Any]:
    if not bot_id:
        return {}
    entry = load_agent_registry().get(str(bot_id), {})
    if not isinstance(entry, dict):
        return {}
    return {key: entry[key] for key in AGENT_PROFILE_KEYS if key in entry}
