"""Conclusions over existing snapshots: what in a project needs action.

Everything here reads published rows only. No Git process or remote request
runs, so the home page can afford to call it for every project.
"""
from types import SimpleNamespace
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from app.i18n import Message
from app.models import utc_now
from app.releases import plan_state
from app.web import gitlab_branch_url, gitlab_branches_url, gitlab_mr_ref, safe_url

STALE_DAYS = 90
GROUP_LIMIT = 50
WORK_ROLES = ("feature", "other")


def _days(now, moment):
    return max(0, (now - moment).days) if moment else None


def _branch_item(project_id, repo, view, detail, weight, *, external_href=None):
    params = dict(return_to=f"/projects/{project_id}")
    if view.baseline:
        params["target_id"] = view.baseline.id
    return SimpleNamespace(
        repository=repo.full_name,
        label=view.branch.name,
        detail=detail,
        weight=weight,
        href=f"/repositories/{repo.id}/branches/{view.branch.id}?" + urlencode(params),
        external_href=external_href,
    )


def project_attention(project_id, repos, statuses, views, plans, *, now=None, timezone_name="UTC"):
    """Return ordered groups; a group is listed only when it has items."""
    now = now or utc_now()
    sync, ci_failed, overdue, unmerged_release, mr_blocked, merged, stale = [], [], [], [], [], [], []
    seen_blocked_mrs = set()
    for repo in repos:
        status = statuses.get(repo.id)
        if status and (status.error or status.disabled):
            sync.append(SimpleNamespace(
                repository=repo.full_name, label=repo.name, weight=0,
                detail=Message("连接已暂停，需要管理员重新检查凭据") if status.disabled else Message("最近一次同步失败"),
                href=f"/projects/{project_id}#repository-{repo.id}",
                external_href=safe_url(repo.web_url, getattr(repo, "connection", None)),
            ))
        branches_link = gitlab_branches_url(repo)
        for view in views.get(repo.id, ()):
            branch = view.branch
            if (view.is_default or view.role == "release") and branch.pipeline_status == "failed":
                ci_failed.append(_branch_item(
                    project_id,
                    repo,
                    view,
                    Message("最新提交的 CI 流水线失败"),
                    0 if view.is_default else 1,
                    external_href=safe_url(branch.pipeline_url, getattr(repo, "connection", None))
                    or gitlab_branch_url(repo, branch.name),
                ))
            for pr in getattr(view, "open_mrs", ()):
                if pr.id in seen_blocked_mrs or pr.draft:
                    continue
                if pr.has_conflicts or pr.pipeline_status == "failed":
                    seen_blocked_mrs.add(pr.id)
                    reason = (
                        Message("存在合并冲突且 CI 失败")
                        if pr.has_conflicts and pr.pipeline_status == "failed"
                        else Message("存在合并冲突")
                        if pr.has_conflicts
                        else Message("CI 流水线失败")
                    )
                    mr_blocked.append(SimpleNamespace(
                        repository=repo.full_name,
                        label=f"{gitlab_mr_ref(pr)} · {pr.title}",
                        detail=reason,
                        weight=0 if pr.has_conflicts else 1,
                        href=f"/repositories/{repo.id}/pull-requests/{pr.id}?return_to=/projects/{project_id}",
                        external_href=safe_url(pr.web_url, getattr(repo, "connection", None)),
                    ))
            if view.is_default or not view.baseline:
                continue
            ahead = view.comparison.ahead if view.comparison else None
            age = _days(now, branch.commit_time)
            base = view.baseline.name
            if view.role == "release" and ahead:
                unmerged_release.append(_branch_item(
                    project_id, repo, view,
                    Message("{count} 个提交尚未合回 {base}", count=ahead, base=base),
                    -ahead,
                    external_href=gitlab_branch_url(repo, branch.name),
                ))
            elif view.role in WORK_ROLES and view.state == "contained":
                merged.append(_branch_item(
                    project_id, repo, view,
                    Message("提交已全部包含在 {base} 中，可以删除", base=base),
                    -(age or 0),
                    external_href=branches_link,
                ))
            elif view.role in WORK_ROLES and view.state == "diverged" and age is not None and age >= STALE_DAYS:
                stale.append(_branch_item(
                    project_id, repo, view,
                    Message("{days} 天没有新提交，仍有 {count} 个提交未合入 {base}", days=age, count=ahead or 0, base=base),
                    -age,
                    external_href=gitlab_branch_url(repo, branch.name),
                ))
    for plan in plans:
        if plan_state(plan) != "active":
            continue
        today = now.astimezone(ZoneInfo(plan.timezone or timezone_name)).date().isoformat()
        if plan.scheduled_date < today:
            done = sum(bool(item.deployed_at and item.merged_at) for item in plan.items)
            overdue.append(SimpleNamespace(
                repository=None, label=plan.title, weight=plan.scheduled_date,
                detail=Message("计划日期 {date}，已完成 {done} / {total} 个仓库",
                               date=plan.scheduled_date, done=done, total=len(plan.items)),
                href=f"/projects/{project_id}/releases/{plan.id}",
                external_href=None,
            ))
    groups = []
    for key, title, hint, items in (
        ("sync", "同步失败的仓库", "这些仓库的数据可能已经过时，下面的结论对它们不可靠。", sync),
        ("ci_failed", "主干或发布分支 CI 流水线失败", "默认主干或发布分支最新提交的 CI 失败，请尽快在 GitLab 排查。", ci_failed),
        ("overdue", "已超期的发布计划", "已过计划日期，但仍有仓库未确认上线或合入。", overdue),
        ("release", "发布分支有提交未合回主干", "通常是发布分支上的修复。不合回主干，下次发布会丢失这些修改。", unmerged_release),
        ("mr_blocked", "存在冲突或 CI 失败的活跃 MR", "这些非 Draft MR 存在合并冲突或流水线失败，可能阻塞交付。", mr_blocked),
        ("merged", "已合入、可以清理的分支", "这些分支的提交已全部在主干中，删除不会丢失任何内容。", merged),
        ("stale", "长期没有进展的分支", "超过 {days} 天没有新提交，且仍有未合入的修改。请确认是继续还是放弃。", stale),
    ):
        if items:
            items.sort(key=lambda item: (item.weight, item.repository or "", item.label))
            groups.append(SimpleNamespace(
                key=key, title=title, hint=Message(hint, days=STALE_DAYS) if key == "stale" else Message(hint),
                total=len(items), items=items[:GROUP_LIMIT],
            ))
    return groups


def attention_total(groups):
    return sum(group.total for group in groups)
