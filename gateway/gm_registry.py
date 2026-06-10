"""GM Agent disclosure-governance registry helpers."""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Any

from hermes_constants import get_hermes_home

logger = logging.getLogger(__name__)

DEFAULT_GM_CONFIG: dict[str, Any] = {
    "mode": "direct",
    "gm_channel_id": "",
    "regex_rules": [
        {
            "id": "default-sensitive-business",
            "label": "商业敏感信息",
            "pattern": "合同|报价|金额|成本|联系人|手机号|邮箱|API\\s*Key|token|密钥",
            "action": "ask_owner",
            "enabled": True,
        }
    ],
    "models": {
        "small": "",
        "large": "",
    },
    "thresholds": {
        "small_allow_below": 0.25,
        "small_ask_above": 0.65,
    },
}

_CACHE_TTL_SECONDS = 1.0
_registry_cache: tuple[float, dict[str, dict[str, Any]]] = (0.0, {})


def _registry_path() -> Path:
    return get_hermes_home() / "gm_agent_registry.json"


def approvals_path() -> Path:
    return get_hermes_home() / ".gm_approvals"


def _coerce_rule(rule: Any, idx: int) -> dict[str, Any] | None:
    if not isinstance(rule, dict):
        return None
    pattern = str(rule.get("pattern") or "").strip()
    if not pattern:
        return None
    action = str(rule.get("action") or "ask_owner").strip()
    if action not in ("allow", "ask_owner", "deny"):
        action = "ask_owner"
    return {
        "id": str(rule.get("id") or f"rule-{idx}"),
        "label": str(rule.get("label") or pattern[:40]),
        "pattern": pattern,
        "action": action,
        "enabled": bool(rule.get("enabled", True)),
    }


def coerce_gm_config(config: dict[str, Any] | None) -> dict[str, Any]:
    merged = json.loads(json.dumps(DEFAULT_GM_CONFIG, ensure_ascii=False))
    if isinstance(config, dict):
        if str(config.get("mode") or "").strip() in ("direct", "gm_review"):
            merged["mode"] = str(config["mode"]).strip()
        merged["gm_channel_id"] = str(config.get("gm_channel_id") or "").strip()
        models = config.get("models")
        if isinstance(models, dict):
            small = str(models.get("small") or "").strip()
            large = str(models.get("large") or "").strip()
            if small:
                merged["models"]["small"] = small
            if large:
                merged["models"]["large"] = large
        thresholds = config.get("thresholds")
        if isinstance(thresholds, dict):
            for key in ("small_allow_below", "small_ask_above"):
                try:
                    merged["thresholds"][key] = float(thresholds.get(key))
                except (TypeError, ValueError):
                    pass
        rules = config.get("regex_rules")
        if isinstance(rules, list):
            coerced = [_coerce_rule(rule, idx) for idx, rule in enumerate(rules)]
            merged["regex_rules"] = [rule for rule in coerced if rule]
    return merged


def load_gm_registry(*, force: bool = False) -> dict[str, dict[str, Any]]:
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
        logger.warning("Failed to read GM registry %s: %s", path, exc)
        _registry_cache = (now, {})
        return {}

    registry: dict[str, dict[str, Any]] = {}
    if isinstance(raw, dict):
        for bot_id, entry in raw.items():
            registry[str(bot_id)] = coerce_gm_config(entry if isinstance(entry, dict) else None)
    _registry_cache = (now, registry)
    return registry


def get_gm_config(bot_id: str | None) -> dict[str, Any]:
    if not bot_id:
        return coerce_gm_config(None)
    return coerce_gm_config(load_gm_registry().get(str(bot_id)))
