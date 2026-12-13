"""Tests for the 6 subtractions and 6 additions."""

import hashlib
from datetime import timedelta
from pathlib import Path
import subprocess

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import (
    AppSetting,
    Branch,
    Comparison,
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
from app.releases import current_production
from app.notifications import notify_sync_failure, send_due_notifications, webhook_payload
from app.scheduler import record_worker_heartbeat
from test_auth import csrf_from
from test_pages import admin_pages, pages, post_form


def test_subtractions_1_to_3_views_filters_and_plain_language(app, client, admin_pages):
    ids = admin_pages
    with Session(app.state.engine) as session:
        session.add(
            PullRequest(
                connection_id=ids["connection"],
                repository_id=ids["repo"],
                external_id="12",
                title="Add login flow",
                web_url="https://github.com/team/api/pull/12",
                state="open",
                source_repository_id=ids["repo"],
                source_branch="feature/login",
                target_repository_id=ids["repo"],
                target_branch="main",
            )
        )
        session.commit()

    # Subtraction 1 & 2: single expandable table, single search box + role pills, no deleted widgets.
    project_html = client.get(f"/projects/{ids['project']}").text
    assert 'data-repository-summary=' in project_html
    assert 'data-repository-branches=' in project_html
    assert 'class="role-shortcuts"' in project_html
    for removed in (
        'id="project-inspector"',
        'class="overview-repo-nav"',
        'class="overview-legend"',
        'class="overview-density"',
        'class="overview-refresh"',
        'name="repo_q"',
        'name="relation"',
        'name="attention"',
    ):
        assert removed not in project_html

    # Repository page redirects into the project table.
    repo_redirect = client.get(f"/repositories/{ids['repo']}", follow_redirects=False)
    assert repo_redirect.status_code == 303
    assert repo_redirect.headers["location"].endswith(f"/projects/{ids['project']}#repository-{ids['repo']}")

    # Subtraction 3: plain human conclusion first, technical evidence folded in <details>.
    branch_html = client.get(f"/repositories/{ids['repo']}/branches/{ids['feature']}").text
    assert "feature/login 有 3 个提交还没进 main，MR !12 等待合并，还没上线。" in branch_html
    assert '<details class="panel detail-section branch-evidence">' in branch_html
    assert branch_html.index("feature/login 有 3 个提交还没进 main") < branch_html.index("固定 OID")

    # Branch configuration page keeps only searchable merge target dropdown.
    cfg_html = client.get(f"/admin/branches/{ids['feature']}").text
    assert 'data-select-search="field-manual_targets"' in cfg_html
    assert 'name="manual_source_branch_id"' not in cfg_html
    assert 'name="main_comparison_branch_id"' not in cfg_html
    assert post_form(client, f"/admin/branches/{ids['feature']}", manual_targets=str(ids["main"])).status_code == 303
    with Session(app.state.engine) as session:
        branch = session.get(Branch, ids["feature"])
        assert branch.config.manual_targets == [ids["main"]]
        assert branch.config.main_comparison_branch_id is None


def test_subtractions_4_to_6_sync_states_timezone_terminology_and_defaults(app, client, admin_pages):
    ids = admin_pages
    now = utc_now()
    with Session(app.state.engine) as session:
        repo = session.get(Repository, ids["repo"])
        repo.git_synced_at = repo.api_synced_at = now - timedelta(minutes=5)
        repo.snapshot_generation = repo.api_generation = repo.requested_generation = 1
        session.commit()

    # Subtraction 4: 3 states ("正常", "数据较旧", "失败") + "X 分钟前更新".
    home_html = client.get("/").text
    assert 'data-sync-attention="0"' in home_html
    assert "正常" in home_html and "5 分钟前更新" in home_html
    proj_html = client.get(f"/projects/{ids['project']}").text
    assert 'data-sync-state="healthy"' in proj_html

    with Session(app.state.engine) as session:
        repo = session.get(Repository, ids["repo"])
        repo.git_synced_at = now - timedelta(hours=2)
        session.commit()
    stale_html = client.get(f"/projects/{ids['project']}").text
    assert 'data-sync-state="stale"' in stale_html and "数据较旧" in stale_html

    with Session(app.state.engine) as session:
        repo = session.get(Repository, ids["repo"])
        repo.sync_error = "fetch failed"
        session.commit()
    failed_html = client.get(f"/projects/{ids['project']}").text
    assert 'data-sync-state="failed"' in failed_html and "失败" in failed_html

    # Subtraction 5: instance timezone + unified Chinese terminology (no 本番 / RLS 计划 / 日本时间 in zh-CN).
    assert post_form(client, "/admin/settings/timezone", timezone="Asia/Shanghai").status_code == 303
    releases_zh = client.get(f"/projects/{ids['project']}/releases?lang=zh-CN").text
    assert "创建发布计划" in releases_zh and "线上版本概览" in releases_zh
    assert "本番" not in releases_zh and "RLS" not in releases_zh and "日本时间" not in releases_zh
    releases_ja = client.get(f"/projects/{ids['project']}/releases?lang=ja").text
    assert "リリース計画" in releases_ja and "本番" in releases_ja

    # Subtraction 6: global defaults for sync interval and role prefixes.
    assert (
        post_form(
            client,
            "/admin/settings/defaults",
            sync_interval_seconds="900",
            release_prefixes="rel/,release/",
            feature_prefixes="feat/,feature/",
        ).status_code
        == 303
    )
    with Session(app.state.engine) as session:
        repo = session.get(Repository, ids["repo"])
        assert repo.sync_interval_seconds == 900
        assert repo.role_prefixes["release"] == ["rel/", "release/"]


def test_addition_1_global_search_delivery_chain(app, client, pages, user):
    ids = pages
    now = utc_now()
    with Session(app.state.engine) as session:
        rel = Branch(repository_id=ids["repo"], name="release/2026.11", head_oid="b" * 40, commit_time=now)
        session.add(rel)
        comp = session.scalar(
            select(Comparison).where(
                Comparison.repository_id == ids["repo"],
                Comparison.source_oid == "b" * 40,
                Comparison.target_oid == "a" * 40,
            )
        )
        comp.state = "contained"
        comp.ahead = 0
        comp.behind = 1
        session.add(
            PullRequest(
                connection_id=ids["connection"],
                repository_id=ids["repo"],
                external_id="12",
                title="Login OAuth",
                web_url="https://github.com/team/api/pull/12",
                state="merged",
                source_repository_id=ids["repo"],
                source_branch="feature/login",
                source_oid="b" * 40,
                merge_oid="b" * 40,
                target_repository_id=ids["repo"],
                target_branch="main",
                merged_at=now,
            )
        )
        plan = ReleasePlan(
            project_id=ids["project"],
            title="11 月正式发布",
            scheduled_date="2026-11-25",
            status="active",
            created_by_id=user.id,
        )
        session.add(plan)
        session.flush()
        item = ReleaseItem(
            plan_id=plan.id,
            repository_id=ids["repo"],
            branch_name="release/2026.11",
            tag_name="v2026.11",
            commit_oid="b" * 40,
            target_branch="main",
            deployed_at=now,
            merged_at=now,
        )
        session.add(item)
        session.flush()
        session.add(
            Deployment(
                project_id=ids["project"],
                repository_id=ids["repo"],
                release_item_id=item.id,
                branch_name="release/2026.11",
                tag_name="v2026.11",
                commit_oid="b" * 40,
                subject="Login OAuth",
                deployed_at=now,
                actor_id=user.id,
            )
        )
        session.commit()

    for query in ("#12", "feature/login", "bbbbbbbb"):
        response = client.get("/search", params={"q": query, "lang": "zh-CN"})
        assert response.status_code == 200
        assert "1. 是否已进主干" in response.text
        assert "2. 是否已进发布分支" in response.text
        assert "3. 属于哪个发布计划" in response.text
        assert "4. 是否已上线" in response.text
        assert "11 月正式发布" in response.text
        assert "v2026.11" in response.text


def test_addition_2_ci_deployments_api_and_tag_rule_inference(app, client, admin_pages, user):
    ids = admin_pages
    token = "ci-secret-deploy-token-12345"
    assert (
        post_form(
            client,
            "/admin/settings/deployment-token",
            deployment_token=token,
            production_tag_pattern="",
        ).status_code
        == 303
    )

    with Session(app.state.engine) as session:
        plan = ReleasePlan(
            project_id=ids["project"],
            title="CI 自动上线计划",
            scheduled_date="2026-11-22",
            status="active",
            created_by_id=user.id,
        )
        session.add(plan)
        session.flush()
        item = ReleaseItem(
            plan_id=plan.id,
            repository_id=ids["repo"],
            branch_name="main",
            tag_name="v1.2.0",
            commit_oid="a" * 40,
            target_branch="main",
        )
        session.add(item)
        session.commit()
        item_id = item.id

    # Missing or wrong token is rejected.
    assert client.post("/api/deployments", json={"repository": "team/api", "commit_oid": "a" * 40}).status_code == 401
    assert (
        client.post(
            "/api/deployments",
            headers={"X-Deployment-Token": "wrong-token"},
            json={"repository": "team/api", "commit_oid": "a" * 40},
        ).status_code
        == 403
    )

    # Valid CI deployment call records deployment and marks matching ReleaseItem deployed.
    ok = client.post(
        "/api/deployments",
        headers={"Authorization": f"Bearer {token}"},
        json={
            "project": "product",
            "repository": "team/api",
            "commit_oid": "a" * 40,
            "tag": "v1.2.0",
            "branch": "main",
            "notes": "GitHub Actions deploy #99",
        },
    )
    assert ok.status_code == 201, ok.text
    data = ok.json()
    assert data["commit_oid"] == "a" * 40 and data["deduplicated"] is False

    with Session(app.state.engine) as session:
        assert session.get(ReleaseItem, item_id).deployed_at is not None
        session.add(
            GitTag(
                repository_id=ids["repo"],
                name="v1.3.0",
                object_oid="b" * 40,
                commit_oid="b" * 40,
                commit_time=utc_now() + timedelta(minutes=10),
                subject="Tag v1.3.0 release",
            )
        )
        session.commit()

    # Configure Tag rule inference v* on the repository.
    tag_resp = post_form(
        client,
        f"/projects/{ids['project']}/production/{ids['repo']}/tag-rule",
        tag_pattern="v*",
    )
    assert tag_resp.status_code == 303
    # A newer Tag must not override the deployment CI actually reported:
    # Tags are usually created before they ship.
    prod_html = client.get(f"/projects/{ids['project']}/production/{ids['repo']}?lang=zh-CN").text
    assert "Tag 规则 (v*)" not in prod_html
    with Session(app.state.engine) as session:
        current = current_production(session, ids["project"])[ids["repo"]]
        assert current.commit_oid == "a" * 40 and getattr(current, "source", None) != "tag_rule"


def test_addition_3_and_4_webhook_notifications_and_admin_status(app, client, admin_pages, user):
    ids = admin_pages
    delivered = []

    class DummyResponse:
        status_code = 200

    class DummyClient:
        def post(self, url, json=None, timeout=10.0):
            delivered.append((url, json))
            return DummyResponse()

    payload = webhook_payload("daily_digest", "hello")
    assert payload["msg_type"] == "text" and payload["text"] == "hello" and payload["content"]["text"] == "hello"

    with Session(app.state.engine) as session:
        session.add(AppSetting(key="webhook_url", value="https://hooks.example.com/notify"))
        repo = session.get(Repository, ids["repo"])
        repo.sync_error = "remote timeout"
        job = SyncJob(
            repository_id=ids["repo"],
            kind="sync",
            status="failed",
            attempts=3,
            generation=2,
            error="remote timeout",
        )
        session.add(job)
        plan = ReleasePlan(
            project_id=ids["project"],
            title="今日发布",
            scheduled_date=utc_now().date().isoformat(),
            status="active",
            timezone="UTC",
            created_by_id=user.id,
        )
        session.add(plan)
        session.flush()
        session.add(
            ReleaseItem(
                plan_id=plan.id,
                repository_id=ids["repo"],
                branch_name="main",
                commit_oid="a" * 40,
                target_branch="main",
            )
        )
        conn = session.get(PlatformConnection, ids["connection"])
        conn.auth_disabled = True
        conn.last_error = "401 Unauthorized"
        session.commit()

        record_worker_heartbeat(session)
        session.commit()
        sent = send_due_notifications(session, client=DummyClient(), force_daily=True)
        assert {item["kind"] for item in sent} == {"daily_digest", "release_reminder", "sync_failure"}
        assert len(delivered) == 3

    status_page = client.get("/admin/status?lang=zh-CN")
    assert status_page.status_code == 200
    assert "后台任务进程（Worker）" in status_page.text
    assert "正常" in status_page.text
    assert "401 Unauthorized" in status_page.text
    assert "remote timeout" in status_page.text
    assert "缓存目录磁盘空间" in status_page.text


def test_addition_5_and_6_gev_upgrade_license_ci_and_sidebar_language(client, pages):
    root = Path(__file__).resolve().parents[1]
    assert (root / "LICENSE").is_file()
    assert "MIT License" in (root / "LICENSE").read_text()
    ci = (root / ".github/workflows/ci.yml").read_text()
    assert "pytest -q" in ci and "check-docs.py" in ci and "GEV_E2E=1" in ci

    help_out = subprocess.run(["bash", str(root / "gev"), "help"], capture_output=True, text=True, check=True).stdout
    assert "upgrade [OPTIONS]" in help_out

    # Sidebar language switcher is available after login on regular pages.
    project_page = client.get(f"/projects/{pages['project']}?lang=zh-CN")
    assert 'class="language-picker"' in project_page.text


def test_review_regressions_search_tag_rules_ci_api_and_webhook_dedup(app, client, admin_pages, user):
    ids = admin_pages
    now = utc_now()
    old_oid = "1" * 40
    new_oid = "2" * 40
    tag_only_oid = "3" * 40

    with Session(app.state.engine) as session:
        # 1. Raw commit hash not on any branch HEAD or PR (previously NameError on `project` + 404 route).
        session.add(
            GitTag(
                repository_id=ids["repo"],
                name="v0.9.0",
                object_oid=tag_only_oid,
                commit_oid=tag_only_oid,
                commit_time=now - timedelta(days=2),
                subject="Historical release tag",
            )
        )
        # 2. Reused branch with an older merged & deployed PR, plus new unmerged commits at branch.head_oid.
        session.add(
            PullRequest(
                connection_id=ids["connection"],
                repository_id=ids["repo"],
                external_id="44",
                title="Old merged PR on reused branch",
                web_url="https://github.com/team/api/pull/44",
                state="merged",
                source_repository_id=ids["repo"],
                source_branch="feature/login",
                source_oid=old_oid,
                merge_oid=old_oid,
                target_repository_id=ids["repo"],
                target_branch="main",
                merged_at=now - timedelta(days=5),
            )
        )
        # Earliest plan shipped old_oid; newer plan is for main (new_oid) which is an ancestor descendant of old_oid.
        plan_old = ReleasePlan(
            project_id=ids["project"],
            title="旧发布计划",
            scheduled_date="2026-10-01",
            status="active",
            created_by_id=user.id,
        )
        plan_new = ReleasePlan(
            project_id=ids["project"],
            title="新发布计划",
            scheduled_date="2026-12-01",
            status="active",
            created_by_id=user.id,
        )
        session.add_all([plan_old, plan_new])
        session.flush()
        session.add(
            ReleaseItem(
                plan_id=plan_old.id,
                repository_id=ids["repo"],
                branch_name="main",
                tag_name="v1.0.0",
                commit_oid=old_oid,
                target_branch="main",
                deployed_at=now - timedelta(days=5),
                merged_at=now - timedelta(days=5),
            )
        )
        session.add(
            ReleaseItem(
                plan_id=plan_new.id,
                repository_id=ids["repo"],
                branch_name="main",
                tag_name="v2.0.0",
                commit_oid=new_oid,
                target_branch="main",
            )
        )
        session.add(
            Comparison(
                repository_id=ids["repo"],
                source_oid=old_oid,
                target_oid=new_oid,
                state="contained",
                ahead=0,
                behind=2,
                rule_version=1,
            )
        )
        session.add(
            Deployment(
                project_id=ids["project"],
                repository_id=ids["repo"],
                branch_name="main",
                tag_name="v1.0.0",
                commit_oid=old_oid,
                subject="Initial prod",
                deployed_at=now - timedelta(days=5),
                actor_id=user.id,
            )
        )
        session.commit()
        new_item_id = session.scalar(select(ReleaseItem.id).where(ReleaseItem.plan_id == plan_new.id))

    # Raw commit hash search must not 500 and must link to an existing project anchor.
    commit_search = client.get("/search", params={"q": tag_only_oid[:8], "lang": "zh-CN"})
    assert commit_search.status_code == 200
    assert tag_only_oid[:12] in commit_search.text
    assert f'/projects/{ids["project"]}#repository-{ids["repo"]}' in commit_search.text
    assert "/commits/" not in commit_search.text

    # Reused branch with newer head_oid must NOT be falsely marked as deployed or in main.
    branch_detail = client.get(f"/repositories/{ids['repo']}/branches/{ids['feature']}?lang=zh-CN")
    assert branch_detail.status_code == 200
    assert "还没上线" in branch_detail.text
    assert "已上线（v1.0.0）" not in branch_detail.text

    branch_search = client.get("/search", params={"q": "feature/login", "lang": "zh-CN"})
    assert branch_search.status_code == 200
    assert "尚未进主干" in branch_search.text
    assert "尚未上线" in branch_search.text

    # Older shipped PR/commit matches the earlier release plan that shipped it, not the newer future plan.
    pr_search = client.get("/search", params={"q": "PR 44", "lang": "zh-CN"})
    assert pr_search.status_code == 200
    assert "旧发布计划" in pr_search.text and "新发布计划" not in pr_search.text

    # CI API returns JSON on 400 even with Accept: */*, enforces pinned commit_oid, and supports token revocation.
    token = "ci-regression-token-987654"
    assert post_form(client, "/admin/settings/deployment-token", deployment_token=token).status_code == 303
    bad_ci = client.post(
        "/api/deployments",
        headers={"Authorization": f"Bearer {token}", "Accept": "*/*"},
        json={"repository": "team/api", "commit_oid": "not-an-oid"},
    )
    assert bad_ci.status_code == 400
    assert bad_ci.headers["content-type"].startswith("application/json")

    moved_tag = client.post(
        "/api/deployments",
        headers={"Authorization": f"Bearer {token}", "Accept": "*/*"},
        json={"project": "product", "repository": "team/api", "tag": "v2.0.0", "commit_oid": "9" * 40},
    )
    assert moved_tag.status_code == 201
    with Session(app.state.engine) as session:
        assert session.get(ReleaseItem, new_item_id).deployed_at is None
        latest_dep = session.scalar(select(Deployment).order_by(Deployment.id.desc()).limit(1))
        assert latest_dep.actor_id != user.id

    assert post_form(client, "/admin/settings/deployment-token", action="clear").status_code == 303
    assert client.post(
        "/api/deployments",
        headers={"Authorization": f"Bearer {token}"},
        json={"repository": "team/api", "commit_oid": "a" * 40},
    ).status_code == 403

    # With a Tag rule configured and a newer matching Tag, the recorded deployment stays current
    # and a manual update still succeeds without a stale-form 409.
    with Session(app.state.engine) as session:
        session.add(
            GitTag(
                repository_id=ids["repo"],
                name="v9.0.0",
                object_oid="a" * 40,
                commit_oid="a" * 40,
                commit_time=utc_now() + timedelta(minutes=5),
                subject="Inferred tag release",
            )
        )
        session.commit()
    assert post_form(client, f"/projects/{ids['project']}/production/{ids['repo']}/tag-rule", production_tag_pattern="v*").status_code == 303
    prod_en = client.get(f"/projects/{ids['project']}/production/{ids['repo']}?lang=en")
    assert prod_en.status_code == 200
    assert "Tag rule (v*)" not in prod_en.text
    with Session(app.state.engine) as session:
        latest_id = session.scalar(
            select(Deployment.id)
            .where(Deployment.project_id == ids["project"], Deployment.repository_id == ids["repo"])
            .order_by(Deployment.id.desc())
            .limit(1)
        )
    manual_override = post_form(
        client,
        f"/projects/{ids['project']}/production/{ids['repo']}",
        current_id=str(latest_id),
        branch="main",
        oid="a" * 40,
        notes="Manual override after tag inference",
    )
    assert manual_override.status_code == 303

    # Webhook sync failure deduplicates across repeated generations on the same day and resets after recovery.
    sent_payloads = []

    class DummyResp:
        status_code = 200

    class DummyHTTP:
        def post(self, url, json=None, timeout=10.0):
            sent_payloads.append(json)
            return DummyResp()

    with Session(app.state.engine) as session:
        session.merge(AppSetting(key="webhook_url", value="https://hooks.example.com/dedup"))
        repo = session.get(Repository, ids["repo"])
        job1 = SyncJob(repository_id=ids["repo"], kind="sync", status="failed", attempts=3, generation=10, error="err")
        job2 = SyncJob(repository_id=ids["repo"], kind="sync", status="failed", attempts=3, generation=11, error="err")
        session.add_all([job1, job2])
        session.commit()
        assert notify_sync_failure(session, repo, job1, now=now, client=DummyHTTP()) is not None
        assert notify_sync_failure(session, repo, job2, now=now, client=DummyHTTP()) is None
        session.add(SyncJob(repository_id=ids["repo"], kind="sync", status="succeeded", attempts=1, generation=12))
        session.commit()
        send_due_notifications(session, now=now, client=DummyHTTP())
        job3 = SyncJob(repository_id=ids["repo"], kind="sync", status="failed", attempts=3, generation=13, error="err")
        session.add(job3)
        session.commit()
        assert notify_sync_failure(session, repo, job3, now=now, client=DummyHTTP()) is not None
    assert sum(1 for item in sent_payloads if item["kind"] == "sync_failure") == 2

    # Generating a deployment token renders admin page whose language picker targets /admin (not POST-only route).
    gen_resp = post_form(client, "/admin/settings/deployment-token", action="generate")
    assert gen_resp.status_code == 200
    assert 'action="/admin" class="language-picker"' in gen_resp.text

    # Internal ci-deployment actor is hidden from /admin users list and cannot be edited.
    with Session(app.state.engine) as session:
        ci_user = session.scalar(select(User).where(User.username == "ci-deployment"))
        assert ci_user is not None
        ci_user_id = ci_user.id
    admin_home = client.get("/admin").text
    assert "ci-deployment" not in admin_home
    assert client.get(f"/admin/users/{ci_user_id}").status_code == 404


def test_review_round2_seed_after_heartbeat_closed_pr_search_and_gev_upgrade_help(app, client, pages, tmp_path):
    from app.config import Settings
    from app.db import make_engine
    from app.demo import create_demo
    from app.models import Base
    from app.scheduler import tick

    # 1. Worker startup heartbeat in app_settings must not block create_demo (./gev up && ./gev seed).
    demo_settings = Settings(
        production=False,
        database_url=f"sqlite:///{tmp_path}/seed_after_tick.db",
        cache_root=str(tmp_path / "git"),
        cookie_secure=False,
    )
    demo_engine = make_engine(demo_settings.database_url)
    Base.metadata.create_all(demo_engine)
    demo_engine.dispose()
    tick(settings=demo_settings)
    create_demo(demo_settings, admin_password="demo-admin-password-1", member_password="demo-member-password-1", repositories=1, branches=3)

    # 2. Closed/abandoned PRs must not inherit containment or release status from unrelated branch tips.
    ids = pages
    now = utc_now()
    abandoned_oid = "c" * 40
    abandoned_rel_oid = "d" * 40
    with Session(app.state.engine) as session:
        comp = session.scalar(
            select(Comparison).where(
                Comparison.repository_id == ids["repo"],
                Comparison.source_oid == "b" * 40,
                Comparison.target_oid == "a" * 40,
            )
        )
        comp.state = "contained"
        comp.ahead = 0
        comp.behind = 1
        session.add(Branch(repository_id=ids["repo"], name="release/2026.12", head_oid="e" * 40, commit_time=now))
        session.add_all([
            PullRequest(
                connection_id=ids["connection"],
                repository_id=ids["repo"],
                external_id="77",
                title="Abandoned feature PR",
                web_url="https://github.com/team/api/pull/77",
                state="closed",
                source_repository_id=ids["repo"],
                source_branch="feature/login",
                source_oid=abandoned_oid,
                target_repository_id=ids["repo"],
                target_branch="main",
            ),
            PullRequest(
                connection_id=ids["connection"],
                repository_id=ids["repo"],
                external_id="78",
                title="Abandoned release PR",
                web_url="https://github.com/team/api/pull/78",
                state="closed",
                source_repository_id=ids["repo"],
                source_branch="release/2026.12",
                source_oid=abandoned_rel_oid,
                target_repository_id=ids["repo"],
                target_branch="main",
            ),
        ])
        session.commit()

    closed_feat = client.get("/search", params={"q": "#77", "lang": "zh-CN"}).text
    assert "尚未进主干（main）" in closed_feat and "已进主干（main）" not in closed_feat
    closed_rel = client.get("/search", params={"q": "#78", "lang": "zh-CN"}).text
    assert "尚未进发布分支" in closed_rel and "已进发布分支（release/2026.12）" not in closed_rel

    # 3. `./gev upgrade --help` exits 0 without triggering backup/docker.
    root = Path(__file__).resolve().parents[1]
    out = subprocess.run(["bash", str(root / "gev"), "upgrade", "--help"], capture_output=True, text=True, check=True).stdout
    assert "upgrade [OPTIONS]" in out and "Step 1/4" not in out


def test_tag_rule_is_only_a_fallback_when_no_real_deployment_exists(app, client, admin_pages):
    ids = admin_pages
    tag_time = utc_now() - timedelta(days=1)
    with Session(app.state.engine) as session:
        session.add(GitTag(repository_id=ids["repo"], name="v2.0.0", object_oid="c" * 40, commit_oid="c" * 40,
                           commit_time=tag_time, subject="Tagged, maybe not shipped"))
        session.commit()
    assert post_form(client, f"/projects/{ids['project']}/production/{ids['repo']}/tag-rule", tag_pattern="v*").status_code == 303

    # No recorded, CI or GitLab deployment yet: the Tag rule fills the gap and is labelled as inferred.
    with Session(app.state.engine) as session:
        assert not session.scalar(select(Deployment.id).where(Deployment.repository_id == ids["repo"]))
        inferred = current_production(session, ids["project"])[ids["repo"]]
        assert inferred.source == "tag_rule" and inferred.commit_oid == "c" * 40 and inferred.id == 0
    assert "Tag rule (v*)" in client.get(f"/projects/{ids['project']}/production/{ids['repo']}?lang=en").text

    # An older real GitLab production deployment wins over a newer Tag.
    with Session(app.state.engine) as session:
        session.add(GitLabDeployment(repository_id=ids["repo"], external_id="77", environment_name="production",
                                     environment_tier="production", ref_name="v1.9.0", is_tag=True,
                                     commit_oid="d" * 40, deployed_at=tag_time - timedelta(days=3),
                                     fetched_at=utc_now()))
        session.commit()
        current = current_production(session, ids["project"])[ids["repo"]]
        assert current.source == "gitlab_environment" and current.commit_oid == "d" * 40
