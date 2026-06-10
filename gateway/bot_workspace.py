"""Bot workspace path helpers for gateway turns."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from hermes_constants import get_hermes_home

logger = logging.getLogger(__name__)


def ensure_bot_workspace(bot_id: str) -> dict[str, str]:
    bot_id = str(bot_id or "").strip()
    if not bot_id or "/" in bot_id or "\\" in bot_id:
        return {}
    root = get_hermes_home() / "workspaces" / "bots" / bot_id
    files = root / "files"
    exports = root / "exports"
    files.mkdir(parents=True, exist_ok=True)
    exports.mkdir(parents=True, exist_ok=True)
    meta = root / ".workspace.json"
    if not meta.exists():
        meta.write_text(
            '{\n'
            f'  "bot_id": "{bot_id}",\n'
            '  "scope": "bot",\n'
            f'  "owner_bot_id": "{bot_id}",\n'
            '  "version": 1,\n'
            '  "editable_by": "bot_only"\n'
            '}\n',
            encoding="utf-8",
        )
    return {
        "root": str(root),
        "files": str(files),
        "exports": str(exports),
    }


def _safe_id(value: str) -> str:
    value = str(value or "").strip()
    if not value or "/" in value or "\\" in value:
        return ""
    return value


def _safe_path_segment(value: str) -> str:
    import re

    value = str(value or "").strip()
    value = re.sub(r"[^A-Za-z0-9_.:-]+", "-", value).strip(".-")
    return value[:180] if value else ""


def ensure_channel_workspace(
    channel_id: str,
    *,
    team_id: str = "",
    display_name: str = "",
    created_by: str = "",
) -> dict[str, str]:
    channel_id = _safe_id(channel_id)
    if not channel_id:
        return {}
    root = get_hermes_home() / "workspaces" / "channels" / channel_id
    files = root / "files"
    exports = root / "exports"
    tasks = root / "tasks"
    files.mkdir(parents=True, exist_ok=True)
    exports.mkdir(parents=True, exist_ok=True)
    tasks.mkdir(parents=True, exist_ok=True)
    meta = root / ".workspace.json"
    if not meta.exists():
        meta.write_text(
            '{\n'
            '  "scope": "channel",\n'
            f'  "channel_id": "{channel_id}",\n'
            f'  "team_id": "{team_id}",\n'
            f'  "display_name": "{display_name}",\n'
            f'  "created_by": "{created_by}",\n'
            '  "version": 1,\n'
            '  "editable_by": "authorized_channel_bots"\n'
            '}\n',
            encoding="utf-8",
        )
    return {
        "scope": "channel",
        "root": str(root),
        "files": str(files),
        "exports": str(exports),
        "tasks": str(tasks),
    }


def ensure_channel_task_workspace(channel_id: str, task_id: str) -> dict[str, str]:
    paths = ensure_channel_workspace(channel_id)
    tasks_root = paths.get("tasks")
    safe_task_id = _safe_path_segment(task_id)
    if not tasks_root or not safe_task_id:
        return {}
    root = Path(tasks_root) / safe_task_id
    files = root / "files"
    exports = root / "exports"
    files.mkdir(parents=True, exist_ok=True)
    exports.mkdir(parents=True, exist_ok=True)
    meta = root / ".workspace.json"
    if not meta.exists():
        meta.write_text(
            '{\n'
            '  "scope": "task",\n'
            f'  "channel_id": "{channel_id}",\n'
            f'  "task_id": "{task_id}",\n'
            '  "version": 1,\n'
            '  "editable_by": "collaboration_task_bots"\n'
            '}\n',
            encoding="utf-8",
        )
    return {
        "root": str(root),
        "files": str(files),
        "exports": str(exports),
    }


def _bind_tool_cwd(*, task_id: str, cwd: str, bot_id: str, scope: str) -> None:
    try:
        from tools.file_tools import clear_file_ops_cache
        from tools.terminal_tool import register_task_env_overrides, reset_task_environment

        reset_task_environment(task_id)
        clear_file_ops_cache(task_id)
        register_task_env_overrides(task_id, {"cwd": cwd})
        logger.info(
            "[Workspace] bind task_id=%s bot_id=%s scope=%s root=%s",
            _short_task_id(task_id),
            bot_id,
            scope,
            cwd,
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug(
            "[Workspace] failed to bind task_id=%s bot_id=%s scope=%s root=%s: %s",
            _short_task_id(task_id),
            bot_id,
            scope,
            cwd,
            exc,
            exc_info=True,
        )


def bind_bot_workspace_for_turn(bot_id: str, task_id: str) -> dict[str, str]:
    """Bind this agent turn's tool task to the bot workspace root.

    Terminal and file tools cache per-task environments.  If an environment for
    ``task_id`` already exists before the workspace cwd override is registered,
    relative writes can land in the gateway process directory instead of the
    bot workspace.  Reset only the current task before registering the override
    so concurrent bot turns are not disturbed.
    """
    bot_id = str(bot_id or "").strip()
    task_id = str(task_id or "").strip()
    paths = ensure_bot_workspace(bot_id)
    workspace_root = paths.get("root") if paths else ""
    if not workspace_root or not task_id:
        return paths

    _bind_tool_cwd(task_id=task_id, cwd=workspace_root, bot_id=bot_id, scope="bot")
    return paths


def bind_workspace_for_turn(source: Any, task_id: str, *, collaboration_task_id: str = "") -> dict[str, str]:
    """Bind this turn to the right durable workspace.

    Channel/thread messages use the Channel workspace so multiple bots can
    collaborate on the same files. DMs keep the per-bot workspace behavior.
    """
    bot_id = str(getattr(source, "bot_id", "") or "").strip()
    chat_id = str(getattr(source, "chat_id", "") or "").strip()
    chat_type = str(getattr(source, "chat_type", "") or "").strip().lower()
    if chat_id and chat_type != "dm":
        paths = ensure_channel_workspace(chat_id)
        if collaboration_task_id:
            task_paths = ensure_channel_task_workspace(chat_id, collaboration_task_id)
            if task_paths:
                paths["task_root"] = task_paths["root"]
                paths["task_files"] = task_paths["files"]
                paths["task_exports"] = task_paths["exports"]
        workspace_root = paths.get("root", "")
        if workspace_root and task_id:
            _bind_tool_cwd(task_id=task_id, cwd=workspace_root, bot_id=bot_id, scope="channel")
        return paths
    paths = bind_bot_workspace_for_turn(bot_id, task_id)
    paths["scope"] = "bot"
    return paths


def clear_bot_workspace_turn_binding(task_id: str) -> None:
    """Clear the task-scoped workspace override after the agent turn."""
    task_id = str(task_id or "").strip()
    if not task_id:
        return
    try:
        from tools.terminal_tool import clear_task_env_overrides

        clear_task_env_overrides(task_id)
    except Exception:  # noqa: BLE001
        logger.debug(
            "[Workspace] failed to clear task override task_id=%s",
            _short_task_id(task_id),
            exc_info=True,
        )


def build_bot_workspace_prompt(bot_id: str) -> str:
    paths = ensure_bot_workspace(bot_id)
    if not paths:
        return ""
    return (
        "[Bot workspace]\n"
        f"Your durable private workspace root is: {paths['root']}\n"
        f"Use this exact scratch directory for working files: {paths['files']}\n"
        f"Use this exact deliverables directory for user-visible outputs: {paths['exports']}\n"
        "Prefer absolute paths when creating, reading, updating, or searching files. "
        "If you use relative paths, they must be relative to the workspace root. "
        "Relative paths like exports/report.md and files/data.csv are visible in "
        "the dashboard because file and terminal tools are bound to the workspace root.\n"
        "When you tell a user about deliverables in chat, list clean relative paths only, "
        "for example exports/report.md. Do not include the absolute workspace root in the visible reply.\n"
        "Humans can browse and download this workspace from the Hermes Agent dashboard, "
        "but they cannot edit it. Keep scratch files under files/ and polished artifacts "
        "under exports/. Do not read another bot's private workspace unless a shared "
        "collaboration path is explicitly provided in the task context.\n"
        "[End bot workspace]"
    )


def build_workspace_prompt_for_source(source: Any, *, collaboration_task_id: str = "") -> str:
    bot_id = str(getattr(source, "bot_id", "") or "").strip()
    chat_id = str(getattr(source, "chat_id", "") or "").strip()
    chat_type = str(getattr(source, "chat_type", "") or "").strip().lower()
    if chat_id and chat_type != "dm":
        paths = ensure_channel_workspace(chat_id)
        task_paths = ensure_channel_task_workspace(chat_id, collaboration_task_id) if collaboration_task_id else {}
        lines = [
            "[Channel workspace]",
            f"This channel's shared durable workspace root is: {paths['root']}",
            f"Use this exact scratch/input directory for channel work files: {paths['files']}",
            f"Use this exact deliverables directory for user-visible outputs: {paths['exports']}",
            "Prefer absolute paths when creating, reading, updating, or searching files.",
            "If you use relative paths, they must be relative to the channel workspace root.",
            "Relative paths like exports/report.md and files/data.csv are visible in the Channel Workspace browser.",
            "When you tell users about deliverables in chat, list clean relative paths only, for example exports/report.md. Do not include the absolute workspace root in the visible reply.",
        ]
        if task_paths:
            lines.extend(
                [
                    f"This multi-Agent task workspace is: {task_paths['root']}",
                    f"Use {task_paths['files']} for task-specific intermediate files.",
                    f"Use {task_paths['exports']} for task-specific deliverables that should stay grouped by task.",
                    "For final artifacts users should find quickly, also write or copy them to the channel exports/ directory.",
                ]
            )
        lines.extend(
            [
                "Humans can browse and download this workspace, but they cannot edit it.",
                "Do not read another bot's private workspace unless an explicit shared task path is provided.",
                "[End channel workspace]",
            ]
        )
        return "\n".join(lines)
    return build_bot_workspace_prompt(bot_id)


def _short_task_id(task_id: Any) -> str:
    value = str(task_id or "")
    return value[:12] if len(value) > 12 else value
