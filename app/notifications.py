"""Unified webhook notifications (Slack, Teams, Feishu/Lark compatible)."""

import json
import logging
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.attention import attention_total, project_attention
from app.models import AppSetting, Project, ProjectRepository, ReleasePlan, Repository, SyncJob, utc_now
from app.project_overview import snapshot_views
from app.releases import plan_state
from app.web import instance_timezone, repository_statuses

WEBHOOK_URL_KEY = "webhook_url"
WEBHOOK_DAILY_DATE_KEY = "webhook_daily_date"
WEBHOOK_RELEASE_REMINDED_KEY = "webhook_release_reminded"
WEBHOOK_SYNC_FAILED_KEY = "webhook_sync_failed"
CONSECUTIVE_FAILURE_THRESHOLD = 3


def webhook_url(session) -> str:
    return (session.scalar(select(AppSetting.value).where(AppSetting.key == WEBHOOK_URL_KEY)) or "").strip()


def _get_json_setting(session, key: str) -> dict:
    raw = session.scalar(select(AppSetting.value).where(AppSetting.key == key))
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except ValueError:
        return {}


def _set_setting(session, key: str, value: str) -> None:
    row = session.get(AppSetting, key)
    if row is None:
        row = AppSetting(key=key, value=value)
        session.add(row)
    else:
        row.value = value


def webhook_payload(kind: str, text: str) -> dict:
    """Single payload format compatible with Slack, Microsoft Teams, and Feishu."""
    return {
        "msg_type": "text",
        "text": text,
        "content": {"text": text},
        "kind": kind,
    }


def post_webhook(url: str, kind: str, text: str, *, client: httpx.Client | None = None) -> bool:
    if not url:
        return False
    payload = webhook_payload(kind, text)
    try:
        if client is not None:
            response = client.post(url, json=payload, timeout=10.0)
        else:
            with httpx.Client(timeout=10.0, follow_redirects=False) as http:
                response = http.post(url, json=payload)
        ok = 200 <= response.status_code < 300
        if not ok:
            logging.warning("Webhook delivery failed: kind=%s status=%s", kind, response.status_code)
        return ok
    except Exception:
        logging.warning("Webhook delivery failed: kind=%s (network/client error)", kind)
        return False


def _is_consecutive_failure(job: SyncJob) -> bool:
    if job.status in ("failed", "auth_failed"):
        return True
    if job.status == "retry" and job.attempts >= CONSECUTIVE_FAILURE_THRESHOLD:
        return True
    return False


def notify_sync_failure(session, repo: Repository, job: SyncJob, *, now=None, client: httpx.Client | None = None) -> dict | None:
    url = webhook_url(session)
    if not url:
        return None
    if not _is_consecutive_failure(job):
        return None
    tz = ZoneInfo(instance_timezone(session))
    today = (now or utc_now()).astimezone(tz).date().isoformat()
    notified = _get_json_setting(session, WEBHOOK_SYNC_FAILED_KEY)
    marker = f"{today}:{job.status}"
    if notified.get(str(repo.id)) == marker:
        return None
    text = "[Git Easy View] 同步连续失败：{repo}（尝试 {attempts} 次，状态：{status}）".format(
        repo=repo.full_name, attempts=job.attempts, status=job.status
    )
    if post_webhook(url, "sync_failure", text, client=client):
        notified[str(repo.id)] = marker
        _set_setting(session, WEBHOOK_SYNC_FAILED_KEY, json.dumps(notified))
        session.commit()
        return webhook_payload("sync_failure", text)
    return None


def send_due_notifications(
    session,
    *,
    now=None,
    client: httpx.Client | None = None,
    force_daily: bool = False,
) -> list[dict]:
    """Check and deliver daily attention summary, release-day reminders, and sync failures."""
    url = webhook_url(session)
    if not url:
        return []
    now = now or utc_now()
    tz_name = instance_timezone(session)
    tz = ZoneInfo(tz_name)
    local_now = now.astimezone(tz)
    today = local_now.date().isoformat()
    sent = []

    projects = session.scalars(select(Project).order_by(Project.id)).all()
    links = session.execute(
        select(ProjectRepository.project_id, Repository)
        .join(Repository, Repository.id == ProjectRepository.repository_id)
        .options(selectinload(Repository.connection))
    ).all()
    all_repos = {repo.id: repo for _, repo in links}
    statuses = repository_statuses(session, all_repos.values(), now=now)
    views, _ = snapshot_views(session, list(all_repos.values()))
    plans = session.scalars(
        select(ReleasePlan)
        .where(ReleasePlan.status == "active")
        .options(selectinload(ReleasePlan.items))
        .order_by(ReleasePlan.scheduled_date, ReleasePlan.id)
    ).all()
    plans_by_project = {}
    for plan in plans:
        plans_by_project.setdefault(plan.project_id, []).append(plan)
    repos_by_project = {p.id: [] for p in projects}
    for pid, repo in links:
        if pid in repos_by_project:
            repos_by_project[pid].append(repo)

    # 1. Daily morning attention digest (hour >= 8 in instance timezone, once per day).
    last_daily = session.scalar(select(AppSetting.value).where(AppSetting.key == WEBHOOK_DAILY_DATE_KEY))
    if (local_now.hour >= 8 or force_daily) and last_daily != today:
        lines = []
        for project in projects:
            groups = project_attention(
                project.id,
                repos_by_project.get(project.id, []),
                statuses,
                views,
                plans_by_project.get(project.id, ()),
                now=now,
                timezone_name=tz_name,
            )
            total = attention_total(groups)
            if total:
                details = "，".join(f"{g.title} {g.total}" for g in groups)
                lines.append(
                    "- {project}：{total} 项需要处理（{details}）".format(
                        project=project.name, total=total, details=details
                    )
                )
        if lines:
            text = "[Git Easy View] 每日待处理摘要（{today}）".format(today=today) + "\n" + "\n".join(lines)
            if post_webhook(url, "daily_digest", text, client=client):
                _set_setting(session, WEBHOOK_DAILY_DATE_KEY, today)
                sent.append(webhook_payload("daily_digest", text))

    # 2. Release-day reminders.
    reminded = _get_json_setting(session, WEBHOOK_RELEASE_REMINDED_KEY)
    reminded_changed = False
    for plan in plans:
        if plan_state(plan) != "active":
            continue
        plan_tz = ZoneInfo(plan.timezone or tz_name)
        plan_today = now.astimezone(plan_tz).date().isoformat()
        if plan.scheduled_date == plan_today and reminded.get(str(plan.id)) != plan_today:
            done = sum(bool(item.deployed_at and item.merged_at) for item in plan.items)
            text = "[Git Easy View] 发布当天提醒：{title}（计划日期 {date}，已完成 {done} / {total} 个仓库）".format(
                title=plan.title, date=plan.scheduled_date, done=done, total=len(plan.items)
            )
            if post_webhook(url, "release_reminder", text, client=client):
                reminded[str(plan.id)] = plan_today
                reminded_changed = True
                sent.append(webhook_payload("release_reminder", text))
    if reminded_changed:
        _set_setting(session, WEBHOOK_RELEASE_REMINDED_KEY, json.dumps(reminded))

    # 3. Consecutive synchronization failures (deduplicated per repo/status/day; cleared on recovery).
    notified = _get_json_setting(session, WEBHOOK_SYNC_FAILED_KEY)
    notified_changed = False
    for repo in session.scalars(select(Repository).order_by(Repository.id)):
        latest_job = session.scalar(
            select(SyncJob)
            .where(SyncJob.repository_id == repo.id, SyncJob.kind == "sync")
            .order_by(SyncJob.id.desc())
            .limit(1)
        )
        if latest_job is None:
            continue
        if latest_job.status == "succeeded":
            if str(repo.id) in notified:
                notified.pop(str(repo.id), None)
                notified_changed = True
            continue
        if not _is_consecutive_failure(latest_job):
            continue
        marker = f"{today}:{latest_job.status}"
        if notified.get(str(repo.id)) == marker:
            continue
        text = "[Git Easy View] 同步连续失败：{repo}（尝试 {attempts} 次，状态：{status}）".format(
            repo=repo.full_name, attempts=latest_job.attempts, status=latest_job.status
        )
        if post_webhook(url, "sync_failure", text, client=client):
            notified[str(repo.id)] = marker
            notified_changed = True
            sent.append(webhook_payload("sync_failure", text))
    if notified_changed:
        _set_setting(session, WEBHOOK_SYNC_FAILED_KEY, json.dumps(notified))

    if sent or notified_changed:
        session.commit()
    return sent
