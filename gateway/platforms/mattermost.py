"""Mattermost gateway adapter.

Connects to a self-hosted (or cloud) Mattermost instance via its REST API
(v4) and WebSocket for real-time events.  No external Mattermost library
required — uses aiohttp which is already a Hermes dependency.

Environment variables:
    MATTERMOST_URL              Server URL (e.g. https://mm.example.com)
    MATTERMOST_TOKEN            Bot token or personal-access token
    MATTERMOST_ALLOWED_USERS    Comma-separated user IDs
    MATTERMOST_HOME_CHANNEL     Channel ID for cron/notification delivery
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from gateway.config import Platform, PlatformConfig
from gateway.platforms.helpers import MessageDeduplicator
from gateway.platforms.base import (
    BasePlatformAdapter,
    MessageEvent,
    MessageType,
    SendResult,
)
from gateway.agent_registry import get_agent_policy, get_agent_profile
from gateway.channel_policy import (
    get_channel_policy,
    has_channel_policy,
    record_drop_notice,
    record_storm_alert,
)
from gateway.agent_task_ledger import make_task_id, upsert_agent_task
from gateway.collaboration_dispatcher import dispatch_subtasks
from gateway.collaboration_task_store import create_collaboration_task
from gateway.channel_manager import decide_no_mention_route, manager_enabled
from gateway.mention_router import (
    assigned_instruction_for,
    infer_route_decision,
    infer_collaboration_roles,
    parse_all_mentions,
    strip_bot_mentions,
    MentionRoute,
)
from gateway.platforms.smart_office_intent import (
    SMART_OFFICE_PROP,
    detect_smart_office_intent,
    fetch_mattermost_context,
    split_smart_office_envelope,
)

logger = logging.getLogger(__name__)

_TRIGGER_GATE_LOCK: Optional[asyncio.Lock] = None
_TRIGGER_GATE_COUNTS: Dict[str, int] = {}
_TRIGGER_GATE_BOTS: Dict[str, set[str]] = {}
_TRIGGER_GATE_SEEN_AT: Dict[str, float] = {}
_TRIGGER_GATE_TTL_SECONDS = 300.0
_COLLAB_LEADER_LOCK: Optional[asyncio.Lock] = None
_COLLAB_LEADERS: Dict[str, float] = {}
_CGS_SIGNAL_LOCK: Optional[asyncio.Lock] = None
_CGS_SIGNAL_SEEN_AT: Dict[str, float] = {}

# Mattermost post size limit (server default is 16383, but 4000 is the
# practical limit for readable messages — matching OpenClaw's choice).
MAX_POST_LENGTH = 4000

_MATTERMOST_USERNAME_CHARS = r"A-Za-z0-9_.-"

# Channel type codes returned by the Mattermost API.
_CHANNEL_TYPE_MAP = {
    "D": "dm",
    "G": "group",
    "P": "group",   # private channel → treat as group
    "O": "channel",
}


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return False


def _should_publish_collaboration_summary(channel_policy: dict[str, Any]) -> bool:
    collaboration = channel_policy.get("collaboration")
    if isinstance(collaboration, dict) and "publish_final_summary" in collaboration:
        return _as_bool(collaboration.get("publish_final_summary"))
    configured = channel_policy.get("auto_collaboration_summary")
    if configured is not None:
        return _as_bool(configured)
    return _as_bool(os.getenv("HERMES_COLLABORATION_AUTO_SUMMARY", ""))


def _should_enable_smart_office_for_event(
    *,
    message_text: str,
    route_decision: Any,
    metadata: dict[str, Any] | None = None,
) -> bool:
    if metadata and metadata.get("disable_smart_office"):
        return False
    trigger_kind = str(getattr(route_decision, "trigger_kind", "") or "")
    intent = str(getattr(route_decision, "intent", "") or "")
    if trigger_kind in {"collaboration_dispatch", "collaboration_finalizer"}:
        return False
    if trigger_kind == "no_mention_intent" and intent in {"requirement", "bug", "followup"}:
        return False
    return bool(detect_smart_office_intent(message_text))


def _mattermost_mention_regex(pattern: str) -> Optional[re.Pattern[str]]:
    """Return a regex that matches a complete Mattermost mention token."""
    if not pattern or pattern == "@":
        return None
    return re.compile(
        rf"(?<![{_MATTERMOST_USERNAME_CHARS}]){re.escape(pattern)}(?![{_MATTERMOST_USERNAME_CHARS}])",
        re.IGNORECASE,
    )


def _contains_mattermost_mention(message_text: str, pattern: str) -> bool:
    regex = _mattermost_mention_regex(pattern)
    return bool(regex and regex.search(message_text or ""))


def _strip_mattermost_mention(message_text: str, pattern: str) -> str:
    regex = _mattermost_mention_regex(pattern)
    if not regex:
        return message_text
    return regex.sub("", message_text or "")


async def _claim_channel_trigger(
    *,
    channel_id: str,
    post_id: str,
    bot_id: str,
    bot_username: str,
    max_triggers: int,
) -> bool:
    """Reserve one Agent trigger slot for a Mattermost post across bot accounts."""
    global _TRIGGER_GATE_LOCK
    if max_triggers <= 0:
        record_storm_alert(
            channel_id=channel_id,
            post_id=post_id,
            bot_id=bot_id,
            bot_username=bot_username,
            accepted_count=0,
            max_triggers=max_triggers,
        )
        return False
    if _TRIGGER_GATE_LOCK is None:
        _TRIGGER_GATE_LOCK = asyncio.Lock()
    now = asyncio.get_running_loop().time()
    key = f"{channel_id}:{post_id}"
    async with _TRIGGER_GATE_LOCK:
        stale = [
            stale_key
            for stale_key, seen_at in _TRIGGER_GATE_SEEN_AT.items()
            if now - seen_at > _TRIGGER_GATE_TTL_SECONDS
        ]
        for stale_key in stale:
            _TRIGGER_GATE_COUNTS.pop(stale_key, None)
            _TRIGGER_GATE_BOTS.pop(stale_key, None)
            _TRIGGER_GATE_SEEN_AT.pop(stale_key, None)

        claimed_bots = _TRIGGER_GATE_BOTS.setdefault(key, set())
        if bot_id and bot_id in claimed_bots:
            _TRIGGER_GATE_SEEN_AT[key] = now
            return True
        current = _TRIGGER_GATE_COUNTS.get(key, 0)
        if current >= max_triggers:
            record_storm_alert(
                channel_id=channel_id,
                post_id=post_id,
                bot_id=bot_id,
                bot_username=bot_username,
                accepted_count=current,
                max_triggers=max_triggers,
            )
            return False
        _TRIGGER_GATE_COUNTS[key] = current + 1
        if bot_id:
            claimed_bots.add(bot_id)
        _TRIGGER_GATE_SEEN_AT[key] = now
        return True


async def _claim_collaboration_leader(channel_id: str, post_id: str) -> bool:
    """Claim the right to coordinate a multi-Agent post across bot accounts."""
    global _COLLAB_LEADER_LOCK
    if _COLLAB_LEADER_LOCK is None:
        _COLLAB_LEADER_LOCK = asyncio.Lock()
    now = asyncio.get_running_loop().time()
    key = f"{channel_id}:{post_id}"
    async with _COLLAB_LEADER_LOCK:
        stale = [
            stale_key
            for stale_key, seen_at in _COLLAB_LEADERS.items()
            if now - seen_at > _TRIGGER_GATE_TTL_SECONDS
        ]
        for stale_key in stale:
            _COLLAB_LEADERS.pop(stale_key, None)
        if key in _COLLAB_LEADERS:
            return False
        _COLLAB_LEADERS[key] = now
        return True


async def _claim_cgs_signal(post_id: str) -> bool:
    """Reserve one CGS ingestion write for a Mattermost post across bot accounts."""
    global _CGS_SIGNAL_LOCK
    if not post_id:
        return False
    if _CGS_SIGNAL_LOCK is None:
        _CGS_SIGNAL_LOCK = asyncio.Lock()
    now = asyncio.get_running_loop().time()
    async with _CGS_SIGNAL_LOCK:
        stale = [
            stale_key
            for stale_key, seen_at in _CGS_SIGNAL_SEEN_AT.items()
            if now - seen_at > _TRIGGER_GATE_TTL_SECONDS
        ]
        for stale_key in stale:
            _CGS_SIGNAL_SEEN_AT.pop(stale_key, None)
        if post_id in _CGS_SIGNAL_SEEN_AT:
            return False
        _CGS_SIGNAL_SEEN_AT[post_id] = now
        return True

# Reconnect parameters (exponential backoff).
_RECONNECT_BASE_DELAY = 2.0
_RECONNECT_MAX_DELAY = 60.0
_RECONNECT_JITTER = 0.2


def check_mattermost_requirements(config: Optional[PlatformConfig] = None) -> bool:
    """Return True if the Mattermost adapter can be used."""
    accounts = list(getattr(config, "accounts", []) or []) if config else []
    token = (
        getattr(config, "token", None)
        if config is not None
        else os.getenv("MATTERMOST_TOKEN", "")
    )
    token = token or os.getenv("MATTERMOST_TOKEN", "")
    url = (
        (getattr(config, "extra", {}) or {}).get("url", "")
        if config is not None
        else os.getenv("MATTERMOST_URL", "")
    ) or os.getenv("MATTERMOST_URL", "")
    if not token:
        if not any(account.get("token") for account in accounts if isinstance(account, dict)):
            logger.debug("Mattermost: no token configured")
            return False
    if not url:
        if not any(account.get("url") for account in accounts if isinstance(account, dict)):
            logger.warning("Mattermost: URL not configured")
            return False
    try:
        import aiohttp  # noqa: F401
        return True
    except ImportError:
        logger.warning("Mattermost: aiohttp not installed")
        return False


def _copy_platform_config(config: PlatformConfig) -> PlatformConfig:
    return PlatformConfig(
        enabled=config.enabled,
        token=config.token,
        api_key=config.api_key,
        home_channel=config.home_channel,
        accounts=list(config.accounts or []),
        reply_to_mode=config.reply_to_mode,
        extra=dict(config.extra or {}),
    )


def _normalize_user_id_list(value: Any) -> List[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [item.strip() for item in value.split(",") if item.strip()]
    if isinstance(value, (list, tuple, set)):
        return [str(item).strip() for item in value if str(item).strip()]
    return [str(value).strip()] if str(value).strip() else []


class MattermostAdapter(BasePlatformAdapter):
    """Gateway adapter for Mattermost (self-hosted or cloud)."""

    def __init__(self, config: PlatformConfig, account_config: Optional[Dict[str, Any]] = None):
        account_config = dict(account_config or {})
        if account_config:
            config = _copy_platform_config(config)
            config.token = account_config.get("token") or config.token
            if account_config.get("url"):
                config.extra["url"] = account_config["url"]
            for key in (
                "bot_name",
                "bot_display_name",
                "allowed_user_id",
                "allowed_user_ids",
                "personal_channel_id",
                "personal_channel_name",
                "gm_channel_id",
                "gm_channel_name",
                "reply_mode",
                "provider",
                "managed_agent_id",
                "managed_runtime_id",
                "managed_workspace_id",
            ):
                if key in account_config:
                    config.extra[key] = account_config[key]

        super().__init__(config, Platform.MATTERMOST)

        self._base_url: str = (
            config.extra.get("url", "")
            or os.getenv("MATTERMOST_URL", "")
        ).rstrip("/")
        self._token: str = config.token or os.getenv("MATTERMOST_TOKEN", "")

        self._bot_user_id: str = ""
        self._bot_username: str = ""
        self._configured_bot_id: str = str(account_config.get("bot_id") or "")
        self._account_name: str = str(
            account_config.get("bot_name")
            or config.extra.get("bot_name")
            or ""
        )
        self._allowed_user_ids = set(_normalize_user_id_list(
            account_config.get("allowed_user_ids")
            or config.extra.get("allowed_user_ids")
        ))
        single_allowed_user = (
            account_config.get("allowed_user_id")
            or config.extra.get("allowed_user_id")
            or ""
        )
        if single_allowed_user:
            self._allowed_user_ids.add(str(single_allowed_user).strip())
        self._personal_channel_id = str(
            account_config.get("personal_channel_id")
            or config.extra.get("personal_channel_id")
            or ""
        ).strip()
        self._personal_channel_name = str(
            account_config.get("personal_channel_name")
            or config.extra.get("personal_channel_name")
            or ""
        ).strip()
        self._gm_channel_id = str(
            account_config.get("gm_channel_id")
            or config.extra.get("gm_channel_id")
            or ""
        ).strip()
        self._gm_channel_name = str(
            account_config.get("gm_channel_name")
            or config.extra.get("gm_channel_name")
            or ""
        ).strip()
        self._provider = str(
            account_config.get("provider")
            or config.extra.get("provider")
            or "hermes"
        ).strip().lower()
        self._managed_agent_id = str(
            account_config.get("managed_agent_id")
            or config.extra.get("managed_agent_id")
            or ""
        ).strip()
        self._managed_runtime_id = str(
            account_config.get("managed_runtime_id")
            or config.extra.get("managed_runtime_id")
            or ""
        ).strip()
        self._managed_workspace_id = str(
            account_config.get("managed_workspace_id")
            or config.extra.get("managed_workspace_id")
            or ""
        ).strip()

        # aiohttp session + websocket handle
        self._session: Any = None  # aiohttp.ClientSession
        self._ws: Any = None       # aiohttp.ClientWebSocketResponse
        self._ws_task: Optional[asyncio.Task] = None
        self._reconnect_task: Optional[asyncio.Task] = None
        self._cgs_poll_task: Optional[asyncio.Task] = None
        self._closing = False

        # Reply mode: "thread" to nest replies, "off" for flat messages.
        self._reply_mode: str = (
            config.extra.get("reply_mode", "")
            or os.getenv("MATTERMOST_REPLY_MODE", "off")
        ).lower()

        # Dedup cache (prevent reprocessing)
        self._dedup = MessageDeduplicator()
        self._user_is_bot_cache: Dict[str, bool] = {}
        self._thread_follow_cache: Dict[str, bool] = {}
        self._multi_parent: Optional["MultiMattermostAdapter"] = None
        self._cgs_url: str = (
            str(config.extra.get("context_governance_url") or "")
            or str(config.extra.get("cgs_url") or "")
            or os.getenv("CONTEXT_GOVERNANCE_URL", "")
            or os.getenv("CGS_URL", "")
        ).strip().rstrip("/")
        self._cgs_enabled: bool = _as_bool(
            config.extra.get("context_governance_enabled")
            if "context_governance_enabled" in config.extra
            else os.getenv("CONTEXT_GOVERNANCE_ENABLED", "false")
        ) and bool(self._cgs_url)
        self._cgs_sync_unmentioned_messages: bool = _as_bool(
            config.extra.get("cgs_sync_unmentioned_messages")
            if "cgs_sync_unmentioned_messages" in config.extra
            else os.getenv("CGS_SYNC_UNMENTIONED_MESSAGES", "false")
        )
        self._cgs_owns_image_recognition: bool = _as_bool(
            config.extra.get("cgs_owns_image_recognition")
            if "cgs_owns_image_recognition" in config.extra
            else os.getenv("CGS_OWNS_IMAGE_RECOGNITION", "false")
        )
        self._cgs_owns_document_extraction: bool = _as_bool(
            config.extra.get("cgs_owns_document_extraction")
            if "cgs_owns_document_extraction" in config.extra
            else os.getenv("CGS_OWNS_DOCUMENT_EXTRACTION", "false")
        )
        try:
            self._cgs_ocr_wait_seconds = float(
                config.extra.get("cgs_ocr_wait_seconds")
                if "cgs_ocr_wait_seconds" in config.extra
                else os.getenv("CGS_OCR_WAIT_SECONDS", "0")
            )
        except (TypeError, ValueError):
            self._cgs_ocr_wait_seconds = 0.0
        try:
            self._cgs_ocr_poll_interval = float(
                config.extra.get("cgs_ocr_poll_interval")
                if "cgs_ocr_poll_interval" in config.extra
                else os.getenv("CGS_OCR_POLL_INTERVAL", "0.5")
            )
        except (TypeError, ValueError):
            self._cgs_ocr_poll_interval = 0.5
        if self._cgs_ocr_poll_interval <= 0:
            self._cgs_ocr_poll_interval = 0.5
        self._cgs_context_by_reply_to: Dict[str, Dict[str, Any]] = {}
        self._cgs_context_by_thread: Dict[str, Dict[str, Any]] = {}
        self._cgs_poll_seen: Dict[str, float] = {}
        self._cgs_poll_unmentioned_messages: bool = _as_bool(
            config.extra.get("cgs_poll_unmentioned_messages")
            if "cgs_poll_unmentioned_messages" in config.extra
            else os.getenv("CGS_POLL_UNMENTIONED_MESSAGES", "false")
        )
        try:
            self._cgs_poll_interval = float(
                config.extra.get("cgs_poll_interval")
                if "cgs_poll_interval" in config.extra
                else os.getenv("CGS_POLL_INTERVAL", "5")
            )
        except (TypeError, ValueError):
            self._cgs_poll_interval = 5.0
        if self._cgs_poll_interval < 1:
            self._cgs_poll_interval = 1.0
        try:
            self._cgs_poll_per_page = int(
                config.extra.get("cgs_poll_per_page")
                if "cgs_poll_per_page" in config.extra
                else os.getenv("CGS_POLL_PER_PAGE", "12")
            )
        except (TypeError, ValueError):
            self._cgs_poll_per_page = 12
        self._cgs_poll_per_page = max(1, min(self._cgs_poll_per_page, 60))
        try:
            self._cgs_poll_channel_limit = int(
                config.extra.get("cgs_poll_channel_limit")
                if "cgs_poll_channel_limit" in config.extra
                else os.getenv("CGS_POLL_CHANNEL_LIMIT", "80")
            )
        except (TypeError, ValueError):
            self._cgs_poll_channel_limit = 80
        self._cgs_poll_channel_limit = max(1, self._cgs_poll_channel_limit)

    # ------------------------------------------------------------------
    # HTTP helpers
    # ------------------------------------------------------------------

    def _headers(self) -> Dict[str, str]:
        return {
            "Authorization": f"Bearer {self._token}",
            "Content-Type": "application/json",
        }

    @property
    def name(self) -> str:
        if self._bot_username:
            return f"Mattermost(@{self._bot_username})"
        if self._account_name:
            return f"Mattermost(@{self._account_name})"
        return "Mattermost"

    async def _api_get(self, path: str) -> Dict[str, Any]:
        """GET /api/v4/{path}."""
        import aiohttp
        url = f"{self._base_url}/api/v4/{path.lstrip('/')}"
        try:
            async with self._session.get(url, headers=self._headers(), timeout=aiohttp.ClientTimeout(total=30)) as resp:
                if resp.status >= 400:
                    body = await resp.text()
                    logger.error("MM API GET %s → %s: %s", path, resp.status, body[:200])
                    return {}
                return await resp.json()
        except aiohttp.ClientError as exc:
            logger.error("MM API GET %s network error: %s", path, exc)
            return {}

    async def _is_bot_user(self, user_id: str) -> bool:
        if not user_id:
            return False
        if user_id in self._user_is_bot_cache:
            return self._user_is_bot_cache[user_id]
        if self._session is None:
            self._user_is_bot_cache[user_id] = False
            return False
        try:
            user = await self._api_get(f"users/{user_id}")
        except Exception as exc:
            logger.debug("Could not resolve Mattermost user %s as bot: %s", user_id, exc)
            user = {}
        is_bot = bool(user.get("is_bot")) if isinstance(user, dict) else False
        self._user_is_bot_cache[user_id] = is_bot
        return is_bot

    async def _dispatch_multica_bridge(
        self,
        *,
        channel_id: str,
        thread_id: str,
        post_id: str,
        sender_id: str,
        sender_name: str,
        message_text: str,
    ) -> bool:
        if not (self._managed_agent_id and self._managed_runtime_id and self._managed_workspace_id):
            logger.error("Mattermost: multica account @%s missing managed ids", self._account_name)
            return False
        bridge_url = os.getenv(
            "HERMES_MULTICA_BRIDGE_URL",
            "http://127.0.0.1:8651/managed/bridge/message",
        ).strip()
        bridge_token = os.getenv("HERMES_INTERNAL_BRIDGE_TOKEN", "").strip()
        if not bridge_url or not bridge_token:
            logger.error("Mattermost: multica bridge env is not configured")
            return False
        import aiohttp
        bot_user_id = self._bot_user_id or self._configured_bot_id or self._bot_username or self._account_name
        channel = await self._api_get(f"channels/{channel_id}") if channel_id else {}
        payload = {
            "event_id": f"{post_id}:{bot_user_id}",
            "team_id": str(channel.get("team_id") or ""),
            "bot_id": bot_user_id,
            "bot_username": self._bot_username or self._account_name,
            "agent_id": self._managed_agent_id,
            "runtime_id": self._managed_runtime_id,
            "workspace_id": self._managed_workspace_id,
            "channel_id": channel_id,
            "root_post_id": thread_id or post_id,
            "thread_id": thread_id,
            "post_id": post_id,
            "sender_id": sender_id,
            "sender_name": sender_name,
            "message": message_text,
            "bot_token": self._token,
        }
        try:
            async with self._session.post(
                bridge_url,
                headers={
                    "Authorization": f"Bearer {bridge_token}",
                    "Content-Type": "application/json",
                },
                json=payload,
                timeout=aiohttp.ClientTimeout(total=30),
            ) as resp:
                raw = await resp.text()
                if resp.status >= 400:
                    logger.error("Mattermost: multica bridge failed HTTP %s: %s", resp.status, raw[:500])
                    return False
                logger.info("Mattermost: multica bridge queued post=%s response=%s", post_id, raw[:500])
                return True
        except Exception as exc:  # noqa: BLE001
            logger.error("Mattermost: multica bridge request failed: %s", exc)
            return False

    async def _api_post(
        self, path: str, payload: Any
    ) -> Any:
        """POST /api/v4/{path} with JSON body."""
        import aiohttp
        url = f"{self._base_url}/api/v4/{path.lstrip('/')}"
        try:
            async with self._session.post(
                url, headers=self._headers(), json=payload,
                timeout=aiohttp.ClientTimeout(total=30)
            ) as resp:
                if resp.status >= 400:
                    body = await resp.text()
                    logger.error(
                        "MM API POST %s → %s payload=%s error=%s",
                        path,
                        resp.status,
                        {
                            key: payload.get(key)
                            for key in ("channel_id", "root_id", "props")
                            if isinstance(payload, dict) and key in payload
                        },
                        body[:300],
                    )
                    return {}
                return await resp.json()
        except aiohttp.ClientError as exc:
            logger.error("MM API POST %s network error: %s", path, exc)
            return {}

    async def _api_put(
        self, path: str, payload: Dict[str, Any]
    ) -> Dict[str, Any]:
        """PUT /api/v4/{path} with JSON body."""
        import aiohttp
        url = f"{self._base_url}/api/v4/{path.lstrip('/')}"
        try:
            async with self._session.put(
                url, headers=self._headers(), json=payload
            ) as resp:
                if resp.status >= 400:
                    body = await resp.text()
                    logger.error("MM API PUT %s → %s: %s", path, resp.status, body[:200])
                    return {}
                return await resp.json()
        except aiohttp.ClientError as exc:
            logger.error("MM API PUT %s network error: %s", path, exc)
            return {}

    async def _upload_file(
        self, channel_id: str, file_data: bytes, filename: str, content_type: str = "application/octet-stream"
    ) -> Optional[str]:
        """Upload a file and return its file ID, or None on failure."""
        import aiohttp

        url = f"{self._base_url}/api/v4/files"
        form = aiohttp.FormData()
        form.add_field("channel_id", channel_id)
        form.add_field(
            "files",
            file_data,
            filename=filename,
            content_type=content_type,
        )
        headers = {"Authorization": f"Bearer {self._token}"}
        async with self._session.post(url, headers=headers, data=form, timeout=aiohttp.ClientTimeout(total=60)) as resp:
            if resp.status >= 400:
                body = await resp.text()
                logger.error("MM file upload → %s: %s", resp.status, body[:200])
                return None
            data = await resp.json()
            infos = data.get("file_infos", [])
            return infos[0]["id"] if infos else None

    async def _cgs_post(self, path: str, payload: Dict[str, Any]) -> Optional[Any]:
        if not (self._cgs_enabled and self._session and self._cgs_url):
            return None
        import aiohttp

        url = f"{self._cgs_url}/{path.lstrip('/')}"
        try:
            async with self._session.post(
                url,
                headers={"Content-Type": "application/json"},
                json=payload,
                timeout=aiohttp.ClientTimeout(total=30),
            ) as resp:
                raw = await resp.text()
                if resp.status >= 400:
                    logger.warning("CGS POST %s -> HTTP %s: %s", path, resp.status, raw[:500])
                    return None
                if not raw.strip():
                    return {}
                try:
                    return json.loads(raw)
                except json.JSONDecodeError:
                    return {"raw": raw}
        except Exception as exc:  # noqa: BLE001
            logger.warning("CGS POST %s failed: %s", path, exc)
            return None

    def _mattermost_create_at_to_iso(self, create_at: Any) -> str:
        try:
            millis = int(create_at or 0)
        except (TypeError, ValueError):
            millis = 0
        if millis > 0:
            return datetime.fromtimestamp(millis / 1000, tz=timezone.utc).isoformat()
        return datetime.now(timezone.utc).isoformat()

    def _cgs_is_supported_document(self, filename: str, mime_type: str) -> bool:
        ext = Path(filename or "").suffix.lower()
        if ext in {".pdf", ".docx", ".xlsx", ".txt", ".md", ".markdown", ".csv", ".json"}:
            return True
        return mime_type in {
            "application/pdf",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            "text/plain",
            "text/markdown",
            "text/csv",
            "application/json",
        }

    def _cgs_artifact_from_file_info(self, file_info: Dict[str, Any], local_path: str) -> Optional[Dict[str, Any]]:
        file_id = str(file_info.get("id") or "")
        filename = str(file_info.get("name") or f"file_{file_id}")
        mime_type = str(file_info.get("mime_type") or "application/octet-stream")
        if not file_id or not local_path:
            return None
        if mime_type.startswith("image/"):
            artifact_type = "image"
            status_fields = {"ocr_status": "pending"}
        elif self._cgs_is_supported_document(filename, mime_type):
            artifact_type = "document"
            status_fields = {"extraction_status": "pending"}
        else:
            return None
        return {
            "artifact_id": file_id,
            "artifact_type": artifact_type,
            "source_post_id": "",
            "filename": filename,
            "mime_type": mime_type,
            "content_ref": {
                "type": "local_file",
                "uri": local_path,
                "metadata": {
                    "mattermost_file_id": file_id,
                    "downloaded_by": "mattermost_adapter",
                },
            },
            "sensitivity": "normal",
            **status_fields,
        }

    async def _cgs_collect_file_infos(self, file_ids: List[str]) -> List[Dict[str, Any]]:
        if not file_ids:
            return []
        import aiohttp
        from gateway.platforms.base import cache_document_from_bytes, cache_image_from_bytes

        artifacts: List[Dict[str, Any]] = []
        for fid in file_ids:
            try:
                file_info = await self._api_get(f"files/{fid}/info")
                if not file_info:
                    continue
                filename = str(file_info.get("name") or f"file_{fid}")
                ext = Path(filename).suffix or ""
                mime_type = str(file_info.get("mime_type") or "application/octet-stream")
                if not (mime_type.startswith("image/") or self._cgs_is_supported_document(filename, mime_type)):
                    continue
                dl_url = f"{self._base_url}/api/v4/files/{fid}"
                async with self._session.get(
                    dl_url,
                    headers={"Authorization": f"Bearer {self._token}"},
                    timeout=aiohttp.ClientTimeout(total=30),
                ) as resp:
                    if resp.status >= 400:
                        logger.warning("CGS: failed to download file %s: HTTP %s", fid, resp.status)
                        continue
                    file_data = await resp.read()
                if mime_type.startswith("image/"):
                    local_path = cache_image_from_bytes(file_data, ext or ".png")
                else:
                    local_path = cache_document_from_bytes(file_data, filename)
                artifact = self._cgs_artifact_from_file_info(file_info, local_path)
                if artifact:
                    artifacts.append(artifact)
            except Exception as exc:  # noqa: BLE001
                logger.warning("CGS: error preparing artifact %s: %s", fid, exc)
        return artifacts

    async def _cgs_signal_message(
        self,
        *,
        post: Dict[str, Any],
        team_id: str,
        message_text: str,
        sender_id: str,
        sender_name: str,
        should_sync: bool,
    ) -> None:
        if not (self._cgs_enabled and should_sync):
            return
        post_id = str(post.get("id") or "")
        channel_id = str(post.get("channel_id") or "")
        root_id = str(post.get("root_id") or post_id)
        artifacts = await self._cgs_collect_file_infos(list(post.get("file_ids") or []))
        for artifact in artifacts:
            artifact["source_post_id"] = post_id
        payload = {
            "post_id": post_id,
            "team_id": team_id,
            "channel_id": channel_id,
            "root_id": root_id,
            "thread_id": root_id,
            "user_id": sender_id,
            "username": sender_name,
            "text": message_text or "",
            "created_at": self._mattermost_create_at_to_iso(post.get("create_at")),
            "attachments": artifacts,
            "sensitivity": "normal",
            "metadata": {
                "source": "mattermost",
                "bot_id": self._bot_user_id or self._configured_bot_id,
                "bot_username": self._bot_username or self._account_name,
                "sync_unmentioned": self._cgs_sync_unmentioned_messages,
            },
        }
        result = await self._cgs_post("/v1/signals/im.message_arrived", payload)
        if result is not None:
            logger.info(
                "CGS: synced Mattermost post=%s channel=%s artifacts=%s accepted=%s",
                post_id,
                channel_id,
                len(artifacts),
                result.get("accepted") if isinstance(result, dict) else None,
            )

    async def _cgs_signal_message_once(self, **kwargs: Any) -> None:
        post = kwargs.get("post") or {}
        post_id = str(post.get("id") or "")
        if not (self._cgs_enabled and kwargs.get("should_sync") and post_id):
            return
        if not await _claim_cgs_signal(post_id):
            return
        await self._cgs_signal_message(**kwargs)

    def _cgs_poll_account_allowed(self) -> bool:
        configured = (
            os.getenv("CGS_POLL_BOT_USERNAME", "")
            or os.getenv("CGS_POLL_ACCOUNT", "")
        ).strip().lstrip("@")
        if not configured:
            return True
        return configured in {
            str(self._bot_username or "").strip().lstrip("@"),
            str(self._account_name or "").strip().lstrip("@"),
            str(self._bot_user_id or "").strip(),
        }

    async def _cgs_username_for_user(self, user_id: str) -> str:
        if not user_id:
            return ""
        user = await self._api_get(f"users/{user_id}")
        if isinstance(user, dict):
            return str(user.get("username") or user.get("nickname") or user_id)
        return user_id

    async def _cgs_poll_unmentioned_loop(self) -> None:
        logger.info(
            "CGS: starting Mattermost poll sync bot=@%s interval=%.1fs per_page=%d channel_limit=%d",
            self._bot_username or self._account_name,
            self._cgs_poll_interval,
            self._cgs_poll_per_page,
            self._cgs_poll_channel_limit,
        )
        while not self._closing:
            try:
                await self._cgs_poll_unmentioned_once()
            except asyncio.CancelledError:
                return
            except Exception as exc:  # noqa: BLE001
                logger.warning("CGS: Mattermost poll sync failed: %s", exc)
            await asyncio.sleep(self._cgs_poll_interval)

    async def _cgs_poll_unmentioned_once(self) -> None:
        if not (self._cgs_enabled and self._cgs_poll_unmentioned_messages and self._session):
            return
        channels = await self._api_get("users/me/channels")
        if not isinstance(channels, list):
            return
        channels = channels[: self._cgs_poll_channel_limit]
        for channel in channels:
            if not isinstance(channel, dict):
                continue
            channel_id = str(channel.get("id") or "")
            if not channel_id:
                continue
            posts_payload = await self._api_get(
                f"channels/{channel_id}/posts?page=0&per_page={self._cgs_poll_per_page}"
            )
            posts_by_id = posts_payload.get("posts") if isinstance(posts_payload, dict) else {}
            order = posts_payload.get("order") if isinstance(posts_payload, dict) else []
            if not isinstance(posts_by_id, dict) or not isinstance(order, list):
                continue
            for post_id in reversed([str(pid) for pid in order if str(pid) in posts_by_id]):
                if post_id in self._cgs_poll_seen:
                    continue
                post = posts_by_id.get(post_id)
                if not isinstance(post, dict):
                    continue
                self._cgs_poll_seen[post_id] = asyncio.get_running_loop().time()
                if len(self._cgs_poll_seen) > 2000:
                    cutoff = asyncio.get_running_loop().time() - 3600
                    self._cgs_poll_seen = {
                        pid: seen_at
                        for pid, seen_at in self._cgs_poll_seen.items()
                        if seen_at >= cutoff
                    }
                if post.get("user_id") == self._bot_user_id or post.get("type"):
                    continue
                sender_id = str(post.get("user_id") or "")
                sender_name = await self._cgs_username_for_user(sender_id)
                await self._cgs_signal_message_once(
                    post=post,
                    team_id=str(channel.get("team_id") or ""),
                    message_text=str(post.get("message") or ""),
                    sender_id=sender_id,
                    sender_name=sender_name,
                    should_sync=True,
                )

    async def _cgs_context_package(
        self,
        *,
        post: Dict[str, Any],
        team_id: str,
        channel_id: str,
        thread_id: str,
        sender_id: str,
        message_text: str,
    ) -> Optional[Dict[str, Any]]:
        if not self._cgs_enabled:
            return None
        payload = {
            "team_id": team_id,
            "channel_id": channel_id,
            "root_id": thread_id,
            "thread_id": thread_id,
            "trigger_post_id": str(post.get("id") or ""),
            "requester_user_id": sender_id,
            "agent_id": self._bot_user_id or self._configured_bot_id or self._bot_username or self._account_name,
            "agent_role": self._account_name or self._bot_username,
            "language": "zh-CN",
            "prompt": message_text or "",
            "topic": message_text or "",
            "token_budget": 8000,
            "channel_context_limit": 24,
        }
        result = await self._cgs_post("/v1/context/package", payload)
        return result if isinstance(result, dict) and result.get("package_id") else None

    def _cgs_pending_ocr_artifacts(self, package: Dict[str, Any]) -> List[Dict[str, Any]]:
        pending: List[Dict[str, Any]] = []
        for artifact in package.get("artifacts") or []:
            if not isinstance(artifact, dict):
                continue
            if artifact.get("artifact_type") == "image" and artifact.get("ocr_status") in {"pending", "queued", "running"}:
                pending.append(artifact)
            if artifact.get("artifact_type") == "document" and artifact.get("extraction_status") in {"pending", "queued", "running"}:
                pending.append(artifact)
        return pending

    def _cgs_package_has_pending_ocr(self, package: Dict[str, Any]) -> bool:
        return bool(self._cgs_pending_ocr_artifacts(package))

    async def _cgs_context_package_with_ocr_wait(
        self,
        *,
        post: Dict[str, Any],
        team_id: str,
        channel_id: str,
        thread_id: str,
        sender_id: str,
        message_text: str,
    ) -> Optional[Dict[str, Any]]:
        package = await self._cgs_context_package(
            post=post,
            team_id=team_id,
            channel_id=channel_id,
            thread_id=thread_id,
            sender_id=sender_id,
            message_text=message_text,
        )
        if not package or self._cgs_ocr_wait_seconds <= 0:
            return package
        deadline = asyncio.get_running_loop().time() + self._cgs_ocr_wait_seconds
        while package and self._cgs_package_has_pending_ocr(package) and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(self._cgs_ocr_poll_interval)
            refreshed = await self._cgs_context_package(
                post=post,
                team_id=team_id,
                channel_id=channel_id,
                thread_id=thread_id,
                sender_id=sender_id,
                message_text=message_text,
            )
            if isinstance(refreshed, dict):
                package = refreshed
        return package

    async def _cgs_govern_reply(
        self,
        *,
        reply_text: str,
        context_package: Optional[Dict[str, Any]],
    ) -> tuple[bool, str]:
        if not (self._cgs_enabled and context_package):
            return True, reply_text
        result = await self._cgs_post(
            "/v1/reply/govern",
            {"reply_text": reply_text, "context_package": context_package},
        )
        if not isinstance(result, dict):
            return True, reply_text
        approved = bool(result.get("approved", True))
        governed_text = str(result.get("reply_text") or reply_text)
        return approved, governed_text

    def _format_cgs_context_for_prompt(self, package: Optional[Dict[str, Any]]) -> str:
        if not package:
            return ""
        lines = [
            "[CGS_CONTEXT_PACKAGE]",
            f"package_id: {package.get('package_id')}",
            "Use this governed Mattermost context before answering. Prefer recognized artifact text over guessing.",
        ]
        thread = package.get("thread_context") or {}
        root_post = thread.get("root_post") if isinstance(thread, dict) else None
        if isinstance(root_post, dict) and root_post.get("text"):
            lines.append(f"root_post: {root_post.get('username') or root_post.get('user_id')}: {root_post.get('text')}")
        replies = thread.get("replies") if isinstance(thread, dict) else []
        if replies:
            lines.append("thread_replies:")
            for item in replies[-12:]:
                if isinstance(item, dict) and item.get("text"):
                    lines.append(f"- {item.get('username') or item.get('user_id')}: {item.get('text')}")
        artifacts = package.get("artifacts") or []
        if artifacts:
            lines.append("artifacts:")
            for artifact in artifacts:
                if not isinstance(artifact, dict):
                    continue
                status = artifact.get("ocr_status") or artifact.get("extraction_status") or ""
                text = artifact.get("extracted_text") or artifact.get("text") or artifact.get("visual_summary") or ""
                if text:
                    text = str(text)
                    if len(text) > 6000:
                        text = text[:6000] + "...[truncated]"
                lines.append(
                    f"- {artifact.get('filename') or artifact.get('artifact_id')} "
                    f"type={artifact.get('artifact_type')} status={status}\n{text}"
                )
        channel = package.get("channel_context") or {}
        retrieved = channel.get("retrieved_items") if isinstance(channel, dict) else []
        if retrieved:
            lines.append("channel_retrieved_items:")
            for item in retrieved[:8]:
                if isinstance(item, dict) and item.get("text"):
                    lines.append(f"- {item.get('username') or item.get('user_id')}: {item.get('text')}")
        hints = package.get("evaluation_hints") or {}
        if isinstance(hints, dict) and hints.get("required_facts"):
            lines.append(f"required_facts: {json.dumps(hints.get('required_facts'), ensure_ascii=False)}")
        lines.append("[/CGS_CONTEXT_PACKAGE]")
        return "\n".join(lines)

    # ------------------------------------------------------------------
    # Required overrides
    # ------------------------------------------------------------------

    async def connect(self) -> bool:
        """Connect to Mattermost and start the WebSocket listener."""
        import aiohttp

        if not self._base_url or not self._token:
            logger.error("Mattermost: URL or token not configured")
            return False

        self._session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=30)
        )
        self._closing = False

        # Verify credentials and fetch bot identity.
        me = await self._api_get("users/me")
        if not me or "id" not in me:
            logger.error("Mattermost: failed to authenticate — check MATTERMOST_TOKEN and MATTERMOST_URL")
            await self._session.close()
            return False

        self._bot_user_id = me["id"]
        self._bot_username = me.get("username", "")
        if self._configured_bot_id and self._configured_bot_id != self._bot_user_id:
            logger.warning(
                "Mattermost: configured bot_id %s does not match authenticated user %s",
                self._configured_bot_id,
                self._bot_user_id,
            )
        logger.info(
            "Mattermost: authenticated as @%s (%s) on %s",
            self._bot_username,
            self._bot_user_id,
            self._base_url,
        )

        # Start WebSocket in background.
        self._ws_task = asyncio.create_task(self._ws_loop())
        if (
            self._cgs_enabled
            and self._cgs_poll_unmentioned_messages
            and self._cgs_sync_unmentioned_messages
            and self._cgs_poll_account_allowed()
        ):
            self._cgs_poll_task = asyncio.create_task(self._cgs_poll_unmentioned_loop())
        self._mark_connected()
        return True

    async def disconnect(self) -> None:
        """Disconnect from Mattermost."""
        self._closing = True

        if self._ws_task and not self._ws_task.done():
            self._ws_task.cancel()
            try:
                await self._ws_task
            except (asyncio.CancelledError, Exception):
                pass

        if self._reconnect_task and not self._reconnect_task.done():
            self._reconnect_task.cancel()

        if self._cgs_poll_task and not self._cgs_poll_task.done():
            self._cgs_poll_task.cancel()
            try:
                await self._cgs_poll_task
            except (asyncio.CancelledError, Exception):
                pass

        if self._ws:
            await self._ws.close()
            self._ws = None

        if self._session and not self._session.closed:
            await self._session.close()

        logger.info("Mattermost: disconnected")

    async def send(
        self,
        chat_id: str,
        content: str,
        reply_to: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> SendResult:
        """Send a message (or multiple chunks) to a channel."""
        if not content:
            return SendResult(success=True)

        context_package = None
        if isinstance(metadata, dict):
            context_package = metadata.get("context_package")
            reply_key = str(reply_to or metadata.get("thread_id") or "")
            if context_package is None and reply_key:
                context_package = self._cgs_context_by_reply_to.get(reply_key) or self._cgs_context_by_thread.get(reply_key)
        approved, governed_content = await self._cgs_govern_reply(
            reply_text=content,
            context_package=context_package if isinstance(context_package, dict) else None,
        )
        if not approved:
            logger.warning(
                "CGS: reply governance rejected bot=@%s channel=%s reply_to=%s",
                self._bot_username or self._account_name,
                chat_id,
                reply_to,
            )
            return SendResult(success=False, error="CGS reply governance rejected response")
        content = governed_content

        formatted = self.format_message(content)
        allow_smart_office_cards = bool(
            isinstance(metadata, dict)
            and metadata.get("smart_office_intent")
        )
        clean_formatted, smart_office_envelope = split_smart_office_envelope(formatted)
        if smart_office_envelope:
            formatted = clean_formatted
            if not allow_smart_office_cards:
                logger.info(
                    "[SmartOffice:JSON_Extract] envelope stripped without card render because request was not smart-office intent"
                )
        chunks = self.truncate_message(formatted, MAX_POST_LENGTH)

        last_id = None
        metadata_thread_id = None
        metadata_props = None
        if isinstance(metadata, dict):
            metadata_thread_id = metadata.get("thread_id")
            if isinstance(metadata.get("props"), dict):
                metadata_props = metadata["props"]
        for chunk in chunks:
            payload: Dict[str, Any] = {
                "channel_id": chat_id,
                "message": chunk,
            }
            if metadata_props:
                payload["props"] = metadata_props
            if smart_office_envelope and allow_smart_office_cards:
                props = dict(payload.get("props") or {})
                props[SMART_OFFICE_PROP] = smart_office_envelope
                payload["props"] = props
            # Thread support: metadata thread_id is the canonical root post ID
            # for incoming threaded messages. reply_to remains a compatibility
            # fallback for callers using the older adapter contract.
            if metadata_thread_id:
                payload["root_id"] = str(metadata_thread_id)
            elif reply_to and self._reply_mode == "thread":
                payload["root_id"] = reply_to

            data = await self._api_post("posts", payload)
            if not data or "id" not in data:
                logger.error(
                    "Mattermost: send-failed bot=@%s(%s) channel=%s root=%s reply_to=%s",
                    self._bot_username or self._account_name,
                    self._bot_user_id,
                    chat_id,
                    payload.get("root_id"),
                    reply_to,
                )
                return SendResult(success=False, error="Failed to create post")
            last_id = data["id"]

        return SendResult(success=True, message_id=last_id)

    async def send_gm_review_card(self, chat_id: str, review: Dict[str, Any]) -> SendResult:
        review_id = str(review.get("id") or "")
        source_channel = str(review.get("source_channel_name") or review.get("source_channel_id") or "未知频道")
        requester = str(review.get("request_user_name") or review.get("request_user_id") or "未知用户")
        original = str(review.get("original_message") or "")
        suggested = str(review.get("suggested_response") or "")
        reason = str((review.get("review") or {}).get("reason") or "需要 Owner 确认披露边界")
        layer = str((review.get("review") or {}).get("layer") or "gm")
        risk = (review.get("review") or {}).get("risk", 0)
        source_context_line = "原消息没有可跳转的上下文链接。"
        action_url = (os.getenv("HERMES_GM_ACTION_URL") or "").strip()
        public_base = (
            os.getenv("HERMES_PUBLIC_BASE_URL")
            or os.getenv("MATTERMOST_PUBLIC_URL")
            or os.getenv("MM_SITE_URL")
            or ""
        ).strip().rstrip("/")
        if review_id:
            context_path = f"/api/hermes/gm/context/{review_id}"
            context_link = f"{public_base}{context_path}" if public_base else context_path
            source_context_line = f"[查看原消息上下文]({context_link})"
        if not action_url:
            if public_base:
                action_url = f"{public_base}/api/hermes/gm/actions"
            else:
                action_url = "http://127.0.0.1:8643/api/hermes/gm/actions"
        props = {
            "attachments": [
                {
                    "color": "#f59e0b",
                    "pretext": "GM Agent 需要你确认这次 Agent 披露是否允许",
                    "title": f"来自 {source_channel} 的 @{self._bot_username or self._account_name} 调用",
                    "text": (
                        f"**触发用户**：@{requester}\n\n"
                        f"**原始发言**：\n> {original[:900]}\n\n"
                        f"**Hermes 建议回复**：\n> {(suggested or '建议回复生成中，请稍后刷新审批卡。')[:1500]}\n\n"
                        f"**判断层级**：{layer}\n\n"
                        f"**风险分**：{risk}\n\n"
                        f"**原因**：{reason}\n\n"
                        f"{source_context_line}"
                    ),
                    "footer": f"GM Review ID: {review_id}",
                    "actions": [
                        {
                            "id": "approve",
                            "name": "同意回复",
                            "type": "button",
                            "style": "success",
                            "integration": {
                                "url": action_url,
                                "context": {"review_id": review_id, "decision": "approve"},
                            },
                        },
                        {
                            "id": "reject",
                            "name": "拒绝回复",
                            "type": "button",
                            "style": "danger",
                            "integration": {
                                "url": action_url,
                                "context": {"review_id": review_id, "decision": "reject"},
                            },
                        },
                        {
                            "id": "edit",
                            "name": "编辑建议回复",
                            "type": "button",
                            "style": "primary",
                            "integration": {
                                "url": action_url,
                                "context": {"review_id": review_id, "decision": "edit"},
                            },
                        },
                    ],
                }
            ],
            "hermes_gm_review": review_id,
        }
        return await self.send(
            chat_id,
            "🛡️ **GM Agent 审批卡**",
            metadata={"props": props, "bot_id": self._bot_user_id},
        )

    async def get_chat_info(self, chat_id: str) -> Dict[str, Any]:
        """Return channel name and type."""
        data = await self._api_get(f"channels/{chat_id}")
        if not data:
            return {"name": chat_id, "type": "channel"}

        ch_type = _CHANNEL_TYPE_MAP.get(data.get("type", "O"), "channel")
        display_name = data.get("display_name") or data.get("name") or chat_id
        return {"name": display_name, "type": ch_type}

    # ------------------------------------------------------------------
    # Optional overrides
    # ------------------------------------------------------------------

    async def send_typing(
        self, chat_id: str, metadata: Optional[Dict[str, Any]] = None
    ) -> None:
        """Send a typing indicator."""
        await self._api_post(
            f"users/{self._bot_user_id}/typing",
            {"channel_id": chat_id},
        )

    def _message_mentions_this_bot(self, message_text: str) -> bool:
        mention_patterns = [
            f"@{self._bot_username}",
            f"@{self._bot_user_id}",
        ]
        return any(
            _contains_mattermost_mention(message_text, pattern)
            for pattern in mention_patterns
        )

    def _available_collaboration_bots(
        self,
        *,
        channel_id: str | None = None,
        channel_policy: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        parent = self._multi_parent
        if parent:
            return parent.available_bots(channel_id=channel_id, channel_policy=channel_policy)
        bot_id = self._bot_user_id or self._configured_bot_id
        profile = get_agent_profile(bot_id)
        return [
            {
                "bot_id": bot_id,
                "username": self._bot_username or self._account_name,
                "display_name": profile.get("display_name") or self._bot_username or self._account_name,
                **profile,
            }
        ]

    async def _thread_allows_unmentioned_followup(self, thread_id: str) -> bool:
        """Allow thread auto-followup only when this bot is part of the thread.

        A channel-level "open bot access" should let people mention any bot;
        it must not turn every threaded reply into a broadcast to every bot in
        that channel.  For unmentioned thread replies, require the root post to
        either be authored by this bot or explicitly mention this bot.
        """
        if not thread_id:
            return False
        cached = self._thread_follow_cache.get(thread_id)
        if cached is not None:
            return cached
        try:
            root_post = await self._api_get(f"posts/{thread_id}")
        except Exception:
            root_post = {}
        allowed = bool(
            root_post
            and (
                root_post.get("user_id") == self._bot_user_id
                or self._message_mentions_this_bot(str(root_post.get("message") or ""))
            )
        )
        self._thread_follow_cache[thread_id] = allowed
        if len(self._thread_follow_cache) > 1000:
            self._thread_follow_cache.clear()
        return allowed

    async def edit_message(
        self, chat_id: str, message_id: str, content: str
    ) -> SendResult:
        """Edit an existing post."""
        formatted = self.format_message(content)
        data = await self._api_put(
            f"posts/{message_id}/patch",
            {"message": formatted},
        )
        if not data or "id" not in data:
            return SendResult(success=False, error="Failed to edit post")
        return SendResult(success=True, message_id=data["id"])

    async def send_image(
        self,
        chat_id: str,
        image_url: str,
        caption: Optional[str] = None,
        reply_to: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> SendResult:
        """Download an image and upload it as a file attachment."""
        return await self._send_url_as_file(
            chat_id, image_url, caption, reply_to, "image"
        )

    async def send_image_file(
        self,
        chat_id: str,
        image_path: str,
        caption: Optional[str] = None,
        reply_to: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> SendResult:
        """Upload a local image file."""
        return await self._send_local_file(
            chat_id, image_path, caption, reply_to
        )

    async def send_document(
        self,
        chat_id: str,
        file_path: str,
        caption: Optional[str] = None,
        file_name: Optional[str] = None,
        reply_to: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> SendResult:
        """Upload a local file as a document."""
        return await self._send_local_file(
            chat_id, file_path, caption, reply_to, file_name
        )

    async def send_voice(
        self,
        chat_id: str,
        audio_path: str,
        caption: Optional[str] = None,
        reply_to: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> SendResult:
        """Upload an audio file."""
        return await self._send_local_file(
            chat_id, audio_path, caption, reply_to
        )

    async def send_video(
        self,
        chat_id: str,
        video_path: str,
        caption: Optional[str] = None,
        reply_to: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> SendResult:
        """Upload a video file."""
        return await self._send_local_file(
            chat_id, video_path, caption, reply_to
        )

    def format_message(self, content: str) -> str:
        """Mattermost uses standard Markdown — mostly pass through.

        Strip image markdown into plain links (files are uploaded separately).
        """
        # Convert ![alt](url) to just the URL — Mattermost renders
        # image URLs as inline previews automatically.
        content = re.sub(r"!\[([^\]]*)\]\(([^)]+)\)", r"\2", content)
        return content

    # ------------------------------------------------------------------
    # File helpers
    # ------------------------------------------------------------------

    async def _send_url_as_file(
        self,
        chat_id: str,
        url: str,
        caption: Optional[str],
        reply_to: Optional[str],
        kind: str = "file",
    ) -> SendResult:
        """Download a URL and upload it as a file attachment."""
        from tools.url_safety import is_safe_url
        if not is_safe_url(url):
            logger.warning("Mattermost: blocked unsafe URL (SSRF protection)")
            return await self.send(chat_id, f"{caption or ''}\n{url}".strip(), reply_to)

        import asyncio
        import aiohttp

        last_exc = None
        file_data = None
        ct = "application/octet-stream"
        fname = url.rsplit("/", 1)[-1].split("?")[0] or f"{kind}.png"

        for attempt in range(3):
            try:
                async with self._session.get(url, timeout=aiohttp.ClientTimeout(total=30)) as resp:
                    if resp.status >= 500 or resp.status == 429:
                        if attempt < 2:
                            logger.debug("Mattermost download retry %d/2 for %s (status %d)",
                                         attempt + 1, url[:80], resp.status)
                            await asyncio.sleep(1.5 * (attempt + 1))
                            continue
                    if resp.status >= 400:
                        return await self.send(chat_id, f"{caption or ''}\n{url}".strip(), reply_to)
                    file_data = await resp.read()
                    ct = resp.content_type or "application/octet-stream"
                    break
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                if attempt < 2:
                    await asyncio.sleep(1.5 * (attempt + 1))
                    continue
                logger.warning("Mattermost: failed to download %s after %d attempts: %s", url, attempt + 1, exc)
                return await self.send(chat_id, f"{caption or ''}\n{url}".strip(), reply_to)

        if file_data is None:
            logger.warning("Mattermost: download returned no data for %s", url)
            return await self.send(chat_id, f"{caption or ''}\n{url}".strip(), reply_to)

        file_id = await self._upload_file(chat_id, file_data, fname, ct)
        if not file_id:
            return await self.send(chat_id, f"{caption or ''}\n{url}".strip(), reply_to)

        payload: Dict[str, Any] = {
            "channel_id": chat_id,
            "message": caption or "",
            "file_ids": [file_id],
        }
        if reply_to and self._reply_mode == "thread":
            payload["root_id"] = reply_to

        data = await self._api_post("posts", payload)
        if not data or "id" not in data:
            return SendResult(success=False, error="Failed to post with file")
        return SendResult(success=True, message_id=data["id"])

    async def _send_local_file(
        self,
        chat_id: str,
        file_path: str,
        caption: Optional[str],
        reply_to: Optional[str],
        file_name: Optional[str] = None,
    ) -> SendResult:
        """Upload a local file and attach it to a post."""
        import mimetypes

        p = Path(file_path)
        if not p.exists():
            return SendResult(success=False, error=f"File not found: {file_path}")

        fname = file_name or p.name
        ct = mimetypes.guess_type(fname)[0] or "application/octet-stream"
        file_data = p.read_bytes()

        file_id = await self._upload_file(chat_id, file_data, fname, ct)
        if not file_id:
            return SendResult(success=False, error="File upload failed")

        payload: Dict[str, Any] = {
            "channel_id": chat_id,
            "message": caption or "",
            "file_ids": [file_id],
        }
        if reply_to and self._reply_mode == "thread":
            payload["root_id"] = reply_to

        data = await self._api_post("posts", payload)
        if not data or "id" not in data:
            return SendResult(success=False, error="Failed to post with file")
        return SendResult(success=True, message_id=data["id"])

    # ------------------------------------------------------------------
    # WebSocket
    # ------------------------------------------------------------------

    async def _ws_loop(self) -> None:
        """Connect to the WebSocket and listen for events, reconnecting on failure."""
        delay = _RECONNECT_BASE_DELAY
        while not self._closing:
            try:
                await self._ws_connect_and_listen()
                # Clean disconnect — reset delay.
                delay = _RECONNECT_BASE_DELAY
            except asyncio.CancelledError:
                return
            except Exception as exc:
                if self._closing:
                    return
                # Detect permanent auth/permission failures that will never
                # succeed on retry — stop reconnecting instead of looping forever.
                import aiohttp
                err_str = str(exc).lower()
                if isinstance(exc, aiohttp.WSServerHandshakeError) and exc.status in (401, 403):
                    logger.error("Mattermost WS auth failed (HTTP %d) — stopping reconnect", exc.status)
                    return
                if "401" in err_str or "403" in err_str or "unauthorized" in err_str:
                    logger.error("Mattermost WS permanent error: %s — stopping reconnect", exc)
                    return
                logger.warning("Mattermost WS error: %s — reconnecting in %.0fs", exc, delay)

            if self._closing:
                return

            # Exponential backoff with jitter.
            import random
            jitter = delay * _RECONNECT_JITTER * random.random()
            await asyncio.sleep(delay + jitter)
            delay = min(delay * 2, _RECONNECT_MAX_DELAY)

    async def _ws_connect_and_listen(self) -> None:
        """Single WebSocket session: connect, authenticate, process events."""
        # Build WS URL: https:// → wss://, http:// → ws://
        ws_url = re.sub(r"^http", "ws", self._base_url) + "/api/v4/websocket"
        logger.info("Mattermost: connecting to %s", ws_url)

        self._ws = await self._session.ws_connect(ws_url, heartbeat=30.0)

        # Authenticate via the WebSocket.
        auth_msg = {
            "seq": 1,
            "action": "authentication_challenge",
            "data": {"token": self._token},
        }
        await self._ws.send_json(auth_msg)
        logger.info("Mattermost: WebSocket connected and authenticated")

        async for raw_msg in self._ws:
            if self._closing:
                return

            if raw_msg.type in (
                raw_msg.type.TEXT,
                raw_msg.type.BINARY,
            ):
                try:
                    event = json.loads(raw_msg.data)
                except (json.JSONDecodeError, TypeError):
                    continue
                await self._handle_ws_event(event)
            elif raw_msg.type in (
                raw_msg.type.ERROR,
                raw_msg.type.CLOSE,
                raw_msg.type.CLOSING,
                raw_msg.type.CLOSED,
            ):
                logger.info("Mattermost: WebSocket closed (%s)", raw_msg.type)
                break

    async def _handle_ws_event(self, event: Dict[str, Any]) -> None:
        """Process a single WebSocket event."""
        event_type = event.get("event")
        if event_type != "posted":
            return

        data = event.get("data", {})
        raw_post_str = data.get("post")
        if not raw_post_str:
            return

        try:
            post = json.loads(raw_post_str)
        except (json.JSONDecodeError, TypeError):
            return

        # Ignore own messages.
        if post.get("user_id") == self._bot_user_id:
            return

        # Ignore system posts.
        if post.get("type"):
            return

        post_id = post.get("id", "")

        # Dedup.
        if self._dedup.is_duplicate(post_id):
            return

        # Build message event.
        channel_id = post.get("channel_id", "")
        channel_type_raw = data.get("channel_type", "O")
        chat_type = _CHANNEL_TYPE_MAP.get(channel_type_raw, "channel")

        # For DMs, user_id is sufficient.  For channels, check for @mention.
        message_text = post.get("message", "")
        mention_patterns = [
            f"@{self._bot_username}",
            f"@{self._bot_user_id}",
        ]
        has_mention = self._message_mentions_this_bot(message_text)

        # Resolve sender info before policy checks.
        sender_id = post.get("user_id", "")
        sender_name = data.get("sender_name", "").lstrip("@") or sender_id
        policy = get_agent_policy(self._bot_user_id or self._configured_bot_id)
        channel_policy = get_channel_policy(channel_id)
        bot_identity = self._bot_username or self._account_name or self._bot_user_id
        tracked_bot_id = self._bot_user_id or self._configured_bot_id or ""
        task_id: Optional[str] = None

        try:
            available_bots = self._available_collaboration_bots(
                channel_id=channel_id,
                channel_policy=channel_policy,
            )
        except TypeError:
            available_bots = self._available_collaboration_bots()
        all_mentions = parse_all_mentions(message_text, available_bots)
        explicit_bot_mentions_present = bool(all_mentions)
        if explicit_bot_mentions_present or not manager_enabled(channel_policy):
            route_decision = infer_route_decision(
                message_text=message_text,
                mentions=all_mentions,
                available_bots=available_bots,
                channel_policy=channel_policy,
            )
        else:
            route_decision = decide_no_mention_route(
                channel_id=channel_id,
                message_text=message_text,
                channel_policy=channel_policy,
                available_bots=available_bots,
            )
        sender_is_bot = await self._is_bot_user(sender_id)
        auto_triggered_by_intent = (
            route_decision.triggered
            and route_decision.trigger_kind == "no_mention_intent"
            and not sender_is_bot
        )
        team_id = str(data.get("team_id") or data.get("team") or "")
        await self._cgs_signal_message_once(
            post=post,
            team_id=team_id,
            message_text=message_text,
            sender_id=sender_id,
            sender_name=sender_name,
            should_sync=(
                self._cgs_sync_unmentioned_messages
                or has_mention
                or channel_type_raw == "D"
                or bool(route_decision.triggered)
            ),
        )
        if (
            auto_triggered_by_intent
            and route_decision.primary_bot_id
            and route_decision.primary_bot_id != tracked_bot_id
        ):
            upsert_agent_task(
                task_id=make_task_id(post_id, tracked_bot_id),
                post_id=post_id,
                channel_id=channel_id,
                thread_id=post.get("root_id") or post_id,
                bot_id=tracked_bot_id,
                bot_username=bot_identity,
                status="dropped",
                reason="not_primary_agent",
                sender_id=sender_id,
                sender_name=sender_name,
                message_preview=message_text,
                visibility="audit",
                trigger_kind="no_mention_intent",
                source_post_id=post_id,
            )
            logger.debug(
                "Mattermost: no-mention route skipped post %s for @%s primary=%s intent=%s reason=%s",
                post_id,
                bot_identity,
                route_decision.primary_username or route_decision.primary_bot_id,
                route_decision.intent,
                route_decision.reason,
            )
            return
        if (
            route_decision.triggered
            and route_decision.trigger_kind != "no_mention_intent"
            and route_decision.primary_bot_id
            and route_decision.primary_bot_id != tracked_bot_id
            and (not has_mention or route_decision.visible_mode == "primary_only")
        ):
            if route_decision.visible_mode == "primary_only":
                upsert_agent_task(
                    task_id=make_task_id(post_id, tracked_bot_id),
                    post_id=post_id,
                    channel_id=channel_id,
                    thread_id=post.get("root_id") or post_id,
                    bot_id=tracked_bot_id,
                    bot_username=bot_identity,
                    status="dropped",
                    reason="primary_agent_selected",
                    sender_id=sender_id,
                    sender_name=sender_name,
                    message_preview=message_text,
                    visibility="audit",
                    trigger_kind="explicit_primary_only",
                    source_post_id=post_id,
                )
            logger.debug(
                "Mattermost: route decision skipped post %s for @%s primary=%s intent=%s reason=%s",
                post_id,
                bot_identity,
                route_decision.primary_username or route_decision.primary_bot_id,
                route_decision.intent,
                route_decision.reason,
            )
            return
        if route_decision.route == MentionRoute.COLLABORATIVE:
            if not await _claim_collaboration_leader(channel_id, post_id):
                return

            parent = self._multi_parent
            adapters_by_bot_id = parent.adapters_by_bot_id() if parent else {tracked_bot_id: self}
            root_thread_id = post.get("root_id") or post_id
            planned_no_mention_collaboration = route_decision.trigger_kind == "no_mention_intent"
            collaboration_roles = (
                infer_collaboration_roles(message_text, all_mentions)
                if not planned_no_mention_collaboration
                else None
            )
            if sender_is_bot:
                for target_item in route_decision.targets:
                    target_policy = get_agent_policy(target_item.bot_id)
                    if target_policy.get("allow_a2a", False):
                        continue
                    upsert_agent_task(
                        task_id=make_task_id(post_id, target_item.bot_id),
                        post_id=post_id,
                        channel_id=channel_id,
                        thread_id=root_thread_id,
                        bot_id=target_item.bot_id,
                        bot_username=target_item.username,
                        status="dropped",
                        reason="a2a_blocked",
                        sender_id=sender_id,
                        sender_name=sender_name,
                        message_preview=message_text,
                        visibility="audit",
                        trigger_kind="bot_to_bot_blocked",
                        source_post_id=post_id,
                    )
                logger.debug("Mattermost: hidden A2A audit recorded for bot-authored collaborative-looking post %s", post_id)
                return
            try:
                max_triggers = int(
                    channel_policy.get("max_collaboration_agents_per_message")
                    or len(route_decision.targets)
                )
            except (TypeError, ValueError):
                max_triggers = len(route_decision.targets)
            if max_triggers <= 0:
                max_triggers = 0

            mention_payloads: list[dict[str, Any]] = []
            if planned_no_mention_collaboration:
                for idx, target in enumerate(route_decision.targets):
                    assigned = target.assigned_instruction or (
                        f"你是本次自然语言多 Agent 编排中的 @{target.username}。\n"
                        f"全局目标：{message_text}\n"
                        "请只完成与你角色相关的部分，并把结果写成可被最终汇总引用的结构化内容。"
                    )
                    mention_payloads.append(
                        {
                            "bot_id": target.bot_id,
                            "username": target.username,
                            "display_name": target.display_name,
                            "subtask_title": f"Step {idx + 1}: @{target.username} - {target.assignment_role or target.role}",
                            "assigned_instruction": assigned,
                            "route_role": target.role,
                            "assignment_role": target.assignment_role,
                            "visibility": target.visibility or "public",
                        }
                    )
            else:
                for mention in all_mentions:
                    assigned = assigned_instruction_for(
                        message_text=message_text,
                        mention=mention,
                        mentions=all_mentions,
                    )
                    mention_payloads.append(
                        {
                            "bot_id": mention.bot_id,
                            "username": mention.username,
                            "display_name": mention.display_name,
                            "subtask_title": f"Step {mention.order + 1}: @{mention.username}",
                            "assigned_instruction": assigned,
                            "visibility": "public",
                        }
                    )

            collab_task = create_collaboration_task(
                post_id=post_id,
                channel_id=channel_id,
                thread_id=root_thread_id,
                sender_id=sender_id,
                sender_name=sender_name,
                message_text=message_text,
                mentions=mention_payloads,
            )
            collab_task_id = str(collab_task.get("task_id") or "")
            dispatchable: list[dict[str, Any]] = []
            subtasks_by_bot = {
                str(item.get("bot_id") or ""): item
                for item in (collab_task.get("subtasks") or [])
                if isinstance(item, dict)
            }

            _open_channels_env = os.getenv("MATTERMOST_OPEN_CHANNELS", "")
            _open_channels = {ch.strip() for ch in _open_channels_env.split(",") if ch.strip()}
            channel_is_open = (
                bool(channel_policy.get("open_bot_access"))
                if has_channel_policy(channel_id)
                else channel_id in _open_channels
            )

            for idx, mention_payload in enumerate(mention_payloads):
                target_bot_id = str(mention_payload.get("bot_id") or "")
                target = adapters_by_bot_id.get(target_bot_id)
                target_name = str(mention_payload.get("username") or target_bot_id)
                subtask = dict(subtasks_by_bot.get(target_bot_id) or {})
                subtask_id = str(subtask.get("subtask_id") or f"{collab_task_id}:{target_bot_id}")
                agent_task_id = make_task_id(post_id, target_bot_id)
                assigned = str(subtask.get("assigned_instruction") or mention_payload.get("assigned_instruction") or "")
                subtask_visibility = str(subtask.get("visibility") or mention_payload.get("visibility") or "public")
                reason = ""

                target_policy = get_agent_policy(target_bot_id)
                if channel_policy.get("paused_all_agents"):
                    reason = "channel_paused"
                elif target_bot_id in set(channel_policy.get("paused_bot_ids") or []):
                    reason = "bot_paused"
                elif sender_is_bot and not target_policy.get("allow_a2a", False):
                    reason = "a2a_blocked"
                elif idx >= max_triggers:
                    reason = "max_collaboration_agents_per_message"
                elif not target:
                    reason = "bot_adapter_unavailable"
                else:
                    # A collaborative route is created only when the user
                    # explicitly @mentions multiple bots in the same message.
                    # Treat those named bots as the allowed execution set for
                    # this post; ordinary non-owner channel access remains
                    # enforced by the single-agent path below.
                    target_allowed_users = getattr(target, "_allowed_user_ids", set())
                    sender_is_owner = not target_allowed_users or sender_id in target_allowed_users
                    if (
                        chat_type != "dm"
                        and not sender_is_owner
                        and not channel_is_open
                        and not target_policy.get("allow_non_owner_channel_invite", False)
                    ):
                        if planned_no_mention_collaboration:
                            reason = "channel_bot_access_closed"
                        else:
                            logger.debug(
                                "Mattermost: collaboration explicit mention bypassed channel access gate "
                                "post=%s sender=%s bot=%s",
                                post_id,
                                sender_id,
                                target_name,
                            )

                if reason:
                    if reason in {"max_triggers_per_message", "max_collaboration_agents_per_message"}:
                        record_storm_alert(
                            channel_id=channel_id,
                            post_id=post_id,
                            bot_id=target_bot_id,
                            bot_username=target_name,
                            accepted_count=min(idx, max_triggers),
                            max_triggers=max_triggers,
                        )
                    record_drop_notice(
                        channel_id=channel_id,
                        post_id=post_id,
                        bot_id=target_bot_id,
                        bot_username=target_name,
                        code=reason,
                        message=f"@{target_name} 未回复：{reason}",
                    )
                    upsert_agent_task(
                        task_id=agent_task_id,
                        post_id=post_id,
                        channel_id=channel_id,
                        thread_id=root_thread_id,
                        bot_id=target_bot_id,
                        bot_username=target_name,
                        status="dropped" if reason != "bot_adapter_unavailable" else "failed",
                        reason=reason,
                        sender_id=sender_id,
                        sender_name=sender_name,
                        message_preview=message_text,
                        collaboration_task_id=collab_task_id,
                        subtask_id=subtask_id,
                        assigned_instruction=assigned,
                        subtask_title=str(subtask.get("subtask_title") or mention_payload.get("subtask_title") or f"Step {idx + 1}: @{target_name}"),
                        current_step=reason,
                        visibility=subtask_visibility,
                        trigger_kind="collaboration_dispatch",
                        initiator_post_id=post_id,
                    )
                    continue

                upsert_agent_task(
                    task_id=agent_task_id,
                    post_id=post_id,
                    channel_id=channel_id,
                    thread_id=root_thread_id,
                    bot_id=target_bot_id,
                    bot_username=target_name,
                    status="queued",
                    sender_id=sender_id,
                    sender_name=sender_name,
                    message_preview=message_text,
                    collaboration_task_id=collab_task_id,
                    subtask_id=subtask_id,
                    assigned_instruction=assigned,
                    subtask_title=str(subtask.get("subtask_title") or mention_payload.get("subtask_title") or f"Step {idx + 1}: @{target_name}"),
                    current_step="queued",
                    visibility=subtask_visibility,
                    trigger_kind="collaboration_dispatch",
                    initiator_post_id=post_id,
                )
                subtask["agent_task_id"] = agent_task_id
                subtask["assigned_instruction"] = assigned
                dispatchable.append(subtask)

            if dispatchable:
                finalizer_subtask = None
                finalizer_bot_id = (
                    route_decision.finalizer_bot_id
                    if planned_no_mention_collaboration
                    else ((collaboration_roles or None).finalizer_bot_id if collaboration_roles else "")
                )
                finalizer_needs_callback = (
                    route_decision.finalizer_needs_callback
                    if planned_no_mention_collaboration
                    else ((collaboration_roles or None).finalizer_needs_callback if collaboration_roles else False)
                )
                finalizer_instruction = (
                    route_decision.finalizer_instruction
                    if planned_no_mention_collaboration
                    else ((collaboration_roles or None).finalizer_instruction if collaboration_roles else "")
                )
                finalizer_username = (
                    route_decision.finalizer_username
                    if planned_no_mention_collaboration
                    else ((collaboration_roles or None).finalizer_username if collaboration_roles else "")
                )
                if finalizer_needs_callback and finalizer_bot_id:
                    for item in dispatchable:
                        if str(item.get("bot_id") or "") != finalizer_bot_id:
                            continue
                        finalizer_subtask = dict(item)
                        finalizer_subtask["agent_task_id"] = f"{make_task_id(post_id, finalizer_bot_id)}:finalizer"
                        finalizer_subtask["assigned_instruction"] = finalizer_instruction
                        finalizer_subtask["subtask_title"] = (
                            f"Finalizer: @{finalizer_username or item.get('bot_username') or item.get('bot_id')}"
                        )
                        break
                logger.info(
                    "Mattermost: dispatching collaborative post %s task=%s bots=%s finalizer=%s reason=%s",
                    post_id,
                    collab_task_id,
                    [item.get("bot_username") or item.get("bot_id") for item in dispatchable],
                    (finalizer_subtask or {}).get("bot_username") or (finalizer_subtask or {}).get("bot_id") or "",
                    route_decision.reason if planned_no_mention_collaboration else ((collaboration_roles or None).reason if collaboration_roles else ""),
                )
                await dispatch_subtasks(
                    collab_task_id=collab_task_id,
                    post=post,
                    channel_id=channel_id,
                    chat_type=chat_type,
                    sender_id=sender_id,
                    sender_name=sender_name,
                    thread_id=root_thread_id,
                    subtasks=dispatchable,
                    adapters_by_bot_id=adapters_by_bot_id,
                    publish_final_summary=_should_publish_collaboration_summary(channel_policy),
                    finalizer_subtask=finalizer_subtask,
                )
            return

        def mark_task(
            status: str,
            reason: str = "",
            *,
            visibility: str = "",
            trigger_kind: str = "",
        ) -> None:
            if not task_id:
                return
            try:
                upsert_agent_task(
                    task_id=task_id,
                    post_id=post_id,
                    channel_id=channel_id,
                    thread_id=post.get("root_id") or "",
                    bot_id=tracked_bot_id,
                    bot_username=bot_identity,
                    status=status,
                    reason=reason,
                    sender_id=sender_id,
                    sender_name=sender_name,
                    message_preview=post.get("message", ""),
                    visibility=visibility,
                    trigger_kind=trigger_kind,
                    source_post_id=post_id if visibility == "audit" else "",
                )
            except Exception as exc:
                logger.debug("Mattermost: failed to update Agent task ledger: %s", exc)

        if has_mention or channel_type_raw == "D" or auto_triggered_by_intent:
            task_id = make_task_id(post_id, tracked_bot_id)
            mark_task("detected")

        if channel_policy.get("paused_all_agents"):
            record_drop_notice(
                channel_id=channel_id,
                post_id=post_id,
                bot_id=self._bot_user_id or self._configured_bot_id or "",
                bot_username=bot_identity,
                code="channel_paused",
                message="该 Channel 已暂停所有 Agent，Bot 未回复。",
            )
            logger.info(
                "Mattermost: channel-paused-dropped post %s for @%s in channel %s",
                post_id,
                bot_identity,
                channel_id,
            )
            mark_task("dropped", "channel_paused")
            return
        if self._bot_user_id in set(channel_policy.get("paused_bot_ids") or []):
            record_drop_notice(
                channel_id=channel_id,
                post_id=post_id,
                bot_id=self._bot_user_id or self._configured_bot_id or "",
                bot_username=bot_identity,
                code="bot_paused",
                message=f"@{bot_identity} 已在该 Channel 暂停，Bot 未回复。",
            )
            logger.info(
                "Mattermost: bot-paused-dropped post %s for @%s in channel %s",
                post_id,
                bot_identity,
                channel_id,
            )
            mark_task("dropped", "bot_paused")
            return

        if not policy.get("allow_a2a", False) and sender_is_bot:
            if channel_type_raw != "D" and not has_mention:
                return
            record_drop_notice(
                channel_id=channel_id,
                post_id=post_id,
                bot_id=self._bot_user_id or self._configured_bot_id or "",
                bot_username=bot_identity,
                code="a2a_blocked",
                message=f"@{bot_identity} 未回复：当前策略禁止 Bot 互相触发。",
            )
            logger.debug(
                "Mattermost: A2A-dropped post %s from bot user %s for @%s",
                post_id,
                sender_id,
                self._bot_username or self._account_name or self._bot_user_id,
            )
            mark_task("dropped", "a2a_blocked", visibility="audit", trigger_kind="bot_to_bot_blocked")
            return
        if sender_is_bot and policy.get("allow_a2a", False):
            logger.debug(
                "Mattermost: A2A-accepted post %s from bot user %s for @%s "
                "(channel=%s, has_mention=%s)",
                post_id,
                sender_id,
                self._bot_username or self._account_name or self._bot_user_id,
                channel_id,
                has_mention,
            )

        mentions_all = bool(re.search(r"(^|[\s.,;:!?])@(all|channel|here)\b", message_text, re.IGNORECASE))
        if mentions_all and not has_mention and not policy.get("reply_on_all_mentions", False):
            record_drop_notice(
                channel_id=channel_id,
                post_id=post_id,
                bot_id=self._bot_user_id or self._configured_bot_id or "",
                bot_username=bot_identity,
                code="all_mentions_disabled",
                message=f"@{bot_identity} 未回复：当前策略不响应 @all / @channel。",
            )
            logger.debug(
                "Mattermost: @all/@channel-dropped post %s for @%s",
                post_id,
                self._bot_username or self._account_name or self._bot_user_id,
            )
            return
        if mentions_all and not has_mention and policy.get("reply_on_all_mentions", False):
            if not task_id:
                task_id = make_task_id(post_id, tracked_bot_id)
                mark_task("detected")
            logger.debug(
                "Mattermost: @all/@channel-accepted post %s for @%s "
                "(channel=%s, sender=%s)",
                post_id,
                self._bot_username or self._account_name or self._bot_user_id,
                channel_id,
                sender_id,
            )

        thread_id = post.get("root_id") or None
        if thread_id and not has_mention and not policy.get("reply_in_threads", True):
            record_drop_notice(
                channel_id=channel_id,
                post_id=post_id,
                bot_id=self._bot_user_id or self._configured_bot_id or "",
                bot_username=bot_identity,
                code="thread_replies_disabled",
                message=f"@{bot_identity} 未回复：当前策略不自动响应 Thread。",
            )
            logger.debug(
                "Mattermost: thread-dropped post %s for @%s",
                post_id,
                self._bot_username or self._account_name or self._bot_user_id,
            )
            mark_task("dropped", "thread_replies_disabled")
            return

        # Mention-gating for non-DM channels.
        # Config (env vars):
        #   MATTERMOST_REQUIRE_MENTION: Require @mention in channels (default: true)
        #   MATTERMOST_FREE_RESPONSE_CHANNELS: Channel IDs where bot responds without mention
        if channel_type_raw != "D":
            require_mention = os.getenv(
                "MATTERMOST_REQUIRE_MENTION", "true"
            ).lower() not in ("false", "0", "no")

            free_channels_raw = os.getenv("MATTERMOST_FREE_RESPONSE_CHANNELS", "")
            free_channels = {ch.strip() for ch in free_channels_raw.split(",") if ch.strip()}
            is_free_channel = channel_id in free_channels
            policy_allows_thread_followup = False
            if (
                thread_id
                and not has_mention
                and not explicit_bot_mentions_present
                and policy.get("reply_in_threads", True)
            ):
                policy_allows_thread_followup = await self._thread_allows_unmentioned_followup(thread_id)
            policy_allows_all_mention = bool(mentions_all and policy.get("reply_on_all_mentions", False))
            policy_allows_agentic_auto_trigger = bool(auto_triggered_by_intent)

            if (
                require_mention
                and not is_free_channel
                and not has_mention
                and not policy_allows_thread_followup
                and not policy_allows_all_mention
                and not policy_allows_agentic_auto_trigger
            ):
                logger.debug(
                    "Mattermost: skipping non-DM message without @mention (channel=%s)",
                    channel_id,
                )
                return
            if policy_allows_agentic_auto_trigger:
                logger.info(
                    "Mattermost: no-mention auto-trigger post %s bot=@%s intent=%s confidence=%.2f reason=%s",
                    post_id,
                    bot_identity,
                    route_decision.intent,
                    route_decision.confidence,
                    route_decision.reason,
                )

            # Strip @mention from the message text so the agent sees clean input.
            if has_mention:
                if route_decision.visible_mode == "primary_only":
                    message_text = strip_bot_mentions(message_text, all_mentions).strip()
                else:
                    for pattern in mention_patterns:
                        message_text = _strip_mattermost_mention(message_text, pattern).strip()
                if not message_text:
                    message_text = "请简要介绍你现在可以帮助用户做什么，并提示用户可以继续提问。"

        # Per-bot ACL: drop the message unless the sender is in the bot's
        # configured allowlist. Channels listed in MATTERMOST_OPEN_CHANNELS
        # bypass this filter, so anyone in the channel can talk to any bot
        # (used by the "all-bots-open" demo channel).
        # Logged at INFO (not DEBUG) so the log dashboard surfaces the drops.
        _open_channels_env = os.getenv("MATTERMOST_OPEN_CHANNELS", "")
        _open_channels = {ch.strip() for ch in _open_channels_env.split(",") if ch.strip()}
        _channel_is_open = (
            bool(channel_policy.get("open_bot_access"))
            if has_channel_policy(channel_id)
            else channel_id in _open_channels
        )
        _sender_is_owner = not self._allowed_user_ids or sender_id in self._allowed_user_ids
        if (
            chat_type == "dm"
            and not _sender_is_owner
            and not policy.get("allow_non_owner_dm", False)
        ):
            record_drop_notice(
                channel_id=channel_id,
                post_id=post_id,
                bot_id=self._bot_user_id or self._configured_bot_id or "",
                bot_username=bot_identity,
                code="non_owner_dm_blocked",
                message=f"@{bot_identity} 未回复：该 Bot 不允许非 Owner 私聊调用。",
            )
            logger.debug(
                "Mattermost: non-owner DM-dropped post %s from %s for @%s",
                post_id,
                sender_id,
                self._bot_username or self._account_name or self._bot_user_id,
            )
            mark_task("dropped", "non_owner_dm_blocked")
            return
        _dm_allowed_by_policy = (
            chat_type == "dm"
            and not _sender_is_owner
            and policy.get("allow_non_owner_dm", False)
        )
        _channel_allowed_by_policy = (
            chat_type != "dm"
            and not _sender_is_owner
            and policy.get("allow_non_owner_channel_invite", False)
        )
        if (not _channel_is_open
                and not _dm_allowed_by_policy
                and not _channel_allowed_by_policy
                and self._allowed_user_ids
                and sender_id not in self._allowed_user_ids):
            record_drop_notice(
                channel_id=channel_id,
                post_id=post_id,
                bot_id=self._bot_user_id or self._configured_bot_id or "",
                bot_username=bot_identity,
                code="channel_bot_access_closed",
                message=(
                    f"@{bot_identity} 未回复：该 Channel 未开启“允许成员 @ 其它人的 Bot”。"
                ),
            )
            logger.debug(
                "Mattermost: @%s ACL-dropped post %s from %s in channel %s "
                "(allowed=%s, open_channels=%s)",
                self._bot_username or self._account_name or self._bot_user_id,
                post_id,
                sender_id,
                channel_id,
                sorted(self._allowed_user_ids),
                sorted(_open_channels),
            )
            mark_task("dropped", "channel_bot_access_closed")
            return

        should_apply_gm_review = (
            not _sender_is_owner
            and (
                has_mention
                or channel_type_raw == "D"
            )
        )
        if should_apply_gm_review:
            try:
                from gateway.gm_registry import get_gm_config
                from gateway.gm_reviewer import evaluate_disclosure
                from gateway.gm_requests import create_review_request, queue_suggestion

                gm_config = get_gm_config(self._bot_user_id or self._configured_bot_id)
                if gm_config.get("mode") == "gm_review":
                    chat_info = await self.get_chat_info(channel_id)
                    review = await evaluate_disclosure(
                        config=gm_config,
                        bot_username=self._bot_username or self._account_name or self._bot_user_id,
                        sender_name=sender_name,
                        channel_name=str(chat_info.get("name") or channel_id),
                        text=message_text,
                    )
                    if review.get("decision") == "deny":
                        await self.send(
                            channel_id,
                            f"🛡️ GM Agent 已阻止 @{self._bot_username or self._account_name} 自动回复：{review.get('reason') or '命中披露边界'}",
                            metadata={"bot_id": self._bot_user_id},
                        )
                        logger.info("Mattermost: GM-denied post %s for @%s", post_id, bot_identity)
                        mark_task("dropped", "gm_denied")
                        return
                    if review.get("decision") == "ask_owner":
                        gm_channel_id = str(
                            gm_config.get("gm_channel_id")
                            or self._gm_channel_id
                            or self._personal_channel_id
                            or channel_id
                        )
                        request = create_review_request(
                            status="suggesting",
                            bot_id=self._bot_user_id,
                            bot_username=self._bot_username or self._account_name or self._bot_user_id,
                            owner_id=next(iter(self._allowed_user_ids), ""),
                            gm_channel_id=gm_channel_id,
                            source_channel_id=channel_id,
                            source_channel_name=str(chat_info.get("name") or channel_id),
                            source_channel_type=channel_type_raw,
                            source_thread_id=thread_id or "",
                            source_post_id=post_id,
                            request_user_id=sender_id,
                            request_user_name=sender_name,
                            original_message=message_text,
                            review=review,
                        )
                        queue_suggestion(request)
                        await self.send(
                            channel_id,
                            f"🛡️ @{self._bot_username or self._account_name} 正在生成建议回复，并将提交 GM Agent 给 Owner 审批。",
                            metadata={"bot_id": self._bot_user_id},
                        )
                        logger.info(
                            "Mattermost: GM-review queued post %s review=%s for @%s",
                            post_id,
                            request.get("id"),
                            bot_identity,
                        )
                        mark_task("dropped", "gm_review_required")
                        return
            except Exception as exc:  # noqa: BLE001
                logger.warning("Mattermost: GM review failed closed for post %s: %s", post_id, exc)
                mark_task("failed", "gm_review_failed")
                return

        if channel_type_raw != "D" and self._session is not None:
            try:
                if auto_triggered_by_intent:
                    max_triggers = int(channel_policy.get("auto_trigger_max_per_message") or 1)
                else:
                    max_triggers = int(channel_policy.get("max_triggers_per_message") or 0)
            except (TypeError, ValueError):
                max_triggers = 1
            if not await _claim_channel_trigger(
                channel_id=channel_id,
                post_id=post_id,
                bot_id=self._bot_user_id,
                bot_username=bot_identity,
                max_triggers=max_triggers,
            ):
                record_drop_notice(
                    channel_id=channel_id,
                    post_id=post_id,
                    bot_id=self._bot_user_id or self._configured_bot_id or "",
                    bot_username=bot_identity,
                    code="max_triggers_per_message",
                    message=(
                        f"@{bot_identity} 未回复：该消息已达到 Channel 的 Agent 触发上限。"
                    ),
                )
                logger.debug(
                    "Mattermost: channel-trigger-limit-dropped post %s for @%s "
                    "(channel=%s, max=%s)",
                    post_id,
                    bot_identity,
                    channel_id,
                    max_triggers,
                )
                mark_task("dropped", "max_triggers_per_message")
                return

        if self._provider == "multica":
            root_thread_id = post.get("root_id") or post_id
            mark_task("queued", "multica_bridge")
            await self.send(
                channel_id,
                f"@{bot_identity} 已交给 Multica runtime 处理。",
                metadata={"bot_id": self._bot_user_id, "thread_id": root_thread_id},
            )
            ok = await self._dispatch_multica_bridge(
                channel_id=channel_id,
                thread_id=root_thread_id,
                post_id=post_id,
                sender_id=sender_id,
                sender_name=sender_name,
                message_text=message_text,
            )
            if not ok:
                mark_task("failed", "multica_bridge_failed")
                await self.send(
                    channel_id,
                    f"@{bot_identity} 调用 Multica 控制面失败，请检查 bridge 配置和 runtime 状态。",
                    metadata={"bot_id": self._bot_user_id, "thread_id": root_thread_id},
                )
            return

        # Determine message type.
        file_ids = post.get("file_ids") or []
        msg_type = MessageType.TEXT
        if message_text.startswith("/"):
            msg_type = MessageType.COMMAND

        # Download file attachments immediately (URLs require auth headers
        # that downstream tools won't have).
        media_urls: List[str] = []
        media_types: List[str] = []
        for fid in file_ids:
            try:
                file_info = await self._api_get(f"files/{fid}/info")
                fname = file_info.get("name", f"file_{fid}")
                ext = Path(fname).suffix or ""
                mime = file_info.get("mime_type", "application/octet-stream")

                import aiohttp
                dl_url = f"{self._base_url}/api/v4/files/{fid}"
                async with self._session.get(
                    dl_url,
                    headers={"Authorization": f"Bearer {self._token}"},
                    timeout=aiohttp.ClientTimeout(total=30),
                ) as resp:
                    if resp.status < 400:
                        file_data = await resp.read()
                        from gateway.platforms.base import cache_image_from_bytes, cache_document_from_bytes
                        if mime.startswith("image/"):
                            local_path = cache_image_from_bytes(file_data, ext or ".png")
                            if not (self._cgs_enabled and self._cgs_owns_image_recognition):
                                media_urls.append(local_path)
                                media_types.append(mime)
                        elif mime.startswith("audio/"):
                            from gateway.platforms.base import cache_audio_from_bytes
                            local_path = cache_audio_from_bytes(file_data, ext or ".ogg")
                            media_urls.append(local_path)
                            media_types.append(mime)
                        else:
                            local_path = cache_document_from_bytes(file_data, fname)
                            if not (
                                self._cgs_enabled
                                and self._cgs_owns_document_extraction
                                and self._cgs_is_supported_document(fname, mime)
                            ):
                                media_urls.append(local_path)
                                media_types.append(mime)
                    else:
                        logger.warning("Mattermost: failed to download file %s: HTTP %s", fid, resp.status)
            except Exception as exc:
                logger.warning("Mattermost: error downloading file %s: %s", fid, exc)

        # Set message type based on downloaded media types.
        if media_types and msg_type == MessageType.TEXT:
            if any(m.startswith("image/") for m in media_types):
                msg_type = MessageType.PHOTO
            elif any(m.startswith("audio/") for m in media_types):
                msg_type = MessageType.VOICE
            elif media_types:
                msg_type = MessageType.DOCUMENT

        source = self.build_source(
            chat_id=channel_id,
            chat_type=chat_type,
            user_id=sender_id,
            user_name=sender_name,
            thread_id=thread_id,
            bot_id=self._bot_user_id,
        )

        cgs_context_package = await self._cgs_context_package_with_ocr_wait(
            post=post,
            team_id=team_id,
            channel_id=channel_id,
            thread_id=thread_id or post_id,
            sender_id=sender_id,
            message_text=message_text,
        )
        agent_message_text = message_text
        cgs_context_text = self._format_cgs_context_for_prompt(cgs_context_package)
        if cgs_context_text:
            agent_message_text = f"{cgs_context_text}\n\nUser message:\n{message_text}"
            self._cgs_context_by_reply_to[post_id] = cgs_context_package
            self._cgs_context_by_thread[thread_id or post_id] = cgs_context_package

        event_metadata: Optional[Dict[str, Any]] = {}
        if cgs_context_package:
            event_metadata["context_package"] = cgs_context_package
        if task_id:
            reply_thread_id = post.get("root_id") or post_id
            event_metadata.update({
                "agent_task_id": task_id,
                "route_decision": {
                    "trigger_kind": route_decision.trigger_kind,
                    "intent": route_decision.intent,
                    "confidence": route_decision.confidence,
                    "primary_bot_id": tracked_bot_id if auto_triggered_by_intent else route_decision.primary_bot_id,
                    "primary_username": bot_identity if auto_triggered_by_intent else route_decision.primary_username,
                    "visible_mode": route_decision.visible_mode,
                    "reason": route_decision.reason,
                },
            })
            if reply_thread_id:
                event_metadata["thread_id"] = str(reply_thread_id)
        if not event_metadata:
            event_metadata = None

        msg_event = MessageEvent(
            text=agent_message_text,
            message_type=msg_type,
            source=source,
            raw_message=post,
            message_id=post_id,
            media_urls=media_urls if media_urls else None,
            media_types=media_types if media_types else None,
            metadata=event_metadata,
        )

        smart_office_intent = (
            detect_smart_office_intent(message_text)
            if _should_enable_smart_office_for_event(
                message_text=message_text,
                route_decision=route_decision,
                metadata=event_metadata,
            )
            else ""
        )
        if smart_office_intent:
            try:
                from agent.skill_commands import build_skill_invocation_message

                context_package = await fetch_mattermost_context(self, smart_office_intent, source, post)
                user_instruction = (
                    f"User request:\n{message_text}\n\n"
                    f"{context_package}\n\n"
                    "Analyze the supplied Mattermost context and include the required Smart Office JSON envelope."
                )
                skill_message = build_skill_invocation_message(
                    "/smart-office",
                    user_instruction,
                    task_id=task_id,
                )
                if skill_message:
                    msg_event.text = skill_message
                    msg_event.auto_skill = None
                    metadata = dict(msg_event.metadata or {})
                    metadata["smart_office_intent"] = smart_office_intent
                    msg_event.metadata = metadata
                    logger.info(
                        "[SmartOffice:Intent] matched intent=%s post=%s channel=%s thread=%s",
                        smart_office_intent,
                        post_id,
                        channel_id,
                        thread_id or "",
                    )
            except Exception as exc:
                logger.warning("[SmartOffice:Intent] context injection failed post=%s error=%s", post_id, exc)

        mark_task("queued")
        await self.handle_message(msg_event)


class MultiMattermostAdapter(BasePlatformAdapter):
    """Aggregate multiple Mattermost bot accounts under one platform adapter."""

    def __init__(self, config: PlatformConfig):
        super().__init__(config, Platform.MATTERMOST)
        self._children: List[MattermostAdapter] = [
            MattermostAdapter(config, account)
            for account in (config.accounts or [])
            if isinstance(account, dict) and account.get("token")
        ]
        for child in self._children:
            child._multi_parent = self
        self._by_bot_id: Dict[str, MattermostAdapter] = {}
        self._message_owner: Dict[str, MattermostAdapter] = {}

    @property
    def name(self) -> str:
        return f"Mattermost({len(self._children)} accounts)"

    def set_message_handler(self, handler):
        super().set_message_handler(handler)
        for child in self._children:
            child.set_message_handler(handler)

    def set_fatal_error_handler(self, handler):
        super().set_fatal_error_handler(handler)
        for child in self._children:
            child.set_fatal_error_handler(handler)

    def set_session_store(self, session_store: Any) -> None:
        super().set_session_store(session_store)
        for child in self._children:
            child.set_session_store(session_store)

    def set_busy_session_handler(self, handler) -> None:
        super().set_busy_session_handler(handler)
        for child in self._children:
            child.set_busy_session_handler(handler)

    def available_bots(
        self,
        *,
        channel_id: str | None = None,
        channel_policy: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        bots: list[dict[str, Any]] = []
        policy = channel_policy or {}
        roster = policy.get("agent_roster") if isinstance(policy.get("agent_roster"), dict) else {}
        allowed_ids = {str(bot_id) for bot_id in roster.get("bot_ids") or [] if str(bot_id).strip()}
        pinned_ids = {str(bot_id) for bot_id in roster.get("pinned_bot_ids") or [] if str(bot_id).strip()}
        excluded_ids = {str(bot_id) for bot_id in roster.get("excluded_bot_ids") or [] if str(bot_id).strip()}
        constrained_ids = allowed_ids | pinned_ids
        for child in self._children:
            bot_id = child._bot_user_id or child._configured_bot_id
            username = child._bot_username or child._account_name
            if not bot_id and not username:
                continue
            if bot_id in excluded_ids:
                continue
            if channel_id and constrained_ids and bot_id not in constrained_ids:
                continue
            profile = get_agent_profile(bot_id)
            bots.append(
                {
                    "bot_id": bot_id,
                    "username": username,
                    "display_name": profile.get("display_name") or username,
                    **profile,
                }
            )
        return bots

    def adapters_by_bot_id(self) -> dict[str, MattermostAdapter]:
        adapters: dict[str, MattermostAdapter] = {}
        for child in self._children:
            bot_id = child._bot_user_id or child._configured_bot_id
            if bot_id:
                adapters[bot_id] = child
        return adapters

    async def connect(self) -> bool:
        if not self._children:
            logger.error("Mattermost: multi-account mode has no accounts with tokens")
            return False

        connected = 0
        for child in self._children:
            try:
                if await child.connect():
                    connected += 1
                    if child._bot_user_id:
                        self._by_bot_id[child._bot_user_id] = child
            except Exception as exc:
                logger.error("Mattermost: failed to connect child account: %s", exc)

        if connected:
            self._mark_connected()
            logger.info("Mattermost: connected %d/%d accounts", connected, len(self._children))
            return True
        return False

    async def disconnect(self) -> None:
        await asyncio.gather(
            *(child.disconnect() for child in self._children),
            return_exceptions=True,
        )
        self._mark_disconnected()

    def _select_child(self, metadata: Optional[Dict[str, Any]] = None) -> Optional[MattermostAdapter]:
        metadata = metadata or {}
        bot_id = metadata.get("bot_id")
        if bot_id and bot_id in self._by_bot_id:
            return self._by_bot_id[bot_id]
        return self._children[0] if self._children else None

    async def send(
        self,
        chat_id: str,
        content: str,
        reply_to: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> SendResult:
        child = self._select_child(metadata)
        if not child:
            return SendResult(success=False, error="No Mattermost account connected")
        result = await child.send(chat_id, content, reply_to=reply_to, metadata=metadata)
        if result.success and result.message_id:
            self._message_owner[result.message_id] = child
        return result

    async def get_chat_info(self, chat_id: str) -> Dict[str, Any]:
        child = self._select_child()
        if not child:
            return {"name": chat_id, "type": "channel"}
        return await child.get_chat_info(chat_id)

    async def send_gm_review_card(self, chat_id: str, review: Dict[str, Any]) -> SendResult:
        child = self._select_child({"bot_id": review.get("bot_id")})
        if not child:
            return SendResult(success=False, error="No Mattermost account connected")
        return await child.send_gm_review_card(chat_id, review)

    async def send_typing(
        self, chat_id: str, metadata: Optional[Dict[str, Any]] = None
    ) -> None:
        child = self._select_child(metadata)
        if child:
            await child.send_typing(chat_id, metadata=metadata)

    async def edit_message(
        self, chat_id: str, message_id: str, content: str
    ) -> SendResult:
        owner = self._message_owner.get(message_id)
        candidates: List[MattermostAdapter]
        if owner:
            candidates = [owner]
        else:
            candidates = list(self._children)

        if not candidates:
            return SendResult(success=False, error="No Mattermost account connected")

        last_result: Optional[SendResult] = None
        for child in candidates:
            result = await child.edit_message(chat_id, message_id, content)
            if result.success:
                if result.message_id:
                    self._message_owner[result.message_id] = child
                self._message_owner[message_id] = child
                return result
            last_result = result

        attempted = ", ".join(
            f"@{child._bot_username or child._account_name}({child._bot_user_id})"
            for child in candidates
        )
        logger.warning(
            "Mattermost: edit-failed message=%s bots=[%s] error=%s",
            message_id,
            attempted,
            last_result.error if last_result else "unknown",
        )
        return last_result or SendResult(success=False, error="Failed to edit post")
