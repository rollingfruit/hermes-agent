"""Dispatch helpers for Mattermost multi-Agent collaborative tasks."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Any

from gateway.agent_task_ledger import list_agent_tasks, make_task_id, upsert_agent_task
from gateway.collaboration_task_store import (
    finalize_collaboration_task,
    get_collaboration_task,
    publish_final_artifacts,
    update_subtask,
)
from gateway.platforms.base import MessageEvent, MessageType

logger = logging.getLogger(__name__)

_TERMINAL_STATUSES = {"replied", "failed", "dropped", "cancelled", "contributed", "published"}
_LIST_ITEM_RE = re.compile(
    r"^\s*(?:[-*]|\d+[.)、])\s*(?:\*\*)?(?P<title>[^*\n：:—-]{2,40}?)(?:\*\*)?\s*(?:[-—:：]|$)",
    re.MULTILINE,
)
_BOLD_LABELED_ITEM_RE = re.compile(
    r"\*\*[^*\n]{0,24}?风险\s*\d+\s*[：:]\s*(?P<title>[^*\n]{2,40})\*\*"
)
_RISK_ITEM_RE = re.compile(r"^\s*(?:[-*]|\d+[.)、])\s*(?:\*\*)?(?P<title>[^*\n：:—-]{2,40}?风险)(?:\*\*)?", re.MULTILINE)
_BOLD_RISK_RE = re.compile(r"\*\*(?P<title>[^*\n]{2,40}?风险)\*\*")
_CATEGORY_LABELS = (
    "产品体验风险",
    "技术实现风险",
    "测试风险",
    "安全风险",
    "运营风险",
    "协作风险",
)


def _collaboration_subtask_delivered(task_id: str, bot_id: str) -> bool | None:
    task = get_collaboration_task(task_id)
    if not task:
        return None
    for subtask in task.get("subtasks") or []:
        if not isinstance(subtask, dict):
            continue
        if str(subtask.get("bot_id") or "") != str(bot_id or ""):
            continue
        status = str(subtask.get("status") or "")
        if status in {"failed", "dropped", "cancelled", "contributed", "published"}:
            return True
        if status != "replied":
            return False
        visibility = str(subtask.get("visibility") or "public").strip().lower()
        if visibility in {"internal", "hidden", "private"}:
            return True
        return str(subtask.get("current_step") or "") == "reply delivered"
    return None


async def _wait_for_agent_task(
    task_id: str,
    post_id: str,
    *,
    timeout_seconds: float = 180.0,
    collab_task_id: str = "",
    bot_id: str = "",
) -> None:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        if collab_task_id and bot_id:
            delivered = _collaboration_subtask_delivered(collab_task_id, bot_id)
            if delivered is True:
                return
            if delivered is False:
                await asyncio.sleep(1.5)
                continue
        tasks = list_agent_tasks(post_ids=[post_id], limit=20)
        for task in tasks:
            if str(task.get("task_id") or "") != task_id:
                continue
            if str(task.get("status") or "") in _TERMINAL_STATUSES:
                return
        await asyncio.sleep(1.5)
    logger.warning("Timed out waiting for collaboration Agent task %s", task_id)


def _clean_summary_item(text: str) -> str:
    item = re.sub(r"[*`_#>\[\]（）()]", "", text or "")
    item = re.sub(r"^(?:产品体验|技术实现|测试|安全|运营|协作)?风险\s*\d+\s*[：:]", "", item)
    item = re.sub(r"\s+", "", item)
    item = item.strip(" -*：:，,。.；;")
    if item.endswith("风险风险"):
        item = item[:-2]
    return item[:25]


def _focus_artifact_content(content: str, category: str = "") -> str:
    """Drop quoted upstream context and keep the Agent's own answer area."""
    text = content or ""
    if category:
        compact_category = re.sub(r"\s+", "", category)
        category_pattern = re.compile(
            rf"\*?\*?\s*{re.escape(compact_category)}\s*(?:\d+)?\s*[：:]\s*\*?\*?",
            re.IGNORECASE,
        )
        normalized = re.sub(r"\s+", "", text)
        matches = list(category_pattern.finditer(normalized))
        if matches:
            # Map the compact match offset back to the original text by counting
            # non-space characters. This preserves the original lines for item parsing.
            target_compact_offset = matches[-1].end()
            count = 0
            for idx, char in enumerate(text):
                if char.isspace():
                    continue
                count += 1
                if count >= target_compact_offset:
                    return text[idx + 1:]
    markers = (
        "现在输出我的",
        "现在我来输出",
        "现在输出",
        "以下是我的分析结果",
        "输出我的",
        "我的2个",
        "## ",
    )
    best = -1
    for marker in markers:
        idx = text.rfind(marker)
        if idx > best:
            best = idx
    return text[best:] if best >= 0 else text


def _extract_risk_items(content: str, *, max_items: int = 2, category: str = "") -> list[str]:
    """Extract concise risk titles from a verbose Agent artifact."""
    items: list[str] = []
    for match in _BOLD_LABELED_ITEM_RE.finditer(content or ""):
        item = _clean_summary_item(match.group("title"))
        if item and item not in items:
            items.append(item)
        if len(items) >= max_items:
            return items

    content = _focus_artifact_content(content, category=category)
    for pattern in (_LIST_ITEM_RE, _RISK_ITEM_RE, _BOLD_RISK_RE):
        for match in pattern.finditer(content or ""):
            item = _clean_summary_item(match.group("title"))
            if (
                not item
                or "输出" in item
                or item.startswith("@")
                or "Agent，我" in item
                or item in _CATEGORY_LABELS
                or re.fullmatch(r".*风险\d+", item)
            ):
                continue
            if item not in items:
                items.append(item)
            if len(items) >= max_items:
                return items
    return items


def _category_for_subtask(subtask: dict[str, Any]) -> str:
    text = str(subtask.get("assigned_instruction") or "")
    username = str(subtask.get("bot_username") or subtask.get("bot_id") or "Agent")
    direct = re.search(
        rf"@?{re.escape(username)}\s*只输出\s*\d*\s*个?\s*(?P<label>[^；;，,\n。]*?风险)",
        text,
    )
    if direct:
        label = _clean_summary_item(direct.group("label"))
        if label:
            return label
    for match in re.finditer(re.escape(username), text):
        nearby = text[match.start():match.start() + 140]
        if "只输出" not in nearby:
            continue
        for label in _CATEGORY_LABELS:
            if label in nearby:
                return label
    for label in _CATEGORY_LABELS:
        if label in text:
            return label
    return f"@{username}"


def _build_final_summary(task: dict[str, Any]) -> str:
    """Build a deterministic final collaboration summary from stored artifacts."""
    subtasks = [item for item in (task.get("subtasks") or []) if isinstance(item, dict)]
    artifacts = [item for item in (task.get("artifacts") or []) if isinstance(item, dict)]
    if len(subtasks) < 2 or not artifacts:
        return ""
    artifacts_by_bot: dict[str, list[dict[str, Any]]] = {}
    for artifact in artifacts:
        artifacts_by_bot.setdefault(str(artifact.get("bot_id") or ""), []).append(artifact)

    lines = ["**多 Agent 协作汇总**", ""]
    total = 0
    seen: set[str] = set()
    for subtask in subtasks:
        bot_id = str(subtask.get("bot_id") or "")
        category = _category_for_subtask(subtask)
        content = "\n".join(str(item.get("content") or "") for item in artifacts_by_bot.get(bot_id, []))
        items = [item for item in _extract_risk_items(content, category=category) if item not in seen]
        if not items:
            preview = str((artifacts_by_bot.get(bot_id) or [{}])[-1].get("preview") or "").strip()
            if preview:
                items = [_clean_summary_item(preview)]
        if not items:
            continue
        lines.append(f"**{category}**")
        for item in items[:2]:
            if not item or item in seen:
                continue
            seen.add(item)
            total += 1
            lines.append(f"{total}. {item}")
        lines.append("")

    if total == 0:
        return ""
    lines.append(f"_已汇总 {len(artifacts)} 个 Agent 的输出，共 {total} 条。_")
    return "\n".join(lines).strip()


async def _publish_final_summary(
    *,
    collab_task_id: str,
    channel_id: str,
    root_thread_id: str,
    subtasks: list[dict[str, Any]],
    adapters_by_bot_id: dict[str, Any],
) -> None:
    task = get_collaboration_task(collab_task_id)
    if not task:
        return
    summary = _build_final_summary(task)
    if not summary:
        return
    publisher = None
    for subtask in subtasks:
        publisher = adapters_by_bot_id.get(str(subtask.get("bot_id") or ""))
        if publisher:
            break
    if not publisher:
        return
    result = await publisher.send(
        channel_id,
        summary,
        metadata={
            "thread_id": root_thread_id,
            "props": {
                "hermes_collaboration_task_id": collab_task_id,
                "hermes_collaboration_final": True,
            },
        },
    )
    if result.success:
        finalize_collaboration_task(task_id=collab_task_id, final_summary=summary)
        logger.info("Published collaboration summary task=%s message=%s", collab_task_id, result.message_id)
    else:
        finalize_collaboration_task(task_id=collab_task_id, final_summary=summary, status="finalize_failed")
        logger.warning("Failed to publish collaboration summary task=%s error=%s", collab_task_id, result.error)


def _subtask_is_public(subtask: dict[str, Any]) -> bool:
    visibility = str(subtask.get("visibility") or "public").strip().lower()
    return visibility not in {"internal", "hidden", "private"}


def _task_breakdown_message(subtasks: list[dict[str, Any]]) -> str:
    lines = ["**多 Agent 任务拆解**", ""]
    for idx, subtask in enumerate(subtasks, start=1):
        username = str(subtask.get("bot_username") or subtask.get("bot_id") or "Agent")
        title = str(subtask.get("subtask_title") or "").strip()
        role = str(subtask.get("assignment_role") or "").strip()
        label = role or re.sub(r"^Step\s+\d+\s*:\s*", "", title).strip() or "协作任务"
        lines.append(f"{idx}. @{username}：{label}")
    lines.append("")
    lines.append("各 Agent 将按顺序在本 Thread 中回复，最后由收尾 Agent 汇总。")
    return "\n".join(lines)


async def _publish_task_breakdown(
    *,
    collab_task_id: str,
    channel_id: str,
    root_thread_id: str,
    subtasks: list[dict[str, Any]],
    adapters_by_bot_id: dict[str, Any],
) -> None:
    if len(subtasks) < 2:
        return
    publisher = None
    for subtask in subtasks:
        publisher = adapters_by_bot_id.get(str(subtask.get("bot_id") or ""))
        if publisher:
            break
    if not publisher:
        return
    result = await publisher.send(
        channel_id,
        _task_breakdown_message(subtasks),
        metadata={
            "thread_id": root_thread_id,
            "props": {
                "hermes_collaboration_task_id": collab_task_id,
                "hermes_collaboration_plan": True,
            },
        },
    )
    if result.success:
        logger.info("Published collaboration task breakdown task=%s message=%s", collab_task_id, result.message_id)
    else:
        logger.warning("Failed to publish collaboration task breakdown task=%s error=%s", collab_task_id, result.error)


async def dispatch_subtasks(
    *,
    collab_task_id: str,
    post: dict[str, Any],
    channel_id: str,
    chat_type: str,
    sender_id: str,
    sender_name: str,
    thread_id: str | None,
    subtasks: list[dict[str, Any]],
    adapters_by_bot_id: dict[str, Any],
    publish_final_summary: bool = False,
    finalizer_subtask: dict[str, Any] | None = None,
) -> None:
    """Send synthetic MessageEvents to the mentioned bot adapters."""
    root_thread_id = thread_id or str(post.get("id") or "")

    await _publish_task_breakdown(
        collab_task_id=collab_task_id,
        channel_id=channel_id,
        root_thread_id=root_thread_id,
        subtasks=subtasks,
        adapters_by_bot_id=adapters_by_bot_id,
    )

    async def dispatch_one(subtask: dict[str, Any], *, finalizer: bool = False) -> None:
        bot_id = str(subtask.get("bot_id") or "")
        adapter = adapters_by_bot_id.get(bot_id)
        public_response = finalizer or _subtask_is_public(subtask)
        agent_task_id = str(
            subtask.get("agent_task_id")
            or make_task_id(post.get("id", ""), bot_id)
        )
        if finalizer:
            agent_task_id = str(subtask.get("agent_task_id") or f"{make_task_id(post.get('id', ''), bot_id)}:finalizer")
        if not adapter:
            upsert_agent_task(
                task_id=agent_task_id,
                post_id=str(post.get("id") or ""),
                channel_id=channel_id,
                thread_id=root_thread_id,
                bot_id=bot_id,
                bot_username=str(subtask.get("bot_username") or ""),
                status="failed",
                reason="bot_adapter_unavailable",
                collaboration_task_id=collab_task_id,
                assigned_instruction=str(subtask.get("assigned_instruction") or ""),
            )
            update_subtask(task_id=collab_task_id, bot_id=bot_id, status="failed", current_step="bot adapter unavailable")
            return

        source = adapter.build_source(
            chat_id=channel_id,
            chat_type=chat_type,
            user_id=sender_id,
            user_name=sender_name,
            thread_id=root_thread_id,
            bot_id=bot_id,
        )
        event = MessageEvent(
            text=str(subtask.get("assigned_instruction") or post.get("message") or ""),
            message_type=MessageType.TEXT,
            source=source,
            raw_message=post,
            message_id=str(post.get("id") or ""),
            metadata={
                "agent_task_id": agent_task_id,
                "collaboration_task_id": collab_task_id,
                "subtask_id": str(subtask.get("subtask_id") or ""),
                "subtask_title": str(subtask.get("subtask_title") or ""),
                "assigned_instruction": str(subtask.get("assigned_instruction") or ""),
                "bot_id": bot_id,
                "bot_username": str(subtask.get("bot_username") or ""),
                "thread_id": root_thread_id,
                "visibility": "public" if public_response else "internal",
                "suppress_public_response": not public_response,
                "trigger_kind": "collaboration_finalizer" if finalizer else "collaboration_dispatch",
                "disable_smart_office": True,
            },
        )
        update_subtask(
            task_id=collab_task_id,
            bot_id=bot_id,
            status="queued",
            current_step="finalizer queued" if finalizer else "queued",
        )
        if finalizer:
            upsert_agent_task(
                task_id=agent_task_id,
                post_id=str(post.get("id") or ""),
                channel_id=channel_id,
                thread_id=root_thread_id,
                bot_id=bot_id,
                bot_username=str(subtask.get("bot_username") or ""),
                status="queued",
                sender_id=sender_id,
                sender_name=sender_name,
                message_preview=str(post.get("message") or ""),
                collaboration_task_id=collab_task_id,
                subtask_id=str(subtask.get("subtask_id") or ""),
                assigned_instruction=str(subtask.get("assigned_instruction") or ""),
                subtask_title=str(subtask.get("subtask_title") or "Finalizer"),
                current_step="finalizer queued",
                visibility="primary",
                trigger_kind="collaboration_finalizer",
                initiator_post_id=str(post.get("id") or ""),
            )
        try:
            await adapter.handle_message(event)
            await _wait_for_agent_task(
                str(event.metadata.get("agent_task_id") or ""),
                str(post.get("id") or ""),
                collab_task_id=collab_task_id if not finalizer else "",
                bot_id=bot_id if not finalizer else "",
            )
        except Exception as exc:
            logger.warning("Collaboration subtask dispatch failed: %s", exc)
            upsert_agent_task(
                task_id=str(event.metadata.get("agent_task_id") or agent_task_id),
                post_id=str(post.get("id") or ""),
                channel_id=channel_id,
                thread_id=root_thread_id,
                bot_id=bot_id,
                bot_username=str(subtask.get("bot_username") or ""),
                status="failed",
                reason=str(exc)[:240],
                collaboration_task_id=collab_task_id,
                assigned_instruction=str(subtask.get("assigned_instruction") or ""),
            )

    for subtask in subtasks:
        await dispatch_one(subtask)

    if finalizer_subtask:
        logger.info(
            "Dispatching collaboration finalizer task=%s bot=%s",
            collab_task_id,
            finalizer_subtask.get("bot_username") or finalizer_subtask.get("bot_id"),
        )
        await dispatch_one(finalizer_subtask, finalizer=True)

    try:
        published_artifacts = publish_final_artifacts(collab_task_id)
        if published_artifacts:
            logger.info(
                "Published collaboration workspace artifacts task=%s paths=%s",
                collab_task_id,
                published_artifacts,
            )
    except Exception as exc:
        logger.warning("Collaboration workspace artifact publish failed task=%s error=%s", collab_task_id, exc)

    if not publish_final_summary:
        finalize_collaboration_task(task_id=collab_task_id, final_summary="", status="completed")
        logger.info("Skipped forced collaboration summary task=%s", collab_task_id)
        return

    try:
        await _publish_final_summary(
            collab_task_id=collab_task_id,
            channel_id=channel_id,
            root_thread_id=root_thread_id,
            subtasks=subtasks,
            adapters_by_bot_id=adapters_by_bot_id,
        )
    except Exception as exc:
        logger.warning("Collaboration final summary failed: %s", exc)
