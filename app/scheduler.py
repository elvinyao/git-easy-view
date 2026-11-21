"""Periodic scheduling, run by the bundled database worker."""
from datetime import timedelta

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from .config import Settings
from .db import make_engine
from .jobs import dispatch_pending, enqueue_sync, locked_repository, delivery
from .models import AppSetting, PlatformConnection, Repository, utc_now

WORKER_HEARTBEAT_KEY = "worker_heartbeat_at"


def record_worker_heartbeat(session: Session) -> None:
    now = utc_now().isoformat()
    row = session.get(AppSetting, WORKER_HEARTBEAT_KEY)
    if row is None:
        session.add(AppSetting(key=WORKER_HEARTBEAT_KEY, value=now))
    else:
        row.value = now
    session.commit()


def tick(*, settings=None, queue=None):
    settings = settings or Settings()
    queue = queue if queue is not None else delivery(settings)
    dispatch_pending(settings=settings, queue=queue)
    engine = make_engine(settings.database_url)
    try:
        with Session(engine) as session:
            try:
                record_worker_heartbeat(session)
            except Exception:
                session.rollback()
            ids = list(session.scalars(select(Repository.id).join(PlatformConnection)
                       .where(PlatformConnection.auth_disabled.is_(False),
                              or_(Repository.next_sync_at.is_(None), Repository.next_sync_at <= utc_now()))))
        for repo_id in ids:
            try:
                with Session(engine) as session:
                    repo = locked_repository(session, repo_id)
                    if repo.next_sync_at and repo.next_sync_at > utc_now():
                        continue
                    repo.next_sync_at = utc_now() + timedelta(seconds=max(1, repo.sync_interval_seconds))
                    enqueue_sync(session, repo_id, settings=settings, queue=queue)
            except Exception:
                continue
        try:
            from .notifications import send_due_notifications
            with Session(engine) as session:
                send_due_notifications(session)
        except Exception:
            pass
    finally:
        engine.dispose()

