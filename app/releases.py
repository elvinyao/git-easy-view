"""Release evidence and production version resolution across GitLab deployments, CI API, tags, and manual records."""
from datetime import datetime, timedelta, timezone
from fnmatch import fnmatchcase
import re
from types import SimpleNamespace

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session, selectinload

from .i18n import Message
from .models import (
    AppSetting,
    AuditEvent,
    Deployment,
    GitLabDeployment,
    GitTag,
    ProjectRepository,
    PullRequest,
    ReleaseItem,
    ReleasePlan,
    Repository,
    utc_now,
)
from .providers import get_provider, is_production_environment

PRODUCTION_TAG_PATTERN_KEY = "production_tag_pattern"
PRODUCTION_ENV_PATTERN_KEY = "production_environment_pattern"


def _version_key(name: str) -> tuple:
    return tuple((0, int(part)) if part.isdecimal() else (1, part) for part in re.split(r"(\d+)", name))


def _pattern_setting(session: Session, base_key: str, repository_id: int | None = None) -> str:
    keys = [base_key]
    if repository_id is not None:
        keys.append(f"{base_key}:{repository_id}")
    rows = dict(session.execute(select(AppSetting.key, AppSetting.value).where(AppSetting.key.in_(keys))).all())
    if repository_id is not None and f"{base_key}:{repository_id}" in rows:
        return rows[f"{base_key}:{repository_id}"].strip()
    return rows.get(base_key, "").strip()


def production_tag_pattern(session: Session, repository_id: int | None = None) -> str:
    return _pattern_setting(session, PRODUCTION_TAG_PATTERN_KEY, repository_id)


def production_environment_pattern(session: Session, repository_id: int | None = None) -> str:
    return _pattern_setting(session, PRODUCTION_ENV_PATTERN_KEY, repository_id)


def latest_matching_tag(session: Session, repository_id: int, pattern: str) -> GitTag | None:
    if not pattern:
        return None
    tags = session.scalars(
        select(GitTag).where(GitTag.repository_id == repository_id, GitTag.deleted.is_(False))
    ).all()
    matched = [tag for tag in tags if fnmatchcase(tag.name, pattern)]
    if not matched:
        return None
    epoch = datetime.min.replace(tzinfo=timezone.utc)
    return max(matched, key=lambda tag: (tag.commit_time or epoch, _version_key(tag.name), tag.id))


def latest_gitlab_deployment(session: Session, repository_id: int, pattern: str = "") -> GitLabDeployment | None:
    rows = session.scalars(
        select(GitLabDeployment)
        .where(GitLabDeployment.repository_id == repository_id)
        .order_by(GitLabDeployment.deployed_at.desc(), GitLabDeployment.id.desc())
        .limit(50)
    ).all()
    for row in rows:
        if is_production_environment(row.environment_name, row.environment_tier, pattern):
            return row
    return None


def _load_pattern_caches(session: Session) -> tuple[dict[str, str], dict[str, str]]:
    tag_patterns = session.info.get("production_tag_patterns")
    env_patterns = session.info.get("production_environment_patterns")
    if tag_patterns is not None and env_patterns is not None:
        return tag_patterns, env_patterns
    settings_rows = dict(
        session.execute(
            select(AppSetting.key, AppSetting.value).where(
                (AppSetting.key == "timezone")
                | AppSetting.key.like(f"{PRODUCTION_TAG_PATTERN_KEY}%")
                | AppSetting.key.like(f"{PRODUCTION_ENV_PATTERN_KEY}%")
            )
        ).all()
    )
    if "instance_timezone" not in session.info:
        from app.web import DEFAULT_TIMEZONE, valid_timezone
        session.info["instance_timezone"] = valid_timezone(settings_rows.get("timezone")) or DEFAULT_TIMEZONE
    tag_patterns = {
        k: v.strip()
        for k, v in settings_rows.items()
        if k.startswith(PRODUCTION_TAG_PATTERN_KEY) and v and v.strip()
    }
    env_patterns = {
        k: v.strip()
        for k, v in settings_rows.items()
        if k.startswith(PRODUCTION_ENV_PATTERN_KEY) and v and v.strip()
    }
    session.info["production_tag_patterns"] = tag_patterns
    session.info["production_environment_patterns"] = env_patterns
    return tag_patterns, env_patterns


def current_production(session, project_id):
    latest = select(func.max(Deployment.id)).where(Deployment.project_id == project_id).group_by(Deployment.repository_id)
    rows = session.scalars(select(Deployment).where(Deployment.id.in_(latest)))
    result = {}
    for row in rows:
        result.setdefault(row.repository_id, row)

    repo_ids = list(session.scalars(select(ProjectRepository.repository_id).where(ProjectRepository.project_id == project_id)))
    if not repo_ids:
        return result

    tag_patterns, env_patterns = _load_pattern_caches(session)
    global_tag_pattern = tag_patterns.get(PRODUCTION_TAG_PATTERN_KEY, "")
    global_env_pattern = env_patterns.get(PRODUCTION_ENV_PATTERN_KEY, "")

    # 1. Fuse GitLab production environment deployments (first-class real deployment source).
    gl_rows = session.scalars(
        select(GitLabDeployment)
        .where(GitLabDeployment.repository_id.in_(repo_ids))
        .order_by(GitLabDeployment.deployed_at.desc(), GitLabDeployment.id.desc())
    ).all()
    gl_by_repo: dict[int, list[GitLabDeployment]] = {}
    for dep in gl_rows:
        gl_by_repo.setdefault(dep.repository_id, []).append(dep)

    for rid in repo_ids:
        env_pattern = env_patterns.get(f"{PRODUCTION_ENV_PATTERN_KEY}:{rid}", global_env_pattern).strip()
        gl_dep = next(
            (d for d in gl_by_repo.get(rid, ()) if is_production_environment(d.environment_name, d.environment_tier, env_pattern)),
            None,
        )
        if gl_dep is not None:
            existing = result.get(rid)
            use_gitlab = True
            if existing is not None:
                if existing.rollback_of_id and existing.recorded_at and existing.recorded_at >= gl_dep.deployed_at:
                    use_gitlab = False
                elif existing.deployed_at and existing.deployed_at >= gl_dep.deployed_at:
                    use_gitlab = False
            if use_gitlab:
                result[rid] = SimpleNamespace(
                    id=existing.id if existing else 0,
                    project_id=project_id,
                    repository_id=rid,
                    release_item_id=None,
                    branch_name=gl_dep.ref_name,
                    tag_name=gl_dep.ref_name if gl_dep.is_tag else None,
                    commit_oid=gl_dep.commit_oid,
                    subject="",
                    deployed_at=gl_dep.deployed_at,
                    recorded_at=gl_dep.fetched_at,
                    actor_id=None,
                    notes=Message("GitLab 环境 ({env})", env=gl_dep.environment_name),
                    rollback_of_id=None,
                    inferred=True,
                    source="gitlab_environment",
                    environment_name=gl_dep.environment_name,
                    web_url=gl_dep.web_url,
                )

    # 2. Tag pattern fallback (only if newer than existing recorded/GitLab production version).
    if tag_patterns:
        for rid in repo_ids:
            pattern = tag_patterns.get(f"{PRODUCTION_TAG_PATTERN_KEY}:{rid}", global_tag_pattern).strip()
            if not pattern:
                continue
            tag = latest_matching_tag(session, rid, pattern)
            if tag is None:
                continue
            existing = result.get(rid)
            if existing is not None:
                if existing.commit_oid == tag.commit_oid:
                    continue
                if tag.commit_time is None:
                    continue
                if existing.deployed_at and existing.deployed_at >= tag.commit_time:
                    continue
                if getattr(existing, "rollback_of_id", None) and existing.recorded_at and existing.recorded_at >= tag.commit_time:
                    continue
            repo = session.get(Repository, rid)
            result[rid] = SimpleNamespace(
                id=existing.id if existing else 0,
                project_id=project_id,
                repository_id=rid,
                release_item_id=None,
                branch_name=(repo.default_branch if repo and repo.default_branch else tag.name),
                tag_name=tag.name,
                commit_oid=tag.commit_oid,
                subject=tag.subject or "",
                deployed_at=tag.commit_time,
                recorded_at=tag.commit_time,
                actor_id=None,
                notes=Message("Tag 规则 ({pattern})", pattern=pattern),
                rollback_of_id=None,
                inferred=True,
                source="tag_rule",
                environment_name=None,
                web_url=None,
            )
    return result


def plan_state(plan):
    if plan.status in ("draft", "cancelled"):
        return plan.status
    if plan.items and all(item.deployed_at and item.merged_at for item in plan.items):
        return "complete"
    return "active"


def mr_snapshot(session, repo):
    """Read published GitLab MR evidence only; no network calls while rendering pages."""
    records = [
        dict(
            id=p.external_id,
            iid=p.iid,
            title=p.title,
            url=p.web_url,
            state=p.state,
            source_repo=p.source_external_repo_id,
            target_repo=p.target_external_repo_id,
            source_branch=p.source_branch,
            target_branch=p.target_branch,
            source_oid=p.source_oid,
            merge_oid=p.merge_oid,
            merged_at=p.merged_at.isoformat() if p.merged_at else None,
            draft=p.draft,
            has_conflicts=p.has_conflicts,
            detailed_merge_status=p.detailed_merge_status,
            pipeline_status=p.pipeline_status,
            pipeline_url=p.pipeline_url,
            approved=p.approved,
            approvals_count=p.approvals_count,
            approvals_required=p.approvals_required,
        )
        for p in session.scalars(select(PullRequest).where(PullRequest.repository_id == repo.id))
    ]
    return (
        repo.connection_id,
        repo.external_id,
        records,
        repo.api_synced_at,
        repo.api_error or ("paused" if repo.connection.auth_disabled else None),
    )


def matching_mr(item, connection_id, external_id, records):
    if (item.mr_connection_id, item.mr_repository_id) != (connection_id, external_id):
        return None
    return next(
        (
            p
            for p in records
            if p["id"] == item.mr_id
            and p["source_repo"] == external_id
            and p["target_repo"] == external_id
            and p["source_branch"] == item.branch_name
            and p["target_branch"] == item.target_branch
            and p["source_oid"] == item.commit_oid
        ),
        None,
    )


def reconcile(session, repository_id):
    repo = session.get(Repository, repository_id)
    if repo is None:
        return
    connection_id, external_id, records, synced_at, error = mr_snapshot(session, repo)
    fresh = bool(not error and synced_at and utc_now() - synced_at <= timedelta(seconds=max(900, repo.sync_interval_seconds * 3)))

    if fresh:
        items = session.execute(
            select(ReleaseItem, ReleasePlan.version)
            .join(ReleasePlan)
            .where(ReleaseItem.repository_id == repo.id, ReleaseItem.merged_at.is_(None), ReleasePlan.status == "active")
        ).all()
        for item, version in items:
            record = matching_mr(item, connection_id, external_id, records)
            if not record or record["state"] != "merged" or not record["merged_at"]:
                continue
            merged_at = datetime.fromisoformat(record["merged_at"])
            if merged_at > utc_now():
                continue
            changed = session.execute(
                update(ReleasePlan)
                .where(ReleasePlan.id == item.plan_id, ReleasePlan.status == "active", ReleasePlan.version == version)
                .values(version=ReleasePlan.version + 1)
            )
            if changed.rowcount != 1:
                continue
            item.merged_at = merged_at
            item.merge_evidence = dict(
                record,
                connection_id=connection_id,
                repository_id=external_id,
                confirmed_at=utc_now().isoformat(),
                kind="platform",
            )
            session.add(
                AuditEvent(
                    action="release.merge_detected",
                    entity_type="ReleaseItem",
                    entity_id=item.id,
                    details=item.merge_evidence,
                )
            )

    # Reconcile production deployment confirmations from GitLab Environments.
    env_pattern = production_environment_pattern(session, repo.id)
    prod_deployments = [
        d
        for d in session.scalars(
            select(GitLabDeployment)
            .where(GitLabDeployment.repository_id == repo.id)
            .order_by(GitLabDeployment.deployed_at.desc(), GitLabDeployment.id.desc())
        ).all()
        if is_production_environment(d.environment_name, d.environment_tier, env_pattern)
    ]
    if prod_deployments:
        by_oid: dict[str, GitLabDeployment] = {}
        for dep in prod_deployments:
            by_oid.setdefault(dep.commit_oid, dep)
        pending_deploys = session.execute(
            select(ReleaseItem, ReleasePlan.version)
            .join(ReleasePlan)
            .where(ReleaseItem.repository_id == repo.id, ReleaseItem.deployed_at.is_(None), ReleasePlan.status == "active")
        ).all()
        for item, version in pending_deploys:
            if not item.commit_oid or item.commit_oid not in by_oid:
                continue
            dep = by_oid[item.commit_oid]
            if dep.deployed_at > utc_now():
                continue
            changed = session.execute(
                update(ReleasePlan)
                .where(ReleasePlan.id == item.plan_id, ReleasePlan.status == "active", ReleasePlan.version == version)
                .values(version=ReleasePlan.version + 1)
            )
            if changed.rowcount != 1:
                continue
            item.deployed_at = dep.deployed_at
            session.add(
                AuditEvent(
                    action="release.deploy_detected",
                    entity_type="ReleaseItem",
                    entity_id=item.id,
                    details={
                        "source": "gitlab_environment",
                        "environment": dep.environment_name,
                        "deployment_id": dep.external_id,
                        "commit_oid": dep.commit_oid,
                        "deployed_at": dep.deployed_at.isoformat(),
                    },
                )
            )


def sync_release_metadata(engine, repository_id, settings, provider_factory=get_provider):
    """Called under the existing per-repository worker lock, after Git/API sync."""
    with Session(engine) as session:
        reconcile(session, repository_id)
        session.commit()


def project_release_summary(session, project_id):
    plans = session.scalars(
        select(ReleasePlan)
        .where(ReleasePlan.project_id == project_id)
        .options(selectinload(ReleasePlan.items))
        .order_by(ReleasePlan.scheduled_date, ReleasePlan.id)
    ).all()
    upcoming = {}
    for plan in plans:
        if plan_state(plan) == "active":
            for item in plan.items:
                if not (item.deployed_at and item.merged_at):
                    upcoming.setdefault(item.repository_id, plan)
    return current_production(session, project_id), upcoming
