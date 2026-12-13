"""Tests for the online GitLab Delivery Control Tower capabilities."""

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import jobs
from app.git_service import GitError, clone_bare
from app.models import (
    AppSetting,
    Branch,
    Deployment,
    GitLabDeployment,
    GitTag,
    PlatformConnection,
    PullRequest,
    ReleaseItem,
    ReleasePlan,
    Repository,
    SyncJob,
    User,
    utc_now,
)
from app.providers import (
    EnvironmentDeployment,
    GitLabProvider,
    PR,
    Pipeline,
    Repo,
    is_production_environment,
)
from app.releases import current_production, reconcile
from test_jobs import enqueue, system
from test_pages import admin_pages, pages, post_form
from test_sync import branch_rows, git, remote


def test_clone_bare_uses_blobless_filter_for_https_and_falls_back_when_unsupported(tmp_path, monkeypatch):
    calls = []

    def fake_run(args, *, env=None, allow_file_transport=False, timeout=30, allowed_codes=(0,), inspect_stderr=None):
        calls.append(list(args))
        if "--filter=blob:none" in args:
            if inspect_stderr is not None:
                inspect_stderr.append("fatal: filtering not recognized by server")
            raise GitError("Git operation failed (exit 128)")
        return 0, ""

    monkeypatch.setattr("app.git_service._run", fake_run)
    dest = tmp_path / "repo.git"
    clone_bare("https://gitlab.example.com/team/api.git", dest)
    assert any("--filter=blob:none" in cmd for cmd in calls)
    assert any(cmd[:2] == ["clone", "--bare"] and "--filter=blob:none" not in cmd for cmd in calls)
    assert any(cmd[-2:] == ["remote.origin.fetch", "+refs/heads/*:refs/heads/*"] for cmd in calls)


def test_clone_bare_does_not_mask_non_filter_errors(tmp_path, monkeypatch):
    calls = []

    def fake_run(args, *, env=None, allow_file_transport=False, timeout=30, allowed_codes=(0,), inspect_stderr=None):
        calls.append(list(args))
        if inspect_stderr is not None:
            inspect_stderr.append("fatal: authentication failed")
        raise GitError("Git operation failed (exit 128)")

    monkeypatch.setattr("app.git_service._run", fake_run)
    with pytest.raises(GitError):
        clone_bare("https://gitlab.example.com/team/api.git", tmp_path / "repo.git")
    assert len(calls) == 1


def test_gitlab_provider_deep_apis_pipelines_environments_and_ce_fallback():
    sha = "a" * 40

    def respond(req):
        if req.url.path == "/api/v4/projects/1/merge_requests":
            state = req.url.params.get("state")
            if state == "opened":
                return httpx.Response(200, json=[{
                    "id": 9001, "iid": 42, "title": "Add payments",
                    "web_url": "https://gitlab.example.com/team/api/-/merge_requests/42",
                    "state": "opened", "source_project_id": 1, "target_project_id": 1,
                    "source_branch": "feature/pay", "target_branch": "main", "sha": sha,
                    "draft": False, "has_conflicts": True, "detailed_merge_status": "conflict",
                    "blocking_discussions_resolved": False,
                    "author": {"username": "dev1"}, "reviewers": [{"username": "lead1"}],
                    "head_pipeline": {"status": "failed", "web_url": "https://gitlab.example.com/team/api/-/pipelines/555"},
                    "updated_at": "2026-01-02T00:00:00Z",
                }])
            return httpx.Response(200, json=[])
        if req.url.path == "/api/v4/projects/1/merge_requests/42/approvals":
            return httpx.Response(403, json={"message": "CE endpoint restricted"})
        if req.url.path == "/api/v4/projects/1/pipelines":
            return httpx.Response(200, json=[
                {"id": 555, "ref": "feature/pay", "sha": sha, "status": "failed",
                 "web_url": "https://gitlab.example.com/team/api/-/pipelines/555", "updated_at": "2026-01-02T01:00:00Z"},
                {"id": 556, "ref": "main", "sha": "b" * 40, "status": "success",
                 "web_url": "https://evil.example/hijack", "updated_at": "2026-01-02T02:00:00Z"},
            ])
        if req.url.path == "/api/v4/projects/1/environments":
            return httpx.Response(200, json=[
                {"id": 1, "name": "staging", "tier": "staging"},
                {"id": 2, "name": "production", "tier": "production"},
            ])
        if req.url.path == "/api/v4/projects/1/deployments":
            assert req.url.params.get("environment") == "production"
            return httpx.Response(200, json=[{
                "id": 701, "status": "success", "ref": "v2.1.0", "tag": True, "sha": sha,
                "updated_at": "2026-01-02T03:00:00Z",
                "environment": {"name": "production", "tier": "production"},
                "deployable": {"web_url": "https://gitlab.example.com/team/api/-/jobs/888"},
                "user": {"username": "ci-bot"},
            }])
        raise AssertionError(req.url)

    conn = PlatformConnection(name="gl", kind="gitlab", base_url="https://gitlab.example.com")
    client = httpx.Client(transport=httpx.MockTransport(respond))
    with GitLabProvider(conn, "secret", client=client) as provider:
        mrs = provider.pull_requests("1", None)
        assert len(mrs) == 1
        assert mrs[0].iid == 42 and mrs[0].has_conflicts is True
        assert mrs[0].blocking_discussions_resolved is False
        assert mrs[0].approved is None  # 403 degraded gracefully without AuthenticationError
        assert mrs[0].pipeline_status == "failed"

        pipes = provider.pipelines("1")
        assert len(pipes) == 2
        assert pipes[0].web_url == "https://gitlab.example.com/team/api/-/pipelines/555"
        assert pipes[1].web_url is None  # Cross-origin URL stripped safely

        deps = provider.production_deployments("1")
        assert len(deps) == 1
        assert deps[0].environment_name == "production" and deps[0].is_tag is True
        assert deps[0].commit_oid == sha and deps[0].triggered_by == "ci-bot"
    client.close()


def test_is_production_environment_defaults_and_custom_patterns():
    assert is_production_environment("production", "production")
    assert is_production_environment("prod-us", None)
    assert is_production_environment("live", "production")
    assert not is_production_environment("staging", "staging")
    assert is_production_environment("live-eu", "other", "live-*")
    assert not is_production_environment("production", "production", "live-*")


def test_scoped_sync_applies_pipelines_and_deployments_without_git_fetch(system, remote):
    main_oid = git(remote, "rev-parse", "main")
    feature_oid = git(remote, "rev-parse", "feature/one")
    state = {"pipeline_status": "failed", "deploy_oid": main_oid, "git_calls": 0}

    class DeepProvider:
        web_root = "https://gitlab.example.com"

        def repository(self, external_id):
            return Repo("1", "team/repo", "https://gitlab.example.com/team/repo", "https://gitlab.example.com/team/repo.git", "main")

        def pull_requests(self, external_id, since):
            return [PR(
                "901", "Feature MR", "https://gitlab.example.com/team/repo/-/merge_requests/15", "open",
                "1", "feature/one", feature_oid, "1", "main", None, utc_now(), None,
                iid=15, has_conflicts=True, author_username="dev1",
            )]

        def pipelines(self, external_id, limit=100):
            return [
                Pipeline("10", "main", main_oid, state["pipeline_status"], "https://gitlab.example.com/team/repo/-/pipelines/10", utc_now()),
                Pipeline("11", "feature/one", feature_oid, "failed", "https://gitlab.example.com/team/repo/-/pipelines/11", utc_now()),
            ]

        def production_deployments(self, external_id, pattern="", *, limit=20):
            return [EnvironmentDeployment(
                "dep-1", "production", "production", "main", False, state["deploy_oid"], utc_now(),
                "https://gitlab.example.com/team/repo/-/jobs/1", "ci-bot",
            )]

        @contextmanager
        def factory(self, connection, token):
            yield self

    provider = DeepProvider()
    # 1. Full initial sync publishes branches, MRs, pipelines, and production deployment.
    full_job = enqueue(system, scope="full")
    jobs.run_sync_job(full_job.id, settings=system.settings, provider_factory=provider.factory, local_source=remote)
    with Session(system.engine) as session:
        branches = branch_rows(session, system)
        assert branches["main"].pipeline_status == "failed"
        assert branches["feature/one"].pipeline_status == "failed"
        pr = session.scalar(select(PullRequest))
        assert pr.iid == 15 and pr.pipeline_status == "failed" and pr.has_conflicts is True
        dep = session.scalar(select(GitLabDeployment))
        assert dep.commit_oid == main_oid and dep.environment_name == "production"

    # 2. Scoped pipelines sync updates pipeline status WITHOUT touching Git bare cache.
    state["pipeline_status"] = "success"

    def forbid_git(*args, **kwargs):
        state["git_calls"] += 1
        raise AssertionError("Scoped API/pipeline sync must not invoke git fetch")

    pipe_job = enqueue(system, scope="pipelines")
    jobs.run_sync_job(pipe_job.id, settings=system.settings, provider_factory=provider.factory, fetch=forbid_git, clone=forbid_git)
    assert state["git_calls"] == 0
    with Session(system.engine) as session:
        assert branch_rows(session, system)["main"].pipeline_status == "success"
        assert session.get(SyncJob, pipe_job.id).status == "succeeded"


def test_gitlab_deployment_fusion_rollback_precedence_and_plan_reconciliation(app, admin_pages):
    ids = admin_pages
    now = utc_now()
    with Session(app.state.engine) as session:
        admin = session.scalar(select(User).where(User.is_admin.is_(True)))
        # Create active release plan waiting for deployment of b*40.
        plan = ReleasePlan(project_id=ids["project"], title="Prod release", scheduled_date="2026-10-10", status="active", created_by_id=admin.id)
        session.add(plan)
        session.flush()
        item = ReleaseItem(plan_id=plan.id, repository_id=ids["repo"], branch_name="feature/login",
                           tag_name="v2.0", commit_oid="b" * 40, target_branch="main")
        session.add(item)
        # Sync a GitLab production deployment matching b*40.
        session.add(GitLabDeployment(
            repository_id=ids["repo"], external_id="gl-100", environment_name="production", environment_tier="production",
            ref_name="v2.0", is_tag=True, commit_oid="b" * 40, deployed_at=now - timedelta(minutes=10),
            web_url="https://gitlab.example.com/team/api/-/jobs/100", triggered_by="ci-bot",
        ))
        session.flush()
        reconcile(session, ids["repo"])
        session.commit()

        assert item.deployed_at is not None
        prod = current_production(session, ids["project"])[ids["repo"]]
        assert prod.commit_oid == "b" * 40 and prod.source == "gitlab_environment" and prod.environment_name == "production"

        # Add an older manual deploy then a newer manual rollback; rollback must beat the older GitLab deployment.
        older = Deployment(project_id=ids["project"], repository_id=ids["repo"], branch_name="main",
                           commit_oid="a" * 40, deployed_at=now - timedelta(hours=1), actor_id=admin.id, notes="Old deploy")
        session.add(older)
        session.flush()
        rollback = Deployment(project_id=ids["project"], repository_id=ids["repo"], branch_name="main",
                              commit_oid="a" * 40, deployed_at=now - timedelta(minutes=5), recorded_at=now,
                              actor_id=admin.id, notes="Emergency rollback", rollback_of_id=older.id)
        session.add(rollback)
        session.commit()
        session.info.clear()
        prod_after_rollback = current_production(session, ids["project"])[ids["repo"]]
        assert prod_after_rollback.commit_oid == "a" * 40 and prod_after_rollback.rollback_of_id == older.id


def test_gitlab_webhook_auth_routing_and_scope_coalescing(app, client, admin_pages):
    ids = admin_pages
    cid = ids["connection"]
    endpoint = f"/api/webhooks/gitlab/{cid}"

    # 1. Rejected before secret is configured.
    assert client.post(endpoint, headers={"X-Gitlab-Event": "Push Hook"}, json={"project": {"id": 1}}).status_code == 403

    # 2. Admin generates Webhook Secret via management page.
    resp = post_form(client, f"/admin/connections/{cid}/webhook-secret", action="generate")
    assert resp.status_code == 200 and "gev_glwh_" in resp.text
    with Session(app.state.engine) as session:
        secret = app.state.settings.decrypt_token(session.get(PlatformConnection, cid).encrypted_webhook_secret)

    # 3. Wrong secret rejected.
    assert client.post(endpoint, headers={"X-Gitlab-Token": "wrong", "X-Gitlab-Event": "Push Hook"}, json={"project": {"id": 1}}).status_code == 403

    # 4. Pending pipeline noise is ignored.
    ignored = client.post(
        endpoint,
        headers={"X-Gitlab-Token": secret, "X-Gitlab-Event": "Pipeline Hook"},
        json={"project": {"id": 1}, "object_attributes": {"status": "pending"}},
    )
    assert ignored.status_code == 202 and ignored.json()["status"] == "ignored"

    # 5. Failed pipeline queues scope="pipelines"; subsequent Deployment Hook coalesces into scope="api"; Push Hook upgrades to "full".
    r1 = client.post(
        endpoint,
        headers={"X-Gitlab-Token": secret, "X-Gitlab-Event": "Pipeline Hook"},
        json={"project": {"id": 1}, "object_attributes": {"status": "failed"}},
    )
    assert r1.status_code == 202 and r1.json()["scope"] == "pipelines"
    r2 = client.post(
        endpoint,
        headers={"X-Gitlab-Token": secret, "X-Gitlab-Event": "Deployment Hook"},
        json={"project": {"id": 1}, "status": "success"},
    )
    assert r2.status_code == 202 and r2.json()["job_id"] == r1.json()["job_id"] and r2.json()["scope"] == "api"
    r3 = client.post(
        endpoint,
        headers={"X-Gitlab-Token": secret, "X-Gitlab-Event": "Push Hook"},
        json={"project": {"id": 1}},
    )
    assert r3.status_code == 202 and r3.json()["job_id"] == r1.json()["job_id"] and r3.json()["scope"] == "full"

    # 6. Untracked repository is ignored cleanly without creating a job.
    r4 = client.post(
        endpoint,
        headers={"X-Gitlab-Token": secret, "X-Gitlab-Event": "Push Hook"},
        json={"project": {"id": 99999}},
    )
    assert r4.status_code == 202 and r4.json()["reason"] == "untracked_repository"
    with Session(app.state.engine) as session:
        assert session.get(PlatformConnection, cid).last_webhook_at is not None
        assert session.get(Repository, ids["repo"]).last_webhook_at is not None


def test_control_tower_views_ci_mr_conflicts_diff_links_and_iid_search(app, client, pages):
    ids = pages
    now = utc_now()
    with Session(app.state.engine) as session:
        main = session.get(Branch, ids["main"])
        main.pipeline_status = "failed"
        main.pipeline_url = "https://gitlab.example.com/team/api/-/pipelines/999"
        main.pipeline_oid = main.head_oid
        repo = session.get(Repository, ids["repo"])
        repo.last_webhook_at = now
        session.add_all([
            PullRequest(
                connection_id=ids["connection"], repository_id=ids["repo"],
                external_id="884422", iid=12, title="Checkout hotfix",
                web_url="https://gitlab.example.com/team/api/-/merge_requests/12",
                state="open", source_repository_id=ids["repo"], source_branch="feature/login",
                source_oid="b" * 40, target_repository_id=ids["repo"], target_branch="main",
                draft=False, has_conflicts=True, pipeline_status="failed",
                pipeline_url="https://gitlab.example.com/team/api/-/pipelines/998",
                author_username="alice", reviewers=["bob"], approved=False, approvals_count=0, approvals_required=1,
            ),
            PullRequest(
                connection_id=ids["connection"], repository_id=ids["repo"],
                external_id="884423", iid=13, title="WIP draft",
                web_url="https://gitlab.example.com/team/api/-/merge_requests/13",
                state="open", source_repository_id=ids["repo"], source_branch="feature/login",
                source_oid="b" * 40, target_repository_id=ids["repo"], target_branch="main",
                draft=True, has_conflicts=True, pipeline_status="failed",
            ),
            GitLabDeployment(
                repository_id=ids["repo"], external_id="dep-prod", environment_name="production",
                environment_tier="production", ref_name="main", is_tag=False, commit_oid="a" * 40,
                deployed_at=now - timedelta(hours=1), web_url="https://gitlab.example.com/team/api/-/jobs/77",
            ),
        ])
        session.commit()

    # Project overview shows CI pill, MR !12, conflict badge, Webhook live badge, and GitLab link.
    overview = client.get(f"/projects/{ids['project']}").text
    assert "CI 失败" in overview
    assert "!12" in overview and "冲突" in overview and "Webhook 实时" in overview
    assert "https://gitlab.example.com/team/api" in overview

    # Attention view flags main CI failure & non-draft conflicted MR !12, while skipping Draft !13.
    attention = client.get(f"/projects/{ids['project']}/attention").text
    assert "主干或发布分支 CI 流水线失败" in attention
    assert "存在冲突或 CI 失败的活跃 MR" in attention
    assert "!12 · Checkout hotfix" in attention
    assert "!13 · WIP draft" not in attention

    # Global search finds GitLab MR by !iid (not global DB id).
    search = client.get("/search", params={"q": "!12"}).text
    assert "MR !12 · Checkout hotfix" in search

    # Branch detail includes direct GitLab compare link and conflict conclusion.
    branch_page = client.get(f"/repositories/{ids['repo']}/branches/{ids['feature']}").text
    assert "MR !12 存在合并冲突" in branch_page
    assert "https://gitlab.example.com/team/api/-/compare/main...feature%2Flogin" in branch_page


def test_migration_0005_disables_legacy_non_gitlab_connections(tmp_path, monkeypatch):
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import text
    from app.db import make_engine

    database = "sqlite:///" + str(tmp_path / "m0005.db")
    monkeypatch.setenv("GEV_DATABASE_URL", database)
    monkeypatch.setenv("GEV_PRODUCTION", "false")
    config = Config("alembic.ini")
    command.upgrade(config, "0004")
    engine = make_engine(database)
    with engine.begin() as conn:
        conn.execute(text(
            "INSERT INTO platform_connections(name, kind, base_url, auth_disabled) VALUES "
            "('OldGH', 'github', 'https://github.com', 0),"
            "('OldLocal', 'local', '/data/local-git', 0),"
            "('LiveGL', 'gitlab', 'https://gitlab.example.com', 0)"
        ))
    command.upgrade(config, "0005")
    with engine.connect() as conn:
        rows = {
            name: (disabled, error)
            for name, disabled, error in conn.execute(
                text("SELECT name, auth_disabled, last_error FROM platform_connections")
            ).all()
        }
        assert rows["OldGH"][0] == 1 and rows["OldGH"][1]
        assert rows["OldLocal"][0] == 1 and rows["OldLocal"][1]
        assert rows["LiveGL"][0] == 0 and rows["LiveGL"][1] is None
    engine.dispose()


def test_scoped_sync_preserves_git_freshness_and_api_error_semantics(system, remote):
    """API-only webhook jobs must not leave git_pending stuck or mask a failed MR sync."""
    from app.web import repository_statuses

    main_oid = git(remote, "rev-parse", "main")
    now = utc_now()

    class ProviderStub:
        web_root = "https://gitlab.example.com"

        def __init__(self, connection, token):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def repository(self, external_id):
            return Repo(external_id, "team/api", "https://gitlab.example.com/team/api", "https://gitlab.example.com/team/api.git", "main")

        def pull_requests(self, external_id, since):
            return []

        def pipelines(self, external_id, limit=100):
            return [Pipeline("900", "main", main_oid, "success", "https://gitlab.example.com/team/api/-/pipelines/900", now)]

        def production_deployments(self, external_id, environment_pattern="", limit=20):
            return []

    full_job = enqueue(system, scope="full")
    jobs.run_sync_job(full_job.id, settings=system.settings, provider_factory=ProviderStub, local_source=remote)

    with Session(system.engine) as session:
        repo = session.get(Repository, system.repo_id)
        first_api_synced = repo.api_synced_at
        assert repo.snapshot_generation == repo.requested_generation == 1

    # Pipeline-only webhook job succeeds: git_pending must NOT get stuck, and api_synced_at stays honest.
    pipe_job = enqueue(system, scope="pipelines")
    jobs.run_sync_job(pipe_job.id, settings=system.settings, provider_factory=ProviderStub, local_source=remote)

    with Session(system.engine) as session:
        repo = session.get(Repository, system.repo_id)
        status = repository_statuses(session, [repo])[repo.id]
        assert repo.snapshot_generation == repo.requested_generation == 2
        assert repo.api_generation == 2
        assert repo.api_synced_at == first_api_synced
        assert status.git_state == "正常"
        assert status.api_state == "正常"
        assert not status.pending

        # Simulate a prior MR sync error: a pipeline-only sync must NOT clear api_error.
        repo.api_error = "Platform synchronization failed"
        session.commit()

    pipe_job2 = enqueue(system, scope="pipelines")
    jobs.run_sync_job(pipe_job2.id, settings=system.settings, provider_factory=ProviderStub, local_source=remote)
    with Session(system.engine) as session:
        repo = session.get(Repository, system.repo_id)
        assert repo.api_error == "Platform synchronization failed"
        assert repo.api_generation == 2


def test_webhook_auth_before_body_size_ignored_timestamp_and_running_pipeline_no_thrash(app, client, admin_pages):
    ids = admin_pages
    settings = app.state.settings
    secret = "wh-secret-review-check"
    with Session(app.state.engine) as session:
        conn = session.get(PlatformConnection, ids["connection"])
        conn.encrypted_webhook_secret = settings.encrypt_token(secret)
        conn.auth_disabled = False
        conn.last_webhook_at = None
        repo = session.get(Repository, ids["repo"])
        repo_external_id = repo.external_id
        repo.requested_generation = 1
        session.add(
            SyncJob(
                repository_id=repo.id,
                kind="sync",
                status="running",
                generation=1,
                parameters={"scope": "full"},
            )
        )
        session.commit()

    # Invalid token with huge payload is rejected 403 before reading body.
    oversized = b"{" + b" " * (1024 * 1024 + 32) + b"}"
    bad = client.post(
        f"/api/webhooks/gitlab/{ids['connection']}",
        headers={"X-Gitlab-Token": "wrong", "X-Gitlab-Event": "Push Hook"},
        content=oversized,
    )
    assert bad.status_code == 403

    # Valid token with huge payload returns 413.
    too_big = client.post(
        f"/api/webhooks/gitlab/{ids['connection']}",
        headers={"X-Gitlab-Token": secret, "X-Gitlab-Event": "Push Hook"},
        content=oversized,
    )
    assert too_big.status_code == 413

    # Ignored pipeline status still updates connection.last_webhook_at for connectivity visibility.
    ignored = client.post(
        f"/api/webhooks/gitlab/{ids['connection']}",
        headers={"X-Gitlab-Token": secret, "X-Gitlab-Event": "Pipeline Hook"},
        json={"project": {"id": repo_external_id}, "object_attributes": {"status": "pending"}},
    )
    assert ignored.status_code == 202 and ignored.json()["status"] == "ignored"
    with Session(app.state.engine) as session:
        assert session.get(PlatformConnection, ids["connection"]).last_webhook_at is not None

    # Transient Pipeline Hook (running) must NOT supersede an in-flight full sync.
    running_ev = client.post(
        f"/api/webhooks/gitlab/{ids['connection']}",
        headers={"X-Gitlab-Token": secret, "X-Gitlab-Event": "Pipeline Hook"},
        json={"project": {"id": repo_external_id}, "object_attributes": {"status": "running"}},
    )
    assert running_ev.status_code == 202
    with Session(app.state.engine) as session:
        assert session.get(Repository, ids["repo"]).requested_generation == 1

    # Terminal Pipeline Hook (success) DOES supersede so final CI status is never lost.
    done_ev = client.post(
        f"/api/webhooks/gitlab/{ids['connection']}",
        headers={"X-Gitlab-Token": secret, "X-Gitlab-Event": "Pipeline Hook"},
        json={"project": {"id": repo_external_id}, "object_attributes": {"status": "success"}},
    )
    assert done_ev.status_code == 202
    with Session(app.state.engine) as session:
        assert session.get(Repository, ids["repo"]).requested_generation == 2


def test_fork_mr_does_not_collide_with_upstream_main_branch(app, pages):
    from app.project_overview import snapshot_views

    ids = pages
    with Session(app.state.engine) as session:
        repo = session.get(Repository, ids["repo"])
        session.add(
            PullRequest(
                connection_id=repo.connection_id,
                repository_id=repo.id,
                external_id="9999",
                iid=99,
                title="Fork MR from main",
                web_url="https://gitlab.example.com/team/api/-/merge_requests/99",
                state="open",
                source_external_repo_id="other-fork-repo",
                target_external_repo_id=repo.external_id,
                source_branch="main",
                target_branch="main",
                has_conflicts=True,
                updated_at=utc_now(),
            )
        )
        session.commit()
        views, _ = snapshot_views(session, [repo])
        main_view = next(v for v in views[repo.id] if v.branch.name == "main")
        assert all(pr.external_id != "9999" for pr in main_view.open_mrs)


def test_environment_rule_filters_gitlab_history_and_enqueues_deployments_sync_and_search_ci_link(app, client, admin_pages):
    ids = admin_pages
    now = utc_now()
    deploy_sha = "d" * 40
    with Session(app.state.engine) as session:
        repo = session.get(Repository, ids["repo"])
        conn = session.get(PlatformConnection, ids["connection"])
        conn.auth_disabled = False
        session.add_all([
            GitLabDeployment(
                repository_id=repo.id,
                external_id="gl-prod-eu",
                environment_name="prod-eu",
                environment_tier="production",
                ref_name="v5.0.0",
                is_tag=True,
                commit_oid=deploy_sha,
                deployed_at=now - timedelta(minutes=5),
                web_url="https://gitlab.example.com/team/api/-/jobs/801",
            ),
            GitLabDeployment(
                repository_id=repo.id,
                external_id="gl-prod-us",
                environment_name="prod-us",
                environment_tier="production",
                ref_name="v4.9.0",
                is_tag=True,
                commit_oid="e" * 40,
                deployed_at=now - timedelta(minutes=10),
                web_url="https://gitlab.example.com/team/api/-/jobs/800",
            ),
        ])
        feature = session.get(Branch, ids["feature"])
        feature.pipeline_status = "failed"
        feature.pipeline_url = "https://gitlab.example.com/team/api/-/pipelines/404"
        session.commit()

    # Save per-repo environment rule matching only prod-eu; should enqueue a deployments sync.
    resp = post_form(
        client,
        f"/projects/{ids['project']}/production/{ids['repo']}/environment-rule",
        production_environment_pattern="prod-eu",
    )
    assert resp.status_code == 303
    with Session(app.state.engine) as session:
        latest_job = session.scalar(
            select(SyncJob).where(SyncJob.repository_id == ids["repo"]).order_by(SyncJob.id.desc()).limit(1)
        )
        assert latest_job is not None and latest_job.parameters.get("scope") == "deployments"

    prod_html = client.get(f"/projects/{ids['project']}/production/{ids['repo']}").text
    assert "prod-eu" in prod_html
    assert "prod-us" not in prod_html

    # Search resolves GitLab-deployed commit SHA and renders clickable pipeline URL for branches.
    sha_search = client.get("/search", params={"q": deploy_sha[:8]}).text
    assert deploy_sha[:12] in sha_search and "已上线" in sha_search
    branch_search = client.get("/search", params={"q": "feature/login"}).text
    assert "https://gitlab.example.com/team/api/-/pipelines/404" in branch_search
