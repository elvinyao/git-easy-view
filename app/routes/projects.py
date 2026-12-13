from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, RedirectResponse
from urllib.parse import urlencode
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.auth import has_users, optional_user, require_project_access
from app.db import get_session
from app.job_progress import progress_batch, progress_context
from app.attention import attention_total, project_attention
from app.models import ProjectRepository, ReleasePlan, Repository, User
from app.project_overview import repository_overview, snapshot_views
from app.releases import current_production, project_release_summary
from app.search import search_delivery
from app.unreleased import repository_unreleased
from app.web import (
    instance_timezone,
    number,
    query_state,
    render,
    visible_projects,
    repository_statuses,
    summarize_statuses,
)

router = APIRouter()


@router.get("/search")
def search_page(
    request: Request,
    user: User | None = Depends(optional_user),
    session: Session = Depends(get_session),
):
    q = request.query_params.get("q", "").strip()[:200]
    project_id = number(request.query_params.get("project_id"), 0, 2**31 - 1)
    scoped_project = require_project_access(session, user, project_id) if project_id else None
    projects = [scoped_project] if scoped_project else visible_projects(session, user)
    project_map = {p.id: p for p in projects}
    links = (
        session.execute(
            select(ProjectRepository.project_id, Repository)
            .join(Repository, Repository.id == ProjectRepository.repository_id)
            .where(ProjectRepository.project_id.in_(project_map))
            .options(selectinload(Repository.connection))
            .order_by(Repository.full_name)
        ).all()
        if project_map
        else []
    )
    repos = {}
    projects_by_repo = {}
    for pid, repo in links:
        repos[repo.id] = repo
        projects_by_repo.setdefault(repo.id, []).append(project_map[pid])
    results = search_delivery(
        session,
        request.app.state.settings,
        list(repos.values()),
        projects_by_repo,
        q,
    )
    return render(
        request,
        "search.html",
        session,
        user,
        search_query=q,
        results=results,
        project=scoped_project,
    )


@router.get("/projects/{project_id}/jobs")
def project_jobs(
    project_id: int,
    request: Request,
    user: User | None = Depends(optional_user),
    session: Session = Depends(get_session),
):
    require_project_access(session, user, project_id)
    return JSONResponse(
        progress_batch(session, request.query_params.get("jobs"), project_id=project_id, user=user),
        headers={"Cache-Control": "no-store"},
    )


@router.get("/")
def home(
    request: Request,
    user: User | None = Depends(optional_user),
    session: Session = Depends(get_session),
):
    projects = visible_projects(session, user)
    if user is None and not projects and not has_users(session):
        return RedirectResponse("/setup", status_code=303)
    links = session.execute(
        select(ProjectRepository.project_id, Repository)
        .join(Repository, Repository.id == ProjectRepository.repository_id)
        .where(ProjectRepository.project_id.in_([p.id for p in projects]))
        .options(selectinload(Repository.connection))
    ).all()
    statuses = repository_statuses(
        session, {repo.id: repo for _, repo in links}.values()
    )
    by_project = {project.id: [] for project in projects}
    repos_by_project = {project.id: [] for project in projects}
    for project_id, repo in links:
        by_project[project_id].append(statuses[repo.id])
        repos_by_project[project_id].append(repo)
    views, _ = snapshot_views(session, list({repo.id: repo for _, repo in links}.values()))
    plans = active_plans(session, [project.id for project in projects])
    tz_name = instance_timezone(session)
    attention = {
        pid: attention_total(project_attention(pid, repos, statuses, views, plans.get(pid, ()), timezone_name=tz_name))
        for pid, repos in repos_by_project.items()
    }
    return render(
        request,
        "home.html",
        session,
        user,
        projects=projects,
        counts={pid: len(items) for pid, items in by_project.items()},
        summaries={pid: summarize_statuses(items) for pid, items in by_project.items()},
        attention=attention,
    )


def active_plans(session, project_ids):
    plans = session.scalars(
        select(ReleasePlan).where(ReleasePlan.project_id.in_(project_ids), ReleasePlan.status == "active")
        .options(selectinload(ReleasePlan.items)).order_by(ReleasePlan.scheduled_date, ReleasePlan.id)
    ).all() if project_ids else []
    result = {}
    for plan in plans:
        result.setdefault(plan.project_id, []).append(plan)
    return result


def project_repositories(session, project_id):
    return session.scalars(
        select(Repository)
        .join(ProjectRepository)
        .where(ProjectRepository.project_id == project_id)
        .options(selectinload(Repository.connection))
        .order_by(Repository.full_name)
    ).all()


@router.get("/projects/{project_id}/attention")
def attention_page(
    project_id: int,
    request: Request,
    user: User | None = Depends(optional_user),
    session: Session = Depends(get_session),
):
    project = require_project_access(session, user, project_id)
    repos = project_repositories(session, project.id)
    views, _ = snapshot_views(session, repos)
    groups = project_attention(
        project.id,
        repos,
        repository_statuses(session, repos),
        views,
        active_plans(session, [project.id]).get(project.id, ()),
        timezone_name=instance_timezone(session),
    )
    return render(request, "attention.html", session, user, project=project, groups=groups,
                  total=attention_total(groups), repository_count=len(repos))


@router.get("/projects/{project_id}/unreleased")
def unreleased_page(
    project_id: int,
    request: Request,
    user: User | None = Depends(optional_user),
    session: Session = Depends(get_session),
):
    project = require_project_access(session, user, project_id)
    repos = project_repositories(session, project.id)
    _, defaults = snapshot_views(session, repos)
    production = current_production(session, project.id)
    rows = [repository_unreleased(session, request.app.state.settings, repo, defaults.get(repo.id), production.get(repo.id))
            for repo in repos]
    rows.sort(key=lambda row: (row.production is None, -(row.ahead or 0), row.repo.full_name))
    return render(request, "unreleased.html", session, user, project=project, rows=rows,
                  recorded=sum(row.production is not None for row in rows),
                  pending=sum(bool(row.ahead) for row in rows))


@router.get("/projects/{project_id}")
def project_page(
    project_id: int,
    request: Request,
    user: User | None = Depends(optional_user),
    session: Session = Depends(get_session),
):
    project = require_project_access(session, user, project_id)
    query = query_state(request)
    repos = session.scalars(
        select(Repository)
        .join(ProjectRepository)
        .where(ProjectRepository.project_id == project.id)
        .options(selectinload(Repository.connection))
        .order_by(Repository.full_name)
    ).all()
    all_count = len(repos)
    statuses = repository_statuses(session, repos)
    summary = summarize_statuses(statuses.values())
    views, _ = snapshot_views(session, repos)
    tz_name = instance_timezone(session)
    attention_count = attention_total(project_attention(
        project.id, repos, statuses, views, active_plans(session, [project.id]).get(project.id, ()), timezone_name=tz_name))
    q_fold = query["q"].casefold()
    role_filter = query["role"]
    matches = {}
    filtered_repos = []
    for repo in repos:
        repo_views = [v for v in views[repo.id] if not v.branch.deleted and (not role_filter or v.role == role_filter)]
        if q_fold:
            branch_matches = [v for v in repo_views if q_fold in v.branch.name.casefold()]
            repo_name_matches = q_fold in repo.full_name.casefold()
            if branch_matches:
                matches[repo.id] = branch_matches
                filtered_repos.append(repo)
            elif repo_name_matches and (not role_filter or repo_views):
                matches[repo.id] = repo_views
                filtered_repos.append(repo)
            else:
                matches[repo.id] = []
        else:
            matches[repo.id] = repo_views
            if not role_filter or repo_views:
                filtered_repos.append(repo)
    repos = filtered_repos
    count = len(repos)
    page = query["page"]
    displayed = repos[(page - 1) * 50 : page * 50]
    overviews = {
        repo.id: repository_overview(request.app.state.settings, repo, views[repo.id], matches[repo.id])
        for repo in displayed
    }
    return_query = urlencode([(key, value) for key, value in request.query_params.multi_items() if key in ("q", "role", "page", "lang") and value])
    project_return_path = f"/projects/{project.id}" + ("?" + return_query if return_query else "")

    def branch_urls(view):
        branch = view.branch
        return_path = project_return_path + f"#repository-{branch.repository_id}"
        params = dict(return_to=return_path)
        if view.baseline:
            params["target_id"] = view.baseline.id
        if "lang" in request.query_params:
            params["lang"] = request.state.locale
        return dict(
            href=f"/repositories/{branch.repository_id}/branches/{branch.id}?" + urlencode(params),
        )

    production, upcoming = project_release_summary(session, project.id)
    return render(
        request,
        "project.html",
        session,
        user,
        project=project,
        production=production,
        upcoming=upcoming,
        job_progress=progress_context(session, request, project_id=project.id, user=user),
        repositories=displayed,
        total=count,
        all_count=all_count,
        branch_count=sum(len(items) for items in views.values()),
        overviews=overviews,
        stale_count=summary["attention"],
        summary=summary,
        repo_statuses=statuses,
        branch_urls=branch_urls,
        project_return_path=project_return_path,
        attention_count=attention_count,
    )
