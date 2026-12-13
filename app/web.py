"""Shared server-rendered view helpers; no network calls on dashboard reads."""

from dataclasses import dataclass
from datetime import datetime
import re
from types import SimpleNamespace
from urllib.parse import quote, unquote, urlencode, urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import HTTPException, Request
from jinja2 import pass_context
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.auth import session_data, verify_csrf
from app.i18n import Message, create_templates, translate
from app.git_service import ComparisonResult
from app.models import (
    AppSetting,
    Branch,
    Comparison,
    PlatformConnection,
    Project,
    ProjectRepository,
    PullRequest,
    utc_now,
)
from app.relations import BranchRef, PullRequestRef, TargetRef, planned_targets
from app.sync import branch_role

templates = create_templates()
INSTANCE_TIMEZONE = "timezone"
DEFAULT_TIMEZONE = "UTC"
COMMON_TIMEZONES = (
    "UTC",
    "Asia/Shanghai",
    "Asia/Tokyo",
    "Asia/Singapore",
    "Europe/London",
    "Europe/Berlin",
    "America/New_York",
    "America/Los_Angeles",
)
DEFAULT_SYNC_INTERVAL_KEY = "default_sync_interval_seconds"
DEFAULT_RELEASE_PREFIXES_KEY = "default_release_prefixes"
DEFAULT_FEATURE_PREFIXES_KEY = "default_feature_prefixes"
DEFAULT_SYNC_INTERVAL = 300
DEFAULT_ROLE_PREFIXES = {"release": ["release/"], "feature": ["feature/"]}

STATES = {
    "identical": "相同",
    "contained": "提交已包含",
    "diverged": "未全部包含",
    "unrelated": "无共同历史",
    "missing": "未分析",
}
ROLES = {"main": "主干", "release": "发布", "feature": "功能", "other": "其他"}
FIELD_LABELS = {
    "name": "名称",
    "username": "用户名",
    "slug": "项目标识",
    "description": "描述",
    "kind": "仓库来源",
    "base_url": "HTTPS 实例地址",
    "token": "访问令牌",
    "ca_bundle_path": "公司 CA 文件路径（可选）",
    "sync_interval_seconds": "同步间隔（秒）",
    "release_prefixes": "发布分支前缀（逗号分隔）",
    "feature_prefixes": "功能分支前缀（逗号分隔）",
    "role": "分支角色",
    "password": "密码",
    "active_release": "当前发布",
    "manual_source_branch_id": "人工指定来源",
    "main_comparison_branch_id": "主要比较对象",
    "manual_targets": "合入目标",
    "project_id": "导入到项目",
    "external_ids": "选择仓库",
    "history_since": "历史起始日期（可选）",
    "title": "计划名称",
    "scheduled_date": "计划日期",
    "notes": "备注",
    "repos": "选择仓库",
    "branch": "发布分支",
    "tag": "Tag",
    "target": "合并目标",
    "mr": "关联 MR",
    "oid": "固定提交",
    "confirmed_oid": "固定提交",
    "deployed_at": "上线时间",
    "connection_id": "平台连接",
    "external_id": "平台仓库 ID",
    "timezone": "实例时区",
    "webhook_url": "Webhook 地址",
    "production_tag_pattern": "线上 Tag 规则",
    "production_environment_pattern": "生产环境规则",
    "deployment_token": "CI 上线写入令牌",
}
REPOSITORY_FIELD = re.compile(r"r[0-9]{1,10}_(branch|tag|target|mr|oid)\Z")


class FormError(HTTPException):
    def __init__(self, field: str, detail: str, status_code: int = 400):
        super().__init__(status_code, detail)
        self.field = field


def invalid_field(name: str, maximum: int) -> None:
    match = REPOSITORY_FIELD.fullmatch(name)
    label = FIELD_LABELS.get(match[1] if match else name, "发布数据")
    raise FormError(
        name,
        Message(
            "{name}：请填写有效内容（最多 {maximum} 字符）。",
            name=Message(label),
            maximum=maximum,
        ),
    )


def text_field(form, name: str, maximum: int = 255, required: bool = True) -> str:
    raw = form.get(name, "")
    value = raw.strip() if isinstance(raw, str) else ""
    if not isinstance(raw, str) or len(value) > maximum or (required and not value):
        invalid_field(name, maximum)
    return value


def safe_url(value, connection=None):
    try:
        parts = urlsplit(value or "")
        if not (
            parts.scheme == "https"
            and parts.hostname
            and not parts.username
            and not parts.password
            and not any(ord(c) < 32 for c in value)
        ):
            return None
        if connection:
            from app.providers import validate_remote_url

            root = connection.base_url.rstrip("/").removesuffix("/api/v4")
            validate_remote_url(value, root)
        return value
    except Exception:
        return None


PIPELINE_LABELS = {
    "success": ("CI 通过", "ci-success"),
    "failed": ("CI 失败", "ci-failed"),
    "running": ("CI 运行中", "ci-running"),
    "pending": ("CI 排队中", "ci-running"),
    "preparing": ("CI 准备中", "ci-running"),
    "created": ("CI 已创建", "ci-neutral"),
    "canceled": ("CI 已取消", "ci-neutral"),
    "skipped": ("CI 已跳过", "ci-neutral"),
    "manual": ("CI 待手动", "ci-neutral"),
}


def pipeline_badge(status: str | None) -> tuple[str, str] | None:
    if not status:
        return None
    key = status.strip().lower()
    return PIPELINE_LABELS.get(key, (f"CI {key}", "ci-neutral"))


def gitlab_mr_ref(pr) -> str:
    iid = getattr(pr, "iid", None)
    if iid:
        return f"!{iid}"
    raw = str(getattr(pr, "external_id", "") or getattr(pr, "id", "")).lstrip("#!")
    return f"!{raw}"


def gitlab_branch_url(repo, branch_name: str | None) -> str | None:
    if not repo or not repo.web_url or not branch_name:
        return None
    url = f"{repo.web_url.rstrip('/')}/-/tree/{quote(branch_name, safe='/')}"
    return safe_url(url, getattr(repo, "connection", None))


def gitlab_branches_url(repo) -> str | None:
    if not repo or not repo.web_url:
        return None
    url = f"{repo.web_url.rstrip('/')}/-/branches"
    return safe_url(url, getattr(repo, "connection", None))


def gitlab_compare_url(repo, from_ref: str | None, to_ref: str | None) -> str | None:
    if not repo or not repo.web_url or not from_ref or not to_ref:
        return None
    url = f"{repo.web_url.rstrip('/')}/-/compare/{quote(from_ref, safe='')}...{quote(to_ref, safe='')}"
    return safe_url(url, getattr(repo, "connection", None))


templates.env.filters["safe_url"] = safe_url
templates.env.filters["mr_ref"] = gitlab_mr_ref
templates.env.globals["pipeline_badge"] = pipeline_badge
templates.env.globals["gitlab_branch_url"] = gitlab_branch_url
templates.env.globals["gitlab_branches_url"] = gitlab_branches_url
templates.env.globals["gitlab_compare_url"] = gitlab_compare_url


def valid_timezone(name: str | None) -> str | None:
    if not name or not isinstance(name, str) or len(name) > 64:
        return None
    value = name.strip()
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError, KeyError):
        return None
    return value


def instance_timezone(session) -> str:
    cached = session.info.get("instance_timezone")
    if cached:
        return cached
    rows = dict(
        session.execute(
            select(AppSetting.key, AppSetting.value).where(
                (AppSetting.key == INSTANCE_TIMEZONE)
                | AppSetting.key.like("production_tag_pattern%")
                | AppSetting.key.like("production_environment_pattern%")
            )
        ).all()
    )
    resolved = valid_timezone(rows.get(INSTANCE_TIMEZONE)) or DEFAULT_TIMEZONE
    session.info["instance_timezone"] = resolved
    session.info["production_tag_patterns"] = {
        k: v.strip() for k, v in rows.items() if k.startswith("production_tag_pattern") and v and v.strip()
    }
    session.info["production_environment_patterns"] = {
        k: v.strip() for k, v in rows.items() if k.startswith("production_environment_pattern") and v and v.strip()
    }
    return resolved


def instance_tzinfo(session) -> ZoneInfo:
    return ZoneInfo(instance_timezone(session))


def default_sync_settings(session) -> tuple[int, dict[str, list[str]]]:
    rows = dict(
        session.execute(
            select(AppSetting.key, AppSetting.value).where(
                AppSetting.key.in_(
                    (
                        DEFAULT_SYNC_INTERVAL_KEY,
                        DEFAULT_RELEASE_PREFIXES_KEY,
                        DEFAULT_FEATURE_PREFIXES_KEY,
                    )
                )
            )
        ).all()
    )
    raw_interval = rows.get(DEFAULT_SYNC_INTERVAL_KEY, "")
    interval = (
        int(raw_interval)
        if raw_interval.isascii() and raw_interval.isdecimal() and 30 <= int(raw_interval) <= 604800
        else DEFAULT_SYNC_INTERVAL
    )
    prefixes = {}
    for role, key in (("release", DEFAULT_RELEASE_PREFIXES_KEY), ("feature", DEFAULT_FEATURE_PREFIXES_KEY)):
        if key in rows:
            prefixes[role] = [part.strip() for part in rows[key].replace("\n", ",").split(",") if part.strip()]
        else:
            prefixes[role] = list(DEFAULT_ROLE_PREFIXES[role])
    return interval, prefixes


@pass_context
def date_label(context, value):
    if not value:
        return context["t"]("尚未同步")
    tz_name = context.get("instance_timezone", DEFAULT_TIMEZONE)
    tz = ZoneInfo(tz_name)
    return value.astimezone(tz).strftime(f"%Y-%m-%d %H:%M {tz_name}")


@pass_context
def short_date_label(context, value):
    if not value:
        return ""
    tz_name = context.get("instance_timezone", DEFAULT_TIMEZONE)
    tz = ZoneInfo(tz_name)
    return value.astimezone(tz).strftime("%m-%d %H:%M")


templates.env.filters["date"] = date_label
templates.env.filters["short_date"] = short_date_label


def number(value, default=1, maximum=10000):
    text = str(value or "")
    if not (text.isascii() and text.isdecimal() and len(text) <= 10):
        return default
    parsed = int(text)
    # IDs must not be coerced into another existing entity; pagination may clamp.
    if default == 0:
        return parsed if 1 <= parsed <= maximum else 0
    return max(1, min(parsed, maximum))


def query_state(request):
    q = request.query_params
    return dict(
        q=q.get("q", "")[:200],
        role=q.get("role", "") if q.get("role") in ROLES else "",
        relation=q.get("relation", "") if q.get("relation") in STATES else "",
        page=number(q.get("page")),
    )


def query_url(request, **changes):
    state = query_state(request)
    values = {k: state[k] for k in ("q", "role", "relation")}
    if state["page"] > 1:
        values["page"] = state["page"]
    if "lang" in request.query_params:
        values["lang"] = request.state.locale
    target = number(request.query_params.get("target_id"), 0, 2**31 - 1)
    if target:
        values["target_id"] = target
    values["return_to"] = getattr(
        request.state, "project_return_url", safe_project_return(request.query_params.get("return_to"))
    )
    values.update(changes)
    values["return_to"] = safe_project_return(values.get("return_to"))
    if values.get("page") == 1 and "page" not in request.query_params:
        values.pop("page", None)
    return "?" + urlencode({k: v for k, v in values.items() if v not in ("", None)})


def safe_project_return(value):
    """Accept only a bounded project URL, without parser-normalized controls."""
    if not isinstance(value, str) or len(value) > 4096:
        return None
    decoded = unquote(value)
    if any(ord(char) < 32 or ord(char) == 127 for char in decoded) or "\\" in decoded:
        return None
    try:
        parts = urlsplit(value)
    except ValueError:
        return None
    if parts.scheme or parts.netloc or not re.fullmatch(r"/projects/[1-9][0-9]{0,9}", parts.path):
        return None
    return value


def project_return_context(request, session, repo):
    value = safe_project_return(request.query_params.get("return_to"))
    project = None
    if value:
        project = session.scalar(
            select(Project).join(ProjectRepository).where(
                Project.id == int(urlsplit(value).path.rsplit("/", 1)[1]),
                ProjectRepository.repository_id == repo.id,
            )
        )
    request.state.project_return_url = value if project else None
    return dict(project_return_url=request.state.project_return_url,
                project_return_name=project.name if project else None)


def visible_projects(session, user):
    return session.scalars(select(Project).order_by(Project.name)).all()


@dataclass(frozen=True)
class RepositoryStatus:
    threshold_seconds: int
    git_state: str
    api_state: str
    git_aged: bool
    api_aged: bool
    missing: bool
    pending: bool
    disabled: bool
    error: bool
    state: str = "healthy"
    label: str = "正常"
    synced_at: datetime | None = None
    updated_label: str = "尚未同步"
    webhook_active: bool = False

    @property
    def aged(self):
        return self.git_aged or self.api_aged

    @property
    def attention(self):
        return self.state != "healthy"


def repository_statuses(session, repositories, *, now=None):
    """Batch freshness/lifecycle state without lazy connection queries.

    User-facing views expose three states (healthy, stale, failed) plus a
    single relative update line; Git/API details remain available for admin.
    """
    repositories = list(repositories)
    if not repositories:
        return {}
    now = now or utc_now()
    connections = {
        row.id: row for row in
        session.execute(
            select(PlatformConnection.id, PlatformConnection.auth_disabled, PlatformConnection.kind).where(
                PlatformConnection.id.in_({r.connection_id for r in repositories})
            )
        ).all()
    }
    result = {}
    for repo in repositories:
        connection = connections.get(repo.connection_id)
        threshold = max(2 * repo.sync_interval_seconds, 60)
        git_aged = bool(
            repo.git_synced_at
            and (now - repo.git_synced_at).total_seconds() > threshold
        )
        api_aged = bool(
            repo.api_synced_at
            and (now - repo.api_synced_at).total_seconds() > threshold
        )
        git_pending = repo.requested_generation > repo.snapshot_generation
        api_pending = repo.requested_generation > repo.api_generation

        def detail_state(timestamp, error, aged, pending, missing_label):
            if error:
                return "异常"
            if timestamp is None:
                return missing_label
            if aged:
                return "已过期"
            if pending:
                return "待更新"
            return "正常"

        disabled = connection.auth_disabled if connection else True
        error = bool(repo.sync_error or repo.api_error)
        missing = repo.git_synced_at is None or repo.api_synced_at is None
        if error or disabled:
            user_state, user_label = "failed", "失败"
        elif git_aged or api_aged or missing:
            user_state, user_label = "stale", "数据较旧"
        else:
            user_state, user_label = "healthy", "正常"

        timestamps = [t for t in (repo.git_synced_at, repo.api_synced_at) if t is not None]
        synced_at = max(timestamps) if timestamps else None
        if synced_at is None:
            updated_label = Message("尚未同步")
        else:
            minutes = max(1, int(max(0, (now - synced_at).total_seconds()) // 60))
            updated_label = Message("{count} 分钟前更新", count=minutes)

        result[repo.id] = RepositoryStatus(
            threshold_seconds=threshold,
            git_state=detail_state(
                repo.git_synced_at, repo.sync_error, git_aged, git_pending, "正在导入"
            ),
            api_state=detail_state(
                repo.api_synced_at, repo.api_error, api_aged, api_pending, "尚未同步"
            ),
            git_aged=git_aged,
            api_aged=api_aged,
            missing=missing,
            pending=git_pending or api_pending,
            disabled=disabled,
            error=error,
            state=user_state,
            label=user_label,
            synced_at=synced_at,
            updated_label=updated_label,
            webhook_active=bool(repo.last_webhook_at),
        )
    return result


def summarize_statuses(statuses):
    statuses = list(statuses)
    latest = max((s.synced_at for s in statuses if s.synced_at is not None), default=None)
    updated_label = (
        next((s.updated_label for s in statuses if s.synced_at == latest), Message("尚未同步"))
        if latest is not None
        else Message("尚未同步")
    )
    return {
        "healthy": sum(status.state == "healthy" for status in statuses),
        "stale": sum(status.state == "stale" for status in statuses),
        "failed": sum(status.state == "failed" for status in statuses),
        "attention": sum(status.state != "healthy" for status in statuses),
        "aged": sum(bool(status.aged) for status in statuses),
        "missing": sum(bool(status.missing) for status in statuses),
        "pending": sum(bool(status.pending) for status in statuses),
        "disabled": sum(bool(status.disabled) for status in statuses),
        "error": sum(bool(status.error) for status in statuses),
        "updated_label": updated_label,
    }


def branch_conclusion(view, *, deployed=False, production_version=None):
    """Build a human-readable first sentence for the branch detail page."""
    name = view.branch.name
    if view.branch.deleted:
        return Message("{branch} 已从仓库删除，以下为历史快照记录。", branch=name)
    target = view.primary.name if view.primary else "main"
    open_pr = next((pr for pr in view.prs if pr.state in ("open", "opened")), None)
    merged_pr = next((pr for pr in view.prs if pr.state == "merged"), None)

    if view.primary and view.branch.id == view.primary.branch_id:
        if view.branch.pipeline_status == "failed":
            return Message("{branch} 是默认主干分支，但最新提交的 CI 流水线失败。", branch=name)
        if deployed and production_version:
            return Message("{branch} 是默认主干分支，当前最新提交已上线（{version}）。", branch=name, version=production_version)
        return Message("{branch} 是默认主干分支。", branch=name)
    if view.state in ("identical", "contained"):
        if deployed and production_version:
            return Message("{branch} 的提交已进入 {target}，已上线（{version}）。", branch=name, target=target, version=production_version)
        if merged_pr:
            return Message("{branch} 的提交已进入 {target}，MR {mr} 已合并，还没上线。", branch=name, target=target, mr=gitlab_mr_ref(merged_pr))
        return Message("{branch} 的提交已全部进入 {target}，还没上线。", branch=name, target=target)
    if view.state == "diverged" and view.comparison:
        ahead = view.comparison.ahead or 0
        if deployed and production_version:
            return Message("{branch} 已上线（{version}），但有 {count} 个提交还没合回 {target}。",
                           branch=name, version=production_version, count=ahead, target=target)
        if open_pr:
            if open_pr.has_conflicts:
                return Message("{branch} 有 {count} 个提交还没进 {target}，MR {mr} 存在合并冲突，还没上线。",
                               branch=name, count=ahead, target=target, mr=gitlab_mr_ref(open_pr))
            if open_pr.pipeline_status == "failed" or view.branch.pipeline_status == "failed":
                return Message("{branch} 有 {count} 个提交还没进 {target}，MR {mr} 的 CI 流水线失败，还没上线。",
                               branch=name, count=ahead, target=target, mr=gitlab_mr_ref(open_pr))
            return Message("{branch} 有 {count} 个提交还没进 {target}，MR {mr} 等待合并，还没上线。",
                           branch=name, count=ahead, target=target, mr=gitlab_mr_ref(open_pr))
        if merged_pr:
            return Message("{branch} 有 {count} 个提交未直接进入 {target}（曾合并 MR {mr}，可能为 Squash/Rebase 或后续提交），还没上线。",
                           branch=name, count=ahead, target=target, mr=gitlab_mr_ref(merged_pr))
        return Message("{branch} 有 {count} 个提交还没进 {target}，还没上线。",
                       branch=name, count=ahead, target=target)
    if view.state == "unrelated":
        if deployed and production_version:
            return Message("{branch} 已上线（{version}），但与 {target} 没有共同历史。",
                           branch=name, version=production_version, target=target)
        return Message("{branch} 与 {target} 没有共同历史，还没上线。", branch=name, target=target)
    return Message("{branch} 与 {target} 尚未完成比较。", branch=name, target=target)


def render(request, template, session, user, *, status_code=200, **context):
    data = session_data(request)
    tz_name = instance_timezone(session)
    base = dict(
        user=user,
        projects=context["projects"] if "projects" in context else visible_projects(session, user),
        csrf_token=data["csrf"] if data else "",
        instance_timezone=tz_name,
        common_timezones=COMMON_TIMEZONES,
        query=query_state(request),
        query_url=lambda **changes: query_url(request, **changes),
        states={key: translate(request.state.locale, value) for key, value in STATES.items()},
        roles={key: translate(request.state.locale, value) for key, value in ROLES.items()},
        form_values=getattr(request.state, "form_values", {}),
        form_lists=getattr(request.state, "form_lists", {}),
        form_errors=getattr(request.state, "form_errors", {}),
        form_submitted=getattr(request.state, "form_submitted", False),
        form_kind=getattr(request.state, "form_kind", ""),
        form_item_id=getattr(request.state, "form_item_id", None),
    )
    if context.get("repo") is not None:
        repo = context["repo"]
        base["sync_status"] = repository_statuses(session, [repo])[repo.id]
        base.update(project_return_context(request, session, repo))
    else:
        base.update(project_return_url=None, project_return_name=None)
    return templates.TemplateResponse(
        request, template, {**base, **context}, status_code=status_code
    )


async def form_data(request: Request):
    await verify_csrf(request)
    return await request.form()


def require_branch(session, repo, branch_id):
    branch = session.get(Branch, branch_id)
    if branch is None or branch.repository_id != repo.id:
        raise HTTPException(404)
    return branch


def cached_comparison(cache, repo_id, source_oid, target_oid):
    if source_oid and source_oid == target_oid:
        return ComparisonResult(source_oid, target_oid, 0, 0, (source_oid,), "identical")
    return cache.get((repo_id, source_oid, target_oid))


def apply_target_override(session, repo, views, request):
    """Override presentation only; manual and platform plans remain evidence."""
    if "target_id" not in request.query_params:
        return views
    selected = number(request.query_params.get("target_id"), 0, 2**31 - 1)
    target = require_branch(session, repo, selected)
    if target.deleted or not target.head_oid:
        raise HTTPException(400, "比较对象必须是当前分支")
    comparisons = session.scalars(select(Comparison).where(
        Comparison.repository_id == repo.id,
        Comparison.source_oid.in_({v.branch.head_oid for v in views if not v.branch.deleted and v.branch.head_oid}),
        Comparison.target_oid == target.head_oid,
        Comparison.rule_version == 1,
    )).all()
    cache = {(c.repository_id, c.source_oid, c.target_oid): c for c in comparisons}
    for view in views:
        view.primary = view.refs[target.id]
        view.primary_reason = "本次选择的比较对象"
        view.comparison = cached_comparison(cache, repo.id, view.branch.head_oid, target.head_oid) if not view.branch.deleted else None
        view.state = view.comparison.state if view.comparison else "missing"
    return views


def branch_views(session, repositories):
    """Batch relations for a set of authorized repositories. Never resolve fork metadata."""
    repos = {r.id: r for r in repositories}
    if not repos:
        return {}
    branches = session.scalars(
        select(Branch)
        .where(Branch.repository_id.in_(repos))
        .options(selectinload(Branch.config))
    ).all()
    by_repo = {rid: [] for rid in repos}
    for branch in branches:
        by_repo[branch.repository_id].append(branch)
    prs = session.scalars(
        select(PullRequest).where(PullRequest.repository_id.in_(repos))
    ).all()
    current_oids = {b.head_oid for b in branches if b.head_oid and not b.deleted}
    comparisons = session.scalars(
        select(Comparison).where(
            Comparison.repository_id.in_(repos),
            Comparison.rule_version == 1,
            Comparison.source_oid.in_(current_oids),
            Comparison.target_oid.in_(current_oids),
        )
    ).all()
    cache = {(c.repository_id, c.source_oid, c.target_oid): c for c in comparisons}
    result = {}
    for rid, items in by_repo.items():
        repo = repos[rid]
        by_id = {b.id: b for b in items}
        all_refs = {
            b.id: BranchRef(
                rid,
                b.id,
                b.name,
                b.head_oid if not b.deleted else None,
                branch_role(repo, b, b.config),
                repo.external_id,
                repo.connection_id,
            )
            for b in items
        }
        refs = {
            b.id: BranchRef(
                rid,
                b.id,
                b.name,
                b.head_oid,
                branch_role(repo, b, b.config),
                repo.external_id,
                repo.connection_id,
            )
            for b in items
            if not b.deleted and b.head_oid
        }
        base_targets = [
            r
            for r in refs.values()
            if r.name == repo.default_branch
            or (
                r.role == "release"
                and by_id[r.branch_id].config
                and by_id[r.branch_id].config.active_release
            )
        ]
        own_prs = [
            p
            for p in prs
            if p.repository_id == rid and p.connection_id == repo.connection_id
        ]
        prs_by_branch = {}
        for pr in own_prs:
            if (
                pr.source_repository_id == rid
                if pr.source_repository_id is not None
                else pr.source_external_repo_id == repo.external_id
            ):
                prs_by_branch.setdefault(pr.source_branch, []).append(pr)
        default_ref = next(
            (r for r in refs.values() if r.name == repo.default_branch), None
        )
        views = []
        for branch in items:
            cfg = branch.config
            ref = refs.get(branch.id)
            relevant = prs_by_branch.get(branch.name, [])
            pr_refs = [
                PullRequestRef(
                    p.state,
                    p.source_repository_id,
                    p.source_branch,
                    p.target_repository_id,
                    p.target_branch,
                    str(p.id),
                    p.source_external_repo_id,
                    p.target_external_repo_id,
                    p.connection_id,
                )
                for p in relevant
            ]
            manual_ids = [
                (x.get("branch_id") if isinstance(x, dict) else x)
                for x in (cfg.manual_targets if cfg else [])
            ]
            plans = planned_targets(
                ref or all_refs[branch.id],
                pr_refs if ref else [],
                [
                    all_refs[i]
                    for i in manual_ids
                    if isinstance(i, int) and i in all_refs
                ],
                refs.values(),
            )
            distinct = {}
            for plan in plans:
                t = plan.target
                distinct[
                    (t.repository_id, t.external_repository_id, t.name, t.connection_id)
                ] = t

            def as_target(item):
                return (
                    TargetRef(
                        rid,
                        repo.external_id,
                        item.branch_id,
                        item.name,
                        item.oid,
                        repo.connection_id,
                    )
                    if item
                    else None
                )

            primary = (
                as_target(all_refs.get(cfg.main_comparison_branch_id)) if cfg else None
            )
            reason = "人工指定比较对象" if primary else ""
            if primary is None and len(distinct) == 1:
                primary, reason = next(iter(distinct.values())), "唯一计划目标"
            if primary is None:
                primary = as_target(default_ref)
                reason = "默认主干比较（不代表计划合入）"
            comparison = (
                cached_comparison(cache, rid, branch.head_oid, primary.oid)
                if primary and primary.repository_id == rid and not branch.deleted
                else None
            )
            targets = dict(distinct)
            for r in base_targets:
                t = as_target(r)
                targets[
                    (t.repository_id, t.external_repository_id, t.name, t.connection_id)
                ] = t
            if primary:
                targets[
                    (
                        primary.repository_id,
                        primary.external_repository_id,
                        primary.name,
                        primary.connection_id,
                    )
                ] = primary
            target_views = [
                (
                    t,
                    (
                        cached_comparison(cache, rid, branch.head_oid, t.oid)
                        if t.repository_id == rid and not branch.deleted
                        else None
                    ),
                )
                for t in targets.values()
            ]
            sources = list(branch.source_candidates or [])
            if cfg and cfg.manual_source_branch_id:
                source = by_id.get(cfg.manual_source_branch_id)
                sources = (
                    [
                        dict(
                            kind="manual",
                            name=source.name,
                            oid=source.head_oid,
                            deleted=source.deleted,
                        )
                    ]
                    if source
                    else []
                )
            views.append(
                SimpleNamespace(
                    branch=branch,
                    role=branch_role(repo, branch, cfg),
                    config=cfg,
                    sources=sources,
                    plans=plans,
                    primary=primary,
                    primary_reason=reason,
                    comparison=comparison,
                    state=comparison.state if comparison else "missing",
                    targets=target_views,
                    prs=relevant,
                    refs=refs,
                )
            )
        views.sort(
            key=lambda v: (
                0 if v.role == "main" else 1 if v.role == "release" else 2,
                -(v.branch.commit_time.timestamp() if v.branch.commit_time else 0),
                v.branch.name,
            )
        )
        result[rid] = views
    return result


def filtered(views, query):
    return [
        v
        for v in views
        if not v.branch.deleted
        and query["q"].casefold() in v.branch.name.casefold()
        and (not query["role"] or v.role == query["role"])
        and (not query["relation"] or v.state == query["relation"])
    ]
