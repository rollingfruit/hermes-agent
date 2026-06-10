"""Smart Office intent detection and Mattermost context packaging."""

from __future__ import annotations

import json
import logging
import re
from typing import Any

logger = logging.getLogger(__name__)

SMART_OFFICE_PROP = "hermes_smart_office"

_TODO_RE = re.compile(r"(待办|代办|todo|action\s*items?|行动项)", re.IGNORECASE)
_TODO_CONTEXT_RE = re.compile(
    r"(mattermost|thread|channel|讨论串|消息列|这个串|本串|这个频道|本频道|频道|群聊|聊天记录|这些消息|"
    r"这段讨论|上面|前面|会议|纪要|会后|文档|document|doc|meeting|conversation|messages?)",
    re.IGNORECASE,
)
_INSIGHT_RE = re.compile(r"(关键信息|风险|决策|待确认|open questions?|blockers?|key information|insights?)", re.IGNORECASE)
_SUMMARY_RE = re.compile(r"(总结|摘要|概括|汇总|recap|summary|summarize|digest)", re.IGNORECASE)
_CONTEXT_RE = re.compile(
    r"(mattermost|thread|channel|讨论串|消息列|这个串|本串|这个频道|本频道|频道|群聊|聊天记录|这些消息|"
    r"这段讨论|上面|前面|未读|conversation|messages?)",
    re.IGNORECASE,
)
_MATTERMOST_ID_RE = re.compile(r"\b[a-z0-9]{26}\b")


def detect_smart_office_intent(message_text: str) -> str:
    """Return the smart-office action for a user request, or an empty string."""
    text = message_text or ""
    if not text.strip():
        return ""
    has_context_cue = bool(_CONTEXT_RE.search(text))
    if _TODO_RE.search(text) and _TODO_CONTEXT_RE.search(text):
        return "action_items"
    if has_context_cue and _INSIGHT_RE.search(text):
        return "channel_insights"
    if has_context_cue and _SUMMARY_RE.search(text):
        return "thread_summary" if re.search(r"(thread|讨论串|消息列|这个串|本串)", text, re.IGNORECASE) else "channel_summary"
    return ""


def _post_username(post: dict[str, Any], user_lookup: dict[str, str] | None = None) -> str:
    props = post.get("props") if isinstance(post.get("props"), dict) else {}
    user_id = str(post.get("user_id") or "")
    if user_lookup and user_id:
        username = user_lookup.get(user_id)
        if username:
            return username
    return str(props.get("username") or post.get("user_name") or post.get("username") or user_id or "unknown")


def _format_post(
    post: dict[str, Any],
    *,
    site_url: str,
    team_name: str,
    user_lookup: dict[str, str] | None = None,
) -> str:
    post_id = str(post.get("id") or "")
    root_id = str(post.get("root_id") or "")
    created = int(post.get("create_at") or 0)
    username = _post_username(post, user_lookup)
    message = str(post.get("message") or "").strip()
    permalink = f"{site_url.rstrip('/')}/{team_name}/pl/{post_id}" if site_url and team_name and post_id else ""
    return (
        f"- post_id: {post_id}\n"
        f"  root_id: {root_id}\n"
        f"  author: @{username}\n"
        f"  create_at: {created}\n"
        f"  permalink: {permalink}\n"
        f"  text: {message[:1600]}"
    )


def _sort_posts(post_list: dict[str, Any]) -> list[dict[str, Any]]:
    posts_by_id = post_list.get("posts") if isinstance(post_list.get("posts"), dict) else {}
    order = post_list.get("order") if isinstance(post_list.get("order"), list) else []
    posts: list[dict[str, Any]] = []
    for post_id in order:
        post = posts_by_id.get(post_id)
        if isinstance(post, dict):
            posts.append(post)
    if not posts and isinstance(posts_by_id, dict):
        posts = [post for post in posts_by_id.values() if isinstance(post, dict)]
        posts.sort(key=lambda item: (int(item.get("create_at") or 0), str(item.get("id") or "")))
    return [
        post for post in posts
        if not post.get("delete_at") and not str(post.get("type") or "").startswith("system_")
    ]


async def _fetch_user_lookup(adapter: Any, posts: list[dict[str, Any]]) -> dict[str, str]:
    user_ids = sorted({
        str(post.get("user_id") or "")
        for post in posts
        if post.get("user_id")
    })
    if not user_ids:
        return {}
    try:
        users = await adapter._api_post("users/ids", user_ids)
    except Exception as exc:
        logger.info("[SmartOffice:Context] user lookup failed error=%s", exc)
        return {}
    if not isinstance(users, list):
        return {}
    lookup: dict[str, str] = {}
    for user in users:
        if not isinstance(user, dict):
            continue
        user_id = str(user.get("id") or "")
        username = str(user.get("username") or user.get("nickname") or "")
        if user_id and username:
            lookup[user_id] = username
    return lookup


async def fetch_mattermost_context(adapter: Any, intent: str, source: Any, raw_post: dict[str, Any] | None = None) -> str:
    """Fetch a bounded Mattermost context package using the bot adapter."""
    raw_post = raw_post or {}
    channel_id = str(getattr(source, "chat_id", "") or raw_post.get("channel_id") or "")
    thread_id = str(getattr(source, "thread_id", "") or raw_post.get("root_id") or "")
    current_post_id = str(raw_post.get("id") or "")
    root_id = thread_id or current_post_id
    team_name = (
        getattr(adapter, "_team_name", "")
        or adapter.config.extra.get("team_name", "")
        or adapter.config.extra.get("team", "")
        or "hw"
    )
    site_url = getattr(adapter, "_base_url", "")

    limit = 80 if intent == "action_items" else 40
    posts: list[dict[str, Any]] = []
    scope = "channel"
    if root_id and (thread_id or intent == "thread_summary"):
        scope = "thread"
        post_list = await adapter._api_get(f"posts/{root_id}/thread")
        posts = _sort_posts(post_list)
    if not posts and channel_id:
        post_list = await adapter._api_get(f"channels/{channel_id}/posts?page=0&per_page={limit}")
        posts = _sort_posts(post_list)
        scope = "channel"
    posts = posts[-limit:]
    user_lookup = await _fetch_user_lookup(adapter, posts)

    logger.info(
        "[SmartOffice:Context] intent=%s scope=%s channel=%s thread=%s posts=%s users=%s",
        intent,
        scope,
        channel_id,
        root_id if scope == "thread" else "",
        len(posts),
        len(user_lookup),
    )

    post_ids = [str(post.get("id") or "") for post in posts if post.get("id")]
    lines = [
        "[Smart Office Context Package]",
        f"action: {intent}",
        f"scope: {scope}",
        f"channel_id: {channel_id}",
        f"thread_id: {root_id if scope == 'thread' else ''}",
        f"current_post_id: {current_post_id}",
        f"available_post_ids: {', '.join(post_ids)}",
        "Important display rules:",
        "- In visible Markdown, use usernames and human-readable labels only.",
        "- Do not print Mattermost post IDs or user IDs in the visible Markdown.",
        "- Put source post IDs only inside the final JSON envelope source_post_ids fields.",
        "messages:",
    ]
    lines.extend(_format_post(post, site_url=site_url, team_name=team_name, user_lookup=user_lookup) for post in posts)
    lines.append("[End Smart Office Context Package]")
    return "\n".join(lines)


def _extract_json_block(text: str) -> tuple[str, str]:
    fenced = list(re.finditer(r"```(?:json)?\s*(\{[\s\S]*?\})\s*```", text or "", re.IGNORECASE))
    if fenced:
        match = fenced[-1]
        clean_text = (text[:match.start()] + text[match.end():]).strip()
        return clean_text, match.group(1).strip()

    start = (text or "").rfind('{"cards"')
    if start >= 0:
        candidate = text[start:].strip()
        end = candidate.rfind("}")
        if end >= 0:
            return text[:start].strip(), candidate[:end + 1]
    return text or "", ""


def split_smart_office_envelope(content: str) -> tuple[str, dict[str, Any] | None]:
    """Split a Markdown response and trailing Smart Office JSON envelope."""
    markdown, raw_json = _extract_json_block(content)
    if not raw_json:
        return content, None
    try:
        envelope = json.loads(raw_json)
    except json.JSONDecodeError as exc:
        logger.info("[SmartOffice:JSON_Extract] parse_failed error=%s raw=%s", exc, raw_json[:500])
        return content, None
    cards = envelope.get("cards") if isinstance(envelope, dict) else None
    if not isinstance(cards, list) or not cards:
        return content, None
    logger.info("[SmartOffice:JSON_Extract] parsed cards=%s", len(cards))
    markdown = sanitize_smart_office_markdown(markdown)
    return markdown or "Smart Office analysis complete.", envelope


def sanitize_smart_office_markdown(markdown: str) -> str:
    """Remove internal Mattermost IDs from visible Smart Office prose."""
    text = markdown or ""
    if not text:
        return text

    # Remove citation groups such as [postid] or [postid, postid]. The
    # structured card payload still keeps source_post_ids for clickable source
    # badges, so showing raw IDs in prose is redundant and noisy.
    text = re.sub(
        r"\s*\[(?:\s*[a-z0-9]{26}\s*,?)+\]",
        "",
        text,
    )

    # Avoid turning internal user IDs into broken @mentions in Mattermost.
    text = re.sub(r"@([a-z0-9]{26})", "成员", text)

    # Clean up occasional leftover bare IDs while preserving normal words and
    # explicit E2E markers such as SMARTOFFICE-E2E-...
    text = _MATTERMOST_ID_RE.sub("", text)
    text = re.sub(r"[ \t]{2,}", " ", text)
    text = re.sub(r"\s+([，。；：,.])", r"\1", text)
    text = re.sub(r"([（(])\s*([）)])", "", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()
