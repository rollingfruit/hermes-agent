"""Lightweight Agent task ledger for Mattermost multi-bot visibility."""

from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path
from typing import Any

from hermes_constants import get_hermes_home

logger = logging.getLogger(__name__)

LEDGER_FILENAME = "agent_task_ledger.json"
MAX_TASKS = 1000
TERMINAL_STATUSES = {"replied", "failed", "dropped", "cancelled", "contributed", "published"}

_LOCK = threading.RLock()


def _ledger_path() -> Path:
    return get_hermes_home() / LEDGER_FILENAME


def make_task_id(post_id: str, bot_id: str) -> str:
    return f"{post_id}:{bot_id}" if post_id and bot_id else f"{post_id or 'post'}:{bot_id or 'bot'}"


def _read_ledger(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"tasks": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8") or "{}")
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("Failed to read Agent task ledger %s: %s", path, exc)
        return {"tasks": {}}
    if not isinstance(data, dict):
        return {"tasks": {}}
    tasks = data.get("tasks")
    if not isinstance(tasks, dict):
        data["tasks"] = {}
    return data


def _write_ledger(path: Path, data: dict[str, Any]) -> None:
    tasks = data.get("tasks")
    if isinstance(tasks, dict) and len(tasks) > MAX_TASKS:
        ordered = sorted(
            tasks.items(),
            key=lambda item: float((item[1] or {}).get("updated_at") or 0),
            reverse=True,
        )
        data["tasks"] = dict(ordered[:MAX_TASKS])
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(path)


def upsert_agent_task(
    *,
    task_id: str | None = None,
    post_id: str,
    channel_id: str,
    thread_id: str | None,
    bot_id: str,
    bot_username: str,
    status: str,
    reason: str = "",
    sender_id: str = "",
    sender_name: str = "",
    message_preview: str = "",
    collaboration_task_id: str = "",
    subtask_id: str = "",
    current_step: str = "",
    artifact_refs: list[str] | None = None,
    assigned_instruction: str = "",
    output_preview: str = "",
    subtask_title: str = "",
    visibility: str = "",
    trigger_kind: str = "",
    initiator_post_id: str = "",
    source_post_id: str = "",
    reply_post_id: str = "",
    reply_channel_id: str = "",
    reply_thread_id: str = "",
) -> dict[str, Any]:
    """Create or update a single bot task for a triggering Mattermost post."""
    task_id = task_id or make_task_id(post_id, bot_id)
    now = time.time()
    path = _ledger_path()
    with _LOCK:
        data = _read_ledger(path)
        tasks = data.setdefault("tasks", {})
        existing = tasks.get(task_id) if isinstance(tasks, dict) else None
        if not isinstance(existing, dict):
            existing = {
                "task_id": task_id,
                "post_id": post_id,
                "channel_id": channel_id,
                "thread_id": thread_id or "",
                "bot_id": bot_id,
                "bot_username": bot_username,
                "sender_id": sender_id,
                "sender_name": sender_name,
                "message_preview": message_preview[:240],
                "created_at": now,
            }
        optional_updates: dict[str, Any] = {}
        if collaboration_task_id:
            optional_updates["collaboration_task_id"] = collaboration_task_id
        if subtask_id:
            optional_updates["subtask_id"] = subtask_id
        if current_step:
            optional_updates["current_step"] = current_step[:240]
        if artifact_refs is not None:
            optional_updates["artifact_refs"] = list(artifact_refs)
        if assigned_instruction:
            optional_updates["assigned_instruction"] = assigned_instruction[:2000]
        if output_preview:
            optional_updates["output_preview"] = output_preview[:1000]
        if subtask_title:
            optional_updates["subtask_title"] = subtask_title[:240]
        if visibility:
            optional_updates["visibility"] = visibility
        if trigger_kind:
            optional_updates["trigger_kind"] = trigger_kind
        if initiator_post_id:
            optional_updates["initiator_post_id"] = initiator_post_id
        if source_post_id:
            optional_updates["source_post_id"] = source_post_id
        if reply_post_id:
            optional_updates["reply_post_id"] = reply_post_id
        if reply_channel_id:
            optional_updates["reply_channel_id"] = reply_channel_id
        if reply_thread_id:
            optional_updates["reply_thread_id"] = reply_thread_id
        existing.update(
            {
                "status": status,
                "reason": reason or "",
                "updated_at": now,
            }
        )
        existing.update(optional_updates)
        if status == "running" and not existing.get("started_at"):
            existing["started_at"] = now
        if status in TERMINAL_STATUSES:
            existing["ended_at"] = now
        tasks[task_id] = existing
        _write_ledger(path, data)
        return dict(existing)


def list_agent_tasks(
    *,
    post_ids: list[str] | None = None,
    channel_id: str | None = None,
    thread_id: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """Return recent ledger tasks filtered by post/channel/thread."""
    post_filter = {str(pid) for pid in (post_ids or []) if str(pid).strip()}
    channel_filter = str(channel_id or "").strip()
    thread_filter = str(thread_id or "").strip()
    path = _ledger_path()
    with _LOCK:
        data = _read_ledger(path)
    raw_tasks = data.get("tasks") if isinstance(data, dict) else {}
    if not isinstance(raw_tasks, dict):
        return []
    tasks: list[dict[str, Any]] = []
    for task in raw_tasks.values():
        if not isinstance(task, dict):
            continue
        if post_filter and str(task.get("post_id") or "") not in post_filter:
            continue
        if channel_filter and str(task.get("channel_id") or "") != channel_filter:
            continue
        if thread_filter and str(task.get("thread_id") or "") != thread_filter:
            continue
        tasks.append(dict(task))
    tasks.sort(key=lambda item: (str(item.get("post_id") or ""), float(item.get("created_at") or 0), str(item.get("bot_username") or "")))
    return tasks[-max(1, limit):]
