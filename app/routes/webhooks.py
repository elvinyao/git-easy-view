"""GitLab Webhook receiver for near-real-time incremental synchronization."""

import hmac
import json

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import get_session
from app.jobs import enqueue_sync
from app.models import PlatformConnection, Repository, utc_now

router = APIRouter()

MAX_WEBHOOK_BYTES = 1024 * 1024
ACTIVE_PIPELINE_STATUSES = frozenset({"running", "success", "failed", "canceled"})


def _event_scope(event: str, payload: dict) -> tuple[str | None, str | None, bool]:
    if event in ("Push Hook", "Tag Push Hook"):
        return "full", None, True
    if event == "Merge Request Hook":
        return "api", None, True
    if event == "Pipeline Hook":
        attrs = payload.get("object_attributes") if isinstance(payload.get("object_attributes"), dict) else {}
        status = str(attrs.get("status") or "").strip().lower()
        if status not in ACTIVE_PIPELINE_STATUSES:
            return None, "pipeline_status", False
        # Avoid thrashing an in-flight full sync with transient 'running' events;
        # terminal pipeline statuses still supersede so final CI status is never missed.
        return "pipelines", None, status != "running"
    if event == "Deployment Hook":
        status = str(payload.get("status") or "").strip().lower()
        if status != "success":
            return None, "deployment_status", False
        return "deployments", None, True
    return None, "unsupported_event", False


def _project_external_id(payload: dict) -> str | None:
    project = payload.get("project")
    raw = project.get("id") if isinstance(project, dict) else None
    if raw is None:
        raw = payload.get("project_id")
    if isinstance(raw, bool) or not isinstance(raw, (int, str)):
        return None
    value = str(raw).strip()
    return value if value and len(value) <= 255 else None


async def _read_bounded_body(request: Request, limit: int = MAX_WEBHOOK_BYTES) -> bytes:
    raw_length = request.headers.get("content-length")
    if raw_length and raw_length.isascii() and raw_length.isdecimal() and int(raw_length) > limit:
        raise HTTPException(413, "Webhook payload too large")
    chunks = bytearray()
    async for chunk in request.stream():
        chunks.extend(chunk)
        if len(chunks) > limit:
            raise HTTPException(413, "Webhook payload too large")
    return bytes(chunks)


@router.post("/api/webhooks/gitlab/{connection_id}")
async def gitlab_webhook(
    connection_id: int,
    request: Request,
    session: Session = Depends(get_session),
):
    connection = session.get(PlatformConnection, connection_id)
    if connection is None or connection.kind != "gitlab":
        raise HTTPException(404, "Connection not found")
    if not connection.encrypted_webhook_secret:
        raise HTTPException(403, "Webhook secret is not configured")

    try:
        expected = request.app.state.settings.decrypt_token(connection.encrypted_webhook_secret)
    except Exception:
        raise HTTPException(403, "Webhook secret cannot be verified") from None

    supplied = request.headers.get("X-Gitlab-Token", "")
    if not supplied or not hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8")):
        raise HTTPException(403, "Invalid webhook token")

    if connection.auth_disabled:
        raise HTTPException(409, "Connection is disabled")

    body = await _read_bounded_body(request)

    try:
        payload = json.loads(body.decode("utf-8")) if body else {}
    except (UnicodeDecodeError, ValueError):
        raise HTTPException(400, "Invalid JSON payload") from None
    if not isinstance(payload, dict):
        raise HTTPException(400, "Invalid JSON payload")

    now = utc_now()
    connection.last_webhook_at = now

    event = request.headers.get("X-Gitlab-Event", "").strip()
    scope, ignore_reason, supersede_running = _event_scope(event, payload)
    if scope is None:
        session.commit()
        return JSONResponse({"status": "ignored", "reason": ignore_reason}, status_code=202)

    external_id = _project_external_id(payload)
    if not external_id:
        raise HTTPException(400, "Missing GitLab project identity")

    repo = session.scalar(
        select(Repository).where(
            Repository.connection_id == connection.id,
            Repository.external_id == external_id,
        )
    )
    if repo is None:
        session.commit()
        return JSONResponse({"status": "ignored", "reason": "untracked_repository"}, status_code=202)

    repo.last_webhook_at = now
    job = enqueue_sync(
        session,
        repo.id,
        scope=scope,
        supersede_running=supersede_running,
        settings=request.app.state.settings,
        queue=getattr(request.app.state, "job_queue", None),
    )
    return JSONResponse(
        {
            "status": "queued",
            "repository_id": repo.id,
            "job_id": job.id,
            "scope": (job.parameters or {}).get("scope", scope),
        },
        status_code=202,
    )
