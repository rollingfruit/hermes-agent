"""Workspace version tracking for Hermes gateway turns."""

from __future__ import annotations

import hashlib
import json
import logging
import shutil
import threading
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import quote

logger = logging.getLogger(__name__)

MAX_SNAPSHOT_BYTES = 20 * 1024 * 1024
VERSION_DIR = ".versions"
LEDGER_NAME = "ledger.jsonl"
_LOCK = threading.RLock()


def snapshot_workspace(root: str | Path) -> dict[str, dict[str, Any]]:
    workspace_root = Path(root)
    if not workspace_root.exists() or not workspace_root.is_dir():
        return {}
    snapshot: dict[str, dict[str, Any]] = {}
    for path in _iter_visible_files(workspace_root):
        try:
            stat = path.stat()
        except OSError:
            continue
        rel = path.relative_to(workspace_root).as_posix()
        snapshot[rel] = {
            "size": stat.st_size,
            "mtime_ns": stat.st_mtime_ns,
        }
    return snapshot


def record_workspace_changes(
    *,
    root: str | Path,
    scope: str,
    workspace_id: str,
    before: dict[str, dict[str, Any]] | None,
    actor_bot_id: str = "",
    source_post_id: str = "",
    task_id: str = "",
) -> list[dict[str, Any]]:
    """Record created/modified visible files after an Agent turn.

    The gateway intentionally records the resulting version after a turn. This
    captures files produced by write_file, patch, terminal commands, and any
    other tool without coupling to individual tool implementations.
    """
    workspace_root = Path(root)
    if not workspace_root.exists() or not workspace_root.is_dir():
        return []
    before = before or {}
    after = snapshot_workspace(workspace_root)
    changed: list[tuple[str, str]] = []
    for rel, current in after.items():
        previous = before.get(rel)
        if previous is None:
            changed.append((rel, "created"))
            continue
        if (
            previous.get("size") != current.get("size")
            or previous.get("mtime_ns") != current.get("mtime_ns")
        ):
            changed.append((rel, "modified"))
    if not changed:
        return []

    records: list[dict[str, Any]] = []
    with _LOCK:
        for rel, operation in changed:
            path = _resolve_inside(workspace_root, rel)
            if not path.is_file():
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            if stat.st_size > MAX_SNAPSHOT_BYTES:
                logger.info(
                    "[WorkspaceVersion] skip large file scope=%s workspace=%s path=%s size=%s",
                    scope,
                    workspace_id,
                    rel,
                    stat.st_size,
                )
                continue
            version_number = _next_version_number(workspace_root, rel)
            version_id = f"{int(time.time() * 1000)}-{uuid.uuid4().hex[:10]}"
            snapshot_path = _snapshot_path(workspace_root, rel, version_id, path.name)
            snapshot_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, snapshot_path)
            record = {
                "workspace_scope": scope,
                "workspace_id": workspace_id,
                "path": rel,
                "version_id": version_id,
                "version_number": version_number,
                "actor_bot_id": actor_bot_id,
                "source_post_id": source_post_id,
                "task_id": task_id,
                "operation": operation,
                "size": stat.st_size,
                "sha256": _sha256(path),
                "snapshot_path": _relative_snapshot_path(workspace_root, snapshot_path),
                "created_at": time.time(),
            }
            _append_record(workspace_root, record)
            records.append(record)
    if records:
        logger.info(
            "[WorkspaceVersion] recorded %s change(s) scope=%s workspace=%s actor=%s",
            len(records),
            scope,
            workspace_id,
            actor_bot_id,
        )
    return records


def _iter_visible_files(root: Path):
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        try:
            rel = path.relative_to(root).as_posix()
        except ValueError:
            continue
        if rel.startswith(f"{VERSION_DIR}/"):
            continue
        if any(part.startswith(".") for part in rel.split("/")):
            continue
        if path.name.endswith(".lock"):
            continue
        yield path


def _resolve_inside(root: Path, relative_path: str) -> Path:
    root = root.resolve()
    candidate = (root / relative_path).resolve()
    candidate.relative_to(root)
    return candidate


def _ledger_path(root: Path) -> Path:
    return root / VERSION_DIR / LEDGER_NAME


def _append_record(root: Path, record: dict[str, Any]) -> None:
    path = _ledger_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as file:
        file.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")


def _records_for_path(root: Path, relative_path: str) -> list[dict[str, Any]]:
    path = _ledger_path(root)
    if not path.exists():
        return []
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict) and row.get("path") == relative_path:
            rows.append(row)
    return rows


def _next_version_number(root: Path, relative_path: str) -> int:
    highest = 0
    for row in _records_for_path(root, relative_path):
        try:
            highest = max(highest, int(row.get("version_number") or 0))
        except (TypeError, ValueError):
            continue
    return highest + 1


def _snapshot_path(root: Path, relative_path: str, version_id: str, filename: str) -> Path:
    encoded = quote(relative_path, safe="")
    suffix = Path(filename).suffix
    return root / VERSION_DIR / "snapshots" / encoded / f"{version_id}{suffix}"


def _relative_snapshot_path(root: Path, snapshot_path: Path) -> str:
    try:
        return snapshot_path.relative_to(root).as_posix()
    except ValueError:
        return ""


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()
