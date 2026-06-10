"""Shared task memory and artifacts for multi-Agent Mattermost collaboration."""

from __future__ import annotations

import json
import logging
import re
import shutil
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from hermes_constants import get_hermes_home

logger = logging.getLogger(__name__)

STORE_FILENAME = "collaboration_tasks.json"
MAX_TASKS = 300
_LOCK = threading.RLock()


def _store_path() -> Path:
    return get_hermes_home() / STORE_FILENAME


def _read_store(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"tasks": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8") or "{}")
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("Failed to read collaboration task store %s: %s", path, exc)
        return {"tasks": {}}
    if not isinstance(data, dict):
        return {"tasks": {}}
    if not isinstance(data.get("tasks"), dict):
        data["tasks"] = {}
    return data


def _write_store(path: Path, data: dict[str, Any]) -> None:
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


def create_collaboration_task(
    *,
    post_id: str,
    channel_id: str,
    thread_id: str | None,
    sender_id: str,
    sender_name: str,
    message_text: str,
    mentions: list[dict[str, Any]],
) -> dict[str, Any]:
    """Initialize a collaborative task and its planned subtasks."""
    now = time.time()
    task_id = f"collab:{post_id}:{uuid.uuid4().hex[:10]}"
    workspace_path = ""
    task_workspace_path = ""
    try:
        from gateway.bot_workspace import ensure_channel_task_workspace, ensure_channel_workspace

        channel_workspace = ensure_channel_workspace(channel_id)
        task_workspace = ensure_channel_task_workspace(channel_id, task_id)
        workspace_path = str(channel_workspace.get("root") or "")
        task_workspace_path = str(task_workspace.get("root") or "")
    except Exception as exc:  # noqa: BLE001
        logger.debug("Failed to initialize collaboration workspace task=%s: %s", task_id, exc)
    subtasks = []
    for idx, mention in enumerate(mentions):
        bot_id = str(mention.get("bot_id") or "")
        subtask_id = f"{task_id}:{bot_id or idx}"
        subtasks.append(
            {
                "subtask_id": subtask_id,
                "bot_id": bot_id,
                "bot_username": str(mention.get("username") or ""),
                "display_name": str(mention.get("display_name") or mention.get("username") or bot_id),
                "mention_order": idx,
                "status": "planned",
                "subtask_title": str(mention.get("subtask_title") or f"Step {idx + 1}: @{mention.get('username') or bot_id}"),
                "assigned_instruction": str(mention.get("assigned_instruction") or ""),
                "visibility": str(mention.get("visibility") or "public"),
                "assignment_role": str(mention.get("assignment_role") or ""),
                "route_role": str(mention.get("route_role") or ""),
                "created_at": now,
                "updated_at": now,
            }
        )
    task = {
        "task_id": task_id,
        "post_id": post_id,
        "channel_id": channel_id,
        "thread_id": thread_id or "",
        "sender_id": sender_id,
        "sender_name": sender_name,
        "message_preview": (message_text or "")[:500],
        "status": "planned",
        "workspace_scope": "channel",
        "workspace_path": workspace_path,
        "task_workspace_path": task_workspace_path,
        "subtasks": subtasks,
        "artifacts": [],
        "created_at": now,
        "updated_at": now,
    }
    path = _store_path()
    with _LOCK:
        data = _read_store(path)
        data.setdefault("tasks", {})[task_id] = task
        _write_store(path, data)
    return dict(task)


def update_subtask(
    *,
    task_id: str,
    bot_id: str,
    status: str | None = None,
    current_step: str | None = None,
    output_preview: str | None = None,
    artifact_refs: list[str] | None = None,
) -> None:
    path = _store_path()
    now = time.time()
    with _LOCK:
        data = _read_store(path)
        task = data.get("tasks", {}).get(task_id)
        if not isinstance(task, dict):
            return
        for subtask in task.get("subtasks") or []:
            if not isinstance(subtask, dict):
                continue
            if str(subtask.get("bot_id") or "") != str(bot_id or ""):
                continue
            if status:
                subtask["status"] = status
            if current_step is not None:
                subtask["current_step"] = current_step
            if output_preview is not None:
                subtask["output_preview"] = output_preview[:1000]
            if artifact_refs is not None:
                subtask["artifact_refs"] = artifact_refs
            subtask["updated_at"] = now
            break
        task["updated_at"] = now
        _write_store(path, data)


def append_shared_artifact(
    *,
    task_id: str,
    bot_id: str,
    bot_username: str,
    content: str,
    artifact_type: str = "text",
) -> dict[str, Any] | None:
    """Append an Agent contribution to the shared task memory."""
    if not task_id or not content:
        return None
    now = time.time()
    artifact = {
        "artifact_id": f"artifact:{uuid.uuid4().hex[:12]}",
        "bot_id": bot_id,
        "bot_username": bot_username,
        "artifact_type": artifact_type,
        "content": content[:8000],
        "preview": content[:500],
        "created_at": now,
    }
    path = _store_path()
    with _LOCK:
        data = _read_store(path)
        task = data.get("tasks", {}).get(task_id)
        if not isinstance(task, dict):
            return None
        artifacts = task.setdefault("artifacts", [])
        if isinstance(artifacts, list):
            artifacts.append(artifact)
        task["status"] = "running"
        task["updated_at"] = now
        update_refs = [str(artifact["artifact_id"])]
        for subtask in task.get("subtasks") or []:
            if isinstance(subtask, dict) and str(subtask.get("bot_id") or "") == str(bot_id or ""):
                subtask["status"] = "contributed"
                subtask["artifact_refs"] = update_refs
                subtask["output_preview"] = content[:1000]
                subtask["updated_at"] = now
                break
        _write_store(path, data)
    return artifact


def finalize_collaboration_task(
    *,
    task_id: str,
    final_summary: str,
    status: str = "published",
) -> None:
    """Mark a collaborative task as finalized and store its published summary."""
    if not task_id:
        return
    path = _store_path()
    now = time.time()
    with _LOCK:
        data = _read_store(path)
        task = data.get("tasks", {}).get(task_id)
        if not isinstance(task, dict):
            return
        task["status"] = status
        task["final_summary"] = (final_summary or "")[:8000]
        task["updated_at"] = now
        _write_store(path, data)


def publish_final_artifacts(task_id: str) -> list[str]:
    """Publish task-level exports into the parent Channel workspace exports."""
    task = get_collaboration_task(task_id)
    if not task:
        return []
    workspace_path_raw = str(task.get("workspace_path") or "")
    task_workspace_path_raw = str(task.get("task_workspace_path") or "")
    if not workspace_path_raw or not task_workspace_path_raw:
        return []
    workspace_path = Path(workspace_path_raw)
    task_workspace_path = Path(task_workspace_path_raw)
    channel_exports = workspace_path / "exports"
    task_exports = task_workspace_path / "exports"
    if not workspace_path.exists():
        return []
    before = None
    try:
        from gateway.workspace_versions import snapshot_workspace

        before = snapshot_workspace(workspace_path)
    except Exception:
        before = None

    requested_exports = _requested_export_paths(str(task.get("message_preview") or ""))
    published: list[str] = []
    source_files = [path for path in task_exports.rglob("*") if path.is_file()] if task_exports.exists() else []

    if source_files:
        for idx, source in enumerate(source_files):
            targets = requested_exports if idx == 0 and requested_exports else [f"exports/{source.name}"]
            for rel_target in targets:
                target = _safe_channel_export_target(channel_exports, rel_target)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target)
                rel = target.relative_to(workspace_path).as_posix()
                if rel not in published:
                    published.append(rel)
    elif requested_exports:
        content = _artifact_markdown(task)
        for rel_target in requested_exports:
            target = _safe_channel_export_target(channel_exports, rel_target)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
            published.append(target.relative_to(workspace_path).as_posix())

    if published:
        _update_published_artifacts(task_id, published)
        try:
            from gateway.workspace_versions import record_workspace_changes

            record_workspace_changes(
                root=workspace_path,
                scope="channel",
                workspace_id=str(task.get("channel_id") or ""),
                before=before,
                actor_bot_id="collaboration",
                source_post_id=str(task.get("post_id") or ""),
                task_id=task_id,
            )
        except Exception as exc:
            logger.debug("Failed to version published collaboration artifacts: %s", exc)
    return published


def _requested_export_paths(message: str) -> list[str]:
    paths: list[str] = []
    for match in re.finditer(r"\bexports/[A-Za-z0-9_.:/-]+\.[A-Za-z0-9]{1,12}\b", message or ""):
        path = match.group(0).strip(".,;，。；)")
        if path not in paths:
            paths.append(path)
    return paths[:8]


def _safe_channel_export_target(channel_exports: Path, relative_path: str) -> Path:
    suffix = str(relative_path or "").removeprefix("exports/").strip("/")
    suffix = suffix or "collaboration-result.md"
    target = (channel_exports / suffix).resolve()
    root = channel_exports.resolve()
    target.relative_to(root)
    return target


def _artifact_markdown(task: dict[str, Any]) -> str:
    lines = [
        "# Multi-Agent Workspace Artifact",
        "",
        f"Task: `{task.get('task_id') or ''}`",
        f"Source post: `{task.get('post_id') or ''}`",
        "",
        "## Request",
        str(task.get("message_preview") or ""),
        "",
        "## Contributions",
    ]
    artifacts = [item for item in (task.get("artifacts") or []) if isinstance(item, dict)]
    if not artifacts:
        lines.append("- No shared artifacts were recorded.")
    for artifact in artifacts:
        bot = artifact.get("bot_username") or artifact.get("bot_id") or "agent"
        lines.extend(["", f"### @{bot}", str(artifact.get("content") or "").strip()])
    return "\n".join(lines).strip() + "\n"


def _update_published_artifacts(task_id: str, published: list[str]) -> None:
    path = _store_path()
    now = time.time()
    with _LOCK:
        data = _read_store(path)
        task = data.get("tasks", {}).get(task_id)
        if not isinstance(task, dict):
            return
        task["published_artifacts"] = published
        task["updated_at"] = now
        _write_store(path, data)


def get_collaboration_task(task_id: str) -> dict[str, Any] | None:
    if not task_id:
        return None
    with _LOCK:
        data = _read_store(_store_path())
    task = data.get("tasks", {}).get(task_id)
    return dict(task) if isinstance(task, dict) else None


def get_shared_memory_prompt(task_id: str) -> str:
    """Render shared task memory as a prompt section for an Agent turn."""
    task = get_collaboration_task(task_id)
    if not task:
        return ""
    lines = [
        "[Shared multi-Agent task memory]",
        f"Task ID: {task.get('task_id')}",
        f"Original request: {task.get('message_preview') or ''}",
    ]
    subtasks = task.get("subtasks") or []
    if subtasks:
        lines.append("Planned subtasks:")
        for subtask in subtasks:
            if not isinstance(subtask, dict):
                continue
            lines.append(
                "- "
                f"@{subtask.get('bot_username') or subtask.get('bot_id')}: "
                f"{subtask.get('status') or 'planned'}"
            )
    artifacts = task.get("artifacts") or []
    if artifacts:
        lines.append("Upstream Agent artifacts:")
        for artifact in artifacts[-8:]:
            if not isinstance(artifact, dict):
                continue
            bot = artifact.get("bot_username") or artifact.get("bot_id") or "agent"
            content = str(artifact.get("content") or "").strip()
            if not content:
                continue
            lines.append(f"\nFrom @{bot}:\n{content[:3000]}")
    lines.append("[End shared multi-Agent task memory]")
    return "\n".join(lines).strip()
