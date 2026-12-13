"""Global delivery search: trace a commit, branch or PR from main to production."""

import re
from types import SimpleNamespace

from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.git_service import GitError, GitService
from app.i18n import Message
from app.jobs import repository_lock
from app.models import Comparison, Deployment, GitLabDeployment, GitTag, PullRequest, ReleasePlan
from app.project_overview import snapshot_views
from app.releases import current_production
from app.sync import cache_path
from app.web import gitlab_branch_url, gitlab_mr_ref, instance_tzinfo, safe_url

HEX_QUERY = re.compile(r"^[0-9a-fA-F]{4,64}$")
PR_PREFIX = re.compile(r"^(?:(?:pr|mr)\s*[#!]?\s*|[#!])(\S+)$", re.IGNORECASE)
MAX_RESULTS = 50


def is_oid_reachable(settings, repo_id: int, source_oid: str | None, target_oid: str | None, cache: dict | None = None) -> bool:
    if not source_oid or not target_oid:
        return False
    if source_oid == target_oid:
        return True
    key = (repo_id, source_oid, target_oid)
    if cache is not None and key in cache:
        cached = cache[key]
        return cached if isinstance(cached, bool) else cached.state in ("identical", "contained")
    reachable = False
    try:
        with repository_lock(settings, repo_id, blocking=False) as acquired:
            if acquired:
                result = GitService(cache_path(settings, repo_id)).compare(source_oid, target_oid)
                reachable = result.state in ("identical", "contained")
    except (GitError, OSError, ValueError):
        return False
    if cache is not None:
        cache[key] = reachable
    return reachable


_is_reachable = is_oid_reachable


def search_delivery(session, settings, repositories, projects_by_repo: dict[int, list], raw_query: str | None):
    query = (raw_query or "").strip()[:200]
    if not query or not repositories:
        return []
    repos = {repo.id: repo for repo in repositories}
    tz = instance_tzinfo(session)
    pr_match = PR_PREFIX.match(query)
    pr_token = pr_match.group(1) if pr_match else query
    is_hex = bool(HEX_QUERY.fullmatch(query))
    hex_q = query.lower()
    folded = query.casefold()

    views_by_repo, defaults_by_repo = snapshot_views(session, list(repos.values()))
    prs = session.scalars(
        select(PullRequest)
        .where(PullRequest.repository_id.in_(repos))
        .order_by(PullRequest.updated_at.desc().nulls_last(), PullRequest.id.desc())
    ).all()
    prs_by_repo = {rid: [] for rid in repos}
    for pr in prs:
        if pr.connection_id == repos[pr.repository_id].connection_id:
            prs_by_repo[pr.repository_id].append(pr)

    tags = session.scalars(
        select(GitTag).where(GitTag.repository_id.in_(repos), GitTag.deleted.is_(False))
    ).all()
    tags_by_repo = {rid: [] for rid in repos}
    for tag in tags:
        tags_by_repo[tag.repository_id].append(tag)

    project_ids = sorted({project.id for items in projects_by_repo.values() for project in items})
    plans = (
        session.scalars(
            select(ReleasePlan)
            .where(ReleasePlan.project_id.in_(project_ids))
            .options(selectinload(ReleasePlan.items))
            .order_by(ReleasePlan.scheduled_date.asc(), ReleasePlan.id.asc())
        ).all()
        if project_ids
        else []
    )
    productions = {pid: current_production(session, pid) for pid in project_ids}
    deployments = session.scalars(
        select(Deployment).where(Deployment.repository_id.in_(repos)).order_by(Deployment.id.desc())
    ).all()
    deployments_by_repo = {rid: [] for rid in repos}
    for dep in deployments:
        deployments_by_repo[dep.repository_id].append(dep)
    gl_deployments = session.scalars(
        select(GitLabDeployment)
        .where(GitLabDeployment.repository_id.in_(repos))
        .order_by(GitLabDeployment.deployed_at.desc(), GitLabDeployment.id.desc())
    ).all()
    gl_deployments_by_repo = {rid: [] for rid in repos}
    for dep in gl_deployments:
        gl_deployments_by_repo[dep.repository_id].append(dep)

    comparisons = session.scalars(
        select(Comparison).where(Comparison.repository_id.in_(repos), Comparison.rule_version == 1)
    ).all()
    comp_cache = {(c.repository_id, c.source_oid, c.target_oid): c for c in comparisons}

    results = []
    for rid, repo in repos.items():
        repo_views = views_by_repo.get(rid, [])
        repo_prs = prs_by_repo.get(rid, [])
        by_branch_name = {v.branch.name: v for v in repo_views}
        seen_branches = set()
        seen_prs = set()
        candidates = []

        for view in repo_views:
            branch = view.branch
            name_match = not pr_match and folded in branch.name.casefold()
            oid_match = is_hex and bool(branch.head_oid and branch.head_oid.lower().startswith(hex_q))
            if name_match or oid_match:
                branch_prs = [p for p in repo_prs if p.source_branch == branch.name]
                related_pr = next(
                    (
                        p
                        for p in branch_prs
                        if p.state in ("open", "opened")
                        or (p.state == "merged" and p.source_oid and branch.head_oid and p.source_oid == branch.head_oid)
                    ),
                    next(iter(branch_prs), None),
                )
                seen_branches.add(branch.name)
                if related_pr and (
                    related_pr.state in ("open", "opened")
                    or (related_pr.source_oid and branch.head_oid and related_pr.source_oid == branch.head_oid)
                ):
                    seen_prs.add(related_pr.id)
                candidates.append(
                    dict(
                        kind="branch",
                        label=branch.name,
                        subtitle=related_pr.title if related_pr else (view.subject or ""),
                        href=f"/repositories/{rid}/branches/{branch.id}",
                        commit_oid=branch.head_oid,
                        branch_name=branch.name,
                        view=view,
                        pr=related_pr,
                    )
                )

        for pr in repo_prs:
            if pr.id in seen_prs:
                continue
            iid_match = bool(pr.iid is not None and pr_token.isascii() and pr_token.isdecimal() and pr.iid == int(pr_token))
            exact_pr = iid_match or pr.external_id.casefold() == pr_token.casefold()
            text_match = not pr_match and (
                (pr.iid is not None and folded in str(pr.iid))
                or folded in pr.external_id.casefold()
                or folded in (pr.title or "").casefold()
                or (pr.source_branch and folded in pr.source_branch.casefold())
            )
            oid_match = is_hex and bool(
                (pr.merge_oid and pr.merge_oid.lower().startswith(hex_q))
                or (pr.source_oid and pr.source_oid.lower().startswith(hex_q))
            )
            if exact_pr or text_match or oid_match:
                seen_prs.add(pr.id)
                view = by_branch_name.get(pr.source_branch) if pr.source_branch else None
                candidates.append(
                    dict(
                        kind="pr",
                        label=f"MR {gitlab_mr_ref(pr)} · {pr.title}",
                        subtitle=f"{pr.source_branch or '—'} → {pr.target_branch or '—'}",
                        href=f"/repositories/{rid}/pull-requests/{pr.id}",
                        commit_oid=pr.merge_oid or pr.source_oid or (view.branch.head_oid if view else None),
                        branch_name=pr.source_branch,
                        view=view,
                        pr=pr,
                    )
                )

        if is_hex and not candidates:
            resolved_oid = None
            resolved_subject = ""
            for tag in tags_by_repo.get(rid, []):
                if tag.commit_oid.lower().startswith(hex_q):
                    resolved_oid, resolved_subject = tag.commit_oid, tag.subject
                    break
            if not resolved_oid:
                for dep in deployments_by_repo.get(rid, []):
                    if dep.commit_oid.lower().startswith(hex_q):
                        resolved_oid, resolved_subject = dep.commit_oid, dep.subject
                        break
            if not resolved_oid:
                for dep in gl_deployments_by_repo.get(rid, []):
                    if dep.commit_oid.lower().startswith(hex_q):
                        resolved_oid, resolved_subject = dep.commit_oid, f"{dep.environment_name} ({dep.ref_name})"
                        break
            if not resolved_oid:
                for plan in plans:
                    for item in plan.items:
                        if item.repository_id == rid and item.commit_oid and item.commit_oid.lower().startswith(hex_q):
                            resolved_oid, resolved_subject = item.commit_oid, item.subject
                            break
            if not resolved_oid:
                try:
                    with repository_lock(settings, rid, blocking=False) as acquired:
                        if acquired:
                            git = GitService(cache_path(settings, rid))
                            resolved_oid = git.resolve(hex_q)
                            resolved_subject = git.commit_subjects([resolved_oid]).get(resolved_oid, "")
                except (GitError, OSError, ValueError):
                    pass
            if resolved_oid:
                first_project = (projects_by_repo.get(rid) or [None])[0]
                candidates.append(
                    dict(
                        kind="commit",
                        label=resolved_oid[:12],
                        subtitle=resolved_subject,
                        href=f"/projects/{first_project.id}#repository-{rid}" if first_project else f"/repositories/{rid}",
                        commit_oid=resolved_oid,
                        branch_name=None,
                        view=None,
                        pr=None,
                    )
                )

        default_branch = defaults_by_repo.get(rid)
        main_name = default_branch.name if default_branch else (repo.default_branch or "main")
        main_oid = default_branch.head_oid if default_branch else None
        release_views = [v for v in repo_views if v.role == "release"]

        for item in candidates:
            if len(results) >= MAX_RESULTS:
                return results
            pr = item["pr"]
            view = item["view"]
            branch_name = item["branch_name"]
            commit_oid = item["commit_oid"]
            pr_matches_tip = bool(
                pr
                and (
                    item["kind"] == "pr"
                    or (pr.source_oid and commit_oid and pr.source_oid == commit_oid)
                )
            )
            check_oid = (pr.merge_oid if pr_matches_tip and pr.state == "merged" and pr.merge_oid else None) or commit_oid

            in_main = False
            if branch_name and branch_name == main_name and commit_oid and commit_oid == main_oid:
                in_main = True
            elif (
                view
                and (item["kind"] == "branch" or (check_oid and view.branch.head_oid == check_oid))
                and view.baseline
                and view.baseline.name == main_name
                and view.state in ("identical", "contained")
            ):
                in_main = True
            elif pr_matches_tip and pr.state == "merged" and pr.target_branch == main_name:
                in_main = True
            elif check_oid and main_oid and _is_reachable(settings, rid, check_oid, main_oid, comp_cache):
                in_main = True

            if in_main:
                main_detail = Message("已进主干（{branch}）", branch=main_name)
            elif pr and pr.state in ("open", "opened"):
                main_detail = Message("尚未进主干（MR {mr} 待合并）", mr=gitlab_mr_ref(pr))
            else:
                main_detail = Message("尚未进主干（{branch}）", branch=main_name)

            matched_release = None
            for rel in release_views:
                if (
                    (
                        branch_name == rel.branch.name
                        and (item["kind"] == "branch" or (check_oid and rel.branch.head_oid == check_oid))
                    )
                    or (pr_matches_tip and pr.state == "merged" and pr.target_branch == rel.branch.name)
                    or (check_oid and rel.branch.head_oid and _is_reachable(settings, rid, check_oid, rel.branch.head_oid, comp_cache))
                ):
                    matched_release = rel
                    break
            if matched_release:
                in_release = True
                release_detail = Message("已进发布分支（{branch}）", branch=matched_release.branch.name)
            else:
                in_release = False
                release_detail = Message("尚未进发布分支") if release_views else Message("无独立发布分支")

            matched_plan = None
            matched_plan_item = None
            matched_plan_by_oid = False
            best_rank = None
            repo_project_ids = {p.id for p in projects_by_repo.get(rid, ())}
            for plan in plans:
                if plan.project_id not in repo_project_ids or plan.status == "cancelled":
                    continue
                for r_item in plan.items:
                    if r_item.repository_id != rid:
                        continue
                    pr_matched = bool(pr_matches_tip and r_item.mr_id and str(r_item.mr_id) == str(pr.external_id))
                    exact_oid = bool(check_oid and r_item.commit_oid and r_item.commit_oid == check_oid)
                    oid_reachable = bool(
                        not exact_oid
                        and check_oid
                        and r_item.commit_oid
                        and _is_reachable(settings, rid, check_oid, r_item.commit_oid, comp_cache)
                    )
                    oid_matched = exact_oid or oid_reachable
                    # Branch-name matching only applies to pending/unshipped plans;
                    # never attribute a new commit to an older already-deployed plan by name alone.
                    name_matched = bool(
                        plan.status in ("draft", "active")
                        and r_item.deployed_at is None
                        and (not r_item.commit_oid or oid_matched)
                        and (
                            (branch_name and r_item.branch_name == branch_name)
                            or (matched_release and r_item.branch_name == matched_release.branch.name)
                        )
                    )
                    rank = 0 if (pr_matched or exact_oid) else 1 if oid_reachable else 2 if name_matched else None
                    if rank is not None and (best_rank is None or rank < best_rank):
                        best_rank = rank
                        matched_plan = plan
                        matched_plan_item = r_item
                        matched_plan_by_oid = oid_matched or (pr_matched and not check_oid)
                        if rank == 0:
                            break
                if best_rank == 0:
                    break

            if matched_plan:
                in_plan = True
                plan_detail = Message("{title}（{date}）", title=matched_plan.title, date=matched_plan.scheduled_date)
                plan_href = f"/projects/{matched_plan.project_id}/releases/{matched_plan.id}"
            else:
                in_plan = False
                plan_detail = Message("暂未纳入发布计划")
                plan_href = None

            deployed_record = None
            for pid in repo_project_ids:
                prod = productions.get(pid, {}).get(rid)
                if prod and check_oid and (
                    prod.commit_oid == check_oid or _is_reachable(settings, rid, check_oid, prod.commit_oid, comp_cache)
                ):
                    earliest_live = None
                    for dep in deployments_by_repo.get(rid, ()):
                        if dep.project_id != pid:
                            continue
                        if dep.commit_oid == check_oid or _is_reachable(settings, rid, check_oid, dep.commit_oid, comp_cache):
                            earliest_live = dep
                        else:
                            break
                    deployed_record = earliest_live or prod
                    break
            if not deployed_record and matched_plan_item and matched_plan_item.deployed_at and matched_plan_by_oid:
                deployed_record = SimpleNamespace(
                    tag_name=matched_plan_item.tag_name,
                    branch_name=matched_plan_item.branch_name,
                    commit_oid=matched_plan_item.commit_oid,
                    deployed_at=matched_plan_item.deployed_at,
                )

            if deployed_record:
                deployed = True
                version = deployed_record.tag_name or deployed_record.branch_name
                date_text = deployed_record.deployed_at.astimezone(tz).strftime("%Y-%m-%d") if deployed_record.deployed_at else ""
                if date_text:
                    deploy_detail = Message("已上线（{version} · {date}）", version=version, date=date_text)
                    conclusion = Message("已上线：{version}（{date}）", version=version, date=date_text)
                else:
                    deploy_detail = Message("已上线（{version}）", version=version)
                    conclusion = Message("已上线：{version}", version=version)
            else:
                deployed = False
                deploy_detail = Message("尚未上线")
                if matched_plan:
                    conclusion = Message("尚未上线，已纳入发布计划「{title}」（{date}）", title=matched_plan.title, date=matched_plan.scheduled_date)
                elif in_release and matched_release:
                    conclusion = Message("已进入发布分支 {branch}，尚未上线", branch=matched_release.branch.name)
                elif in_main:
                    conclusion = Message("已合入主干 {branch}，尚未上线", branch=main_name)
                else:
                    conclusion = Message("尚未合入主干 {branch}，尚未上线", branch=main_name)

            external_url = (
                safe_url(pr.web_url, getattr(repo, "connection", None))
                if item["kind"] == "pr" and pr
                else gitlab_branch_url(repo, branch_name)
                if branch_name
                else safe_url(repo.web_url, getattr(repo, "connection", None))
            )
            results.append(
                SimpleNamespace(
                    repository=repo,
                    projects=projects_by_repo.get(rid, []),
                    kind=item["kind"],
                    label=item["label"],
                    subtitle=item["subtitle"],
                    href=item["href"],
                    external_url=external_url,
                    commit_oid=commit_oid,
                    conclusion=conclusion,
                    in_main=in_main,
                    main_detail=main_detail,
                    in_release=in_release,
                    release_detail=release_detail,
                    in_plan=in_plan,
                    plan_detail=plan_detail,
                    plan_href=plan_href,
                    deployed=deployed,
                    deploy_detail=deploy_detail,
                    pipeline_status=(pr.pipeline_status if pr and pr.pipeline_status else (view.branch.pipeline_status if view else None)),
                    pipeline_url=(pr.pipeline_url if pr and pr.pipeline_status else (view.branch.pipeline_url if view else None)),
                    has_conflicts=bool(pr and pr.state in ("open", "opened") and pr.has_conflicts),
                    draft=bool(pr and pr.state in ("open", "opened") and pr.draft),
                )
            )
    return results
