"""GM Agent review request storage and IPC queue helpers."""

from __future__ import annotations

import json
import time
import uuid
from pathlib import Path
from typing import Any

from hermes_constants import get_hermes_home
from gateway.gm_registry import approvals_path


def _json_path(name: str) -> Path:
    return get_hermes_home() / name


def _read_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        raw = path.read_text(encoding="utf-8").strip()
        return json.loads(raw) if raw else default
    except (OSError, json.JSONDecodeError):
        return default


def _write_json_atomic(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(path)


def requests_path() -> Path:
    return _json_path("gm_review_requests.json")


def ops_path() -> Path:
    return _json_path("gm_ops.jsonl")


def append_gm_audit(*, user_id: str, bot_id: str, action: str, details: dict[str, Any] | None = None) -> None:
    row = {
        "timestamp": time.time(),
        "user_id": user_id,
        "bot_id": bot_id,
        "action": action,
        "details": details or {},
    }
    path = ops_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")


def create_review_request(**fields: Any) -> dict[str, Any]:
    review_id = fields.get("id") or f"gm_{int(time.time() * 1000)}_{uuid.uuid4().hex[:8]}"
    now = time.time()
    status = str(fields.pop("status", "") or "pending")
    request = {
        "id": review_id,
        "status": status,
        "created_at": now,
        "updated_at": now,
        **fields,
    }
    request["id"] = review_id
    request["status"] = status
    data = _read_json(requests_path(), {})
    if not isinstance(data, dict):
        data = {}
    data[review_id] = request
    _write_json_atomic(requests_path(), data)
    append_gm_audit(
        user_id=str(request.get("owner_id") or ""),
        bot_id=str(request.get("bot_id") or ""),
        action="gm_review_created",
        details={"review_id": review_id, "decision": request.get("review", {}).get("decision")},
    )
    return request


def suggestions_path() -> Path:
    return _json_path(".gm_suggestions")


def queue_suggestion(request: dict[str, Any]) -> dict[str, Any]:
    suggestion = {
        "id": f"{request.get('id')}-{int(time.time() * 1000)}",
        "timestamp": time.time(),
        "review_id": request.get("id"),
        "bot_id": request.get("bot_id"),
        "bot_username": request.get("bot_username"),
        "owner_id": request.get("owner_id"),
        "gm_channel_id": request.get("gm_channel_id"),
        "source_channel_id": request.get("source_channel_id"),
        "source_channel_name": request.get("source_channel_name"),
        "source_channel_type": request.get("source_channel_type") or "O",
        "source_thread_id": request.get("source_thread_id") or "",
        "source_post_id": request.get("source_post_id") or "",
        "request_user_id": request.get("request_user_id"),
        "request_user_name": request.get("request_user_name"),
        "message": request.get("original_message") or "",
    }
    path = suggestions_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(suggestion, ensure_ascii=False, sort_keys=True) + "\n")
    return suggestion


def update_review_request(review_id: str, **fields: Any) -> dict[str, Any] | None:
    data = _read_json(requests_path(), {})
    if not isinstance(data, dict) or review_id not in data or not isinstance(data[review_id], dict):
        return None
    request = dict(data[review_id])
    request.update(fields)
    request["updated_at"] = time.time()
    data[review_id] = request
    _write_json_atomic(requests_path(), data)
    return request


def get_review_request(review_id: str) -> dict[str, Any] | None:
    data = _read_json(requests_path(), {})
    if not isinstance(data, dict):
        return None
    row = data.get(review_id)
    return row if isinstance(row, dict) else None


def list_review_requests(*, owner_id: str | None = None, bot_id: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
    data = _read_json(requests_path(), {})
    if not isinstance(data, dict):
        return []
    rows = [dict(row) for row in data.values() if isinstance(row, dict)]
    if owner_id:
        rows = [row for row in rows if str(row.get("owner_id") or "") == owner_id]
    if bot_id:
        rows = [row for row in rows if str(row.get("bot_id") or "") == bot_id]
    rows.sort(key=lambda row: float(row.get("updated_at") or row.get("created_at") or 0), reverse=True)
    return rows[:limit]


def update_review_status(
    *,
    review_id: str,
    status: str,
    actor_user_id: str,
    edited_prompt: str | None = None,
) -> dict[str, Any]:
    if status not in ("approved", "edited", "rejected"):
        raise ValueError("invalid GM review status")
    data = _read_json(requests_path(), {})
    if not isinstance(data, dict) or review_id not in data or not isinstance(data[review_id], dict):
        raise KeyError(review_id)
    request = dict(data[review_id])
    if request.get("status") != "pending":
        return request
    request["status"] = status
    request["decided_by"] = actor_user_id
    request["updated_at"] = time.time()
    if edited_prompt is not None:
        request["edited_prompt"] = edited_prompt
    data[review_id] = request
    _write_json_atomic(requests_path(), data)
    append_gm_audit(
        user_id=actor_user_id,
        bot_id=str(request.get("bot_id") or ""),
        action=f"gm_review_{status}",
        details={"review_id": review_id, "source_channel_id": request.get("source_channel_id")},
    )
    if status in ("approved", "edited"):
        queue_approval(request)
    return request


def queue_approval(request: dict[str, Any]) -> dict[str, Any]:
    response = (
        request.get("edited_prompt")
        or request.get("edited_response")
        or request.get("suggested_response")
        or ""
    )
    approval = {
        "id": f"{request.get('id')}-{int(time.time() * 1000)}",
        "timestamp": time.time(),
        "review_id": request.get("id"),
        "bot_id": request.get("bot_id"),
        "bot_username": request.get("bot_username"),
        "source_channel_id": request.get("source_channel_id"),
        "source_channel_type": request.get("source_channel_type") or "O",
        "source_thread_id": request.get("source_thread_id") or "",
        "source_post_id": request.get("source_post_id") or "",
        "request_user_id": request.get("request_user_id"),
        "request_user_name": request.get("request_user_name"),
        "message": request.get("original_message") or "",
        "response": response,
        "precomputed_response": bool(response),
    }
    path = approvals_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(approval, ensure_ascii=False, sort_keys=True) + "\n")
    return approval
