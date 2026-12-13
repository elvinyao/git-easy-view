"""Opt in: GEV_E2E=1 in the Docker browser service."""
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import time

import httpx
import pytest

pytestmark = pytest.mark.skipif(os.environ.get("GEV_E2E") != "1", reason="requires Docker Chromium")


@pytest.fixture(scope="module")
def browser():
    from playwright.sync_api import sync_playwright
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        yield browser
        browser.close()


@pytest.fixture(scope="module")
def fixture_url(tmp_path_factory, request):
    from app.config import Settings
    from app.db import make_engine
    from app.demo import create_demo
    from app.models import Base
    root = tmp_path_factory.mktemp("browser")
    settings = Settings(production=False, database_url=f"sqlite:///{root}/e2e.db", cache_root=str(root / "git"), cookie_secure=False)
    engine = make_engine(settings.database_url)
    Base.metadata.create_all(engine)
    engine.dispose()
    fixture_size = getattr(request, "param", {})
    create_demo(settings, admin_password="browser-admin-password", member_password="browser-member-password",
                repositories=fixture_size.get("repositories", 12), branches=fixture_size.get("branches", 55))
    from sqlalchemy import select
    from sqlalchemy.orm import Session
    from app.models import Branch, GitTag
    with Session(engine) as session:
        for branch in session.scalars(select(Branch).where(Branch.name == "release/2026.09")):
            session.add(GitTag(repository_id=branch.repository_id, name="v2026.09", object_oid=branch.head_oid,
                               commit_oid=branch.head_oid, commit_time=branch.commit_time, subject="Browser release fixture"))
        session.commit()
    engine.dispose()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    env = dict(os.environ, GEV_DATABASE_URL=settings.database_url, GEV_CACHE_ROOT=settings.cache_root,
               GEV_PRODUCTION="false", GEV_COOKIE_SECURE="false")
    process = subprocess.Popen([sys.executable, "-m", "uvicorn", "tests.e2e_server:application", "--factory", "--host", "127.0.0.1", "--port", str(port)], env=env, stdout=subprocess.DEVNULL)
    url = f"http://127.0.0.1:{port}"
    try:
        for _ in range(100):
            try:
                if httpx.get(url + "/login").status_code == 200: break
            except httpx.ConnectError: pass
            time.sleep(.1)
        else: raise AssertionError("Fixture server failed to start")
        yield url
    finally:
        process.terminate()
        process.wait(timeout=10)


def login(page, url, username, password):
    page.goto(url + "/login")
    page.locator('[name="username"]').fill(username)
    page.locator('[name="password"]').fill(password)
    page.locator('form[method="post"][action="/login"] button[type="submit"]').click()
    page.wait_for_url(url + "/")


def shot(page, name):
    root = Path("runtime/screenshots")
    root.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(root / f"{name}.png"), full_page=True)
    page.screenshot(path=str(root / f"{name}-viewport.png"), full_page=False)


def test_compose_public_demo_screenshots(browser):
    access = json.loads(Path("runtime/demo-access.json").read_text())
    page = browser.new_page(viewport={"width": 1440, "height": 1000}, locale="zh-CN")
    assert page.goto("http://web:8000/").status == 200
    assert "匿名访问" in page.locator(".sidebar-footer").inner_text()
    assert page.locator('.sidebar a[href="/admin"]').count() == 0
    shot(page, "01-public-projects")
    page.goto("http://web:8000/projects/1")
    page.locator('[data-overview-repository]').first.wait_for()
    assert page.locator("[data-summary-branch-id]").count() == 165
    shot(page, "project-branches-public-zh-CN")
    page.locator('.repository-branches > summary').first.click()
    page.locator('[data-branch-id]').first.wait_for()
    shot(page, "02-project-expanded")
    page.goto("http://web:8000/projects/1?q=login")
    page.locator('a').filter(has_text="feature/login").first.click()
    shot(page, "03-branch-evidence")
    assert page.goto("http://web:8000/projects/2").status == 200
    shot(page, "04-public-empty-project")
    page.close()
    page = browser.new_page(viewport={"width": 1440, "height": 1000}, locale="zh-CN")
    login(page, "http://web:8000", **access["admin"])
    page.goto("http://web:8000/admin")
    shot(page, "05-admin")
    page.goto("http://web:8000/repositories/1?lang=ja")
    assert page.locator("h1").is_visible()
    shot(page, "repository-detail-live-ja")
    page.close()


def test_browser_permissions_filters_url_and_forms(browser, fixture_url):
    from playwright.sync_api import expect
    page = browser.new_page(viewport={"width": 1440, "height": 1000}, locale="zh-CN")
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    login(page, fixture_url, "demo-member", "browser-member-password")
    expect(page.locator("body")).to_contain_text("管理员专属项目")
    assert page.goto(fixture_url + "/projects/2").status == 200
    assert page.goto(fixture_url + "/admin").status == 403
    page.goto(fixture_url + "/projects/1")
    page.locator('.repository-branches > summary').first.click()
    expect(page.locator('[data-overview-repository="1"] [data-branch-id]')).to_have_count(55)
    page.locator('.filters [name="q"]').fill("login")
    page.get_by_role("button", name="应用筛选").click()
    expect(page.locator('[data-overview-repository="1"]')).to_contain_text("feature/login")
    page.reload()
    expect(page.locator('[data-overview-repository="1"]')).to_contain_text("feature/login")
    page.locator('a').filter(has_text="feature/login").first.click()
    expect(page.locator(".branch-conclusion")).to_contain_text("feature/login")
    expect(page.locator("body")).to_contain_text("示例 MR")
    page.locator(".branch-evidence > summary").click()
    expect(page.locator(".branch-evidence")).to_contain_text("来源证据")
    shot(page, "06-fixture-branch")
    page.close()
    page = browser.new_page(viewport={"width": 1440, "height": 1000}, locale="zh-CN")
    login(page, fixture_url, "demo-admin", "browser-admin-password")
    page.goto(fixture_url + "/admin")
    form = page.locator('form[action="/admin/projects"]')
    form.locator('[name="name"]').fill("浏览器导入验收")
    form.locator('[name="slug"]').fill("browser-import")
    form.get_by_role("button").click()
    page.goto(fixture_url + "/admin/connections/new")
    page.locator('[name="name"]').fill("EXAMPLE fixture import")
    page.locator('[name="base_url"]').fill("https://example.invalid")
    page.get_by_role("button", name="保存连接").click()
    page.get_by_role("button", name="检查身份与 GitLab 连接").click()
    page.get_by_role("link", name="选择仓库并导入 →").click()
    expect(page.locator('[name="external_ids"]')).to_have_count(50)
    page.locator('[name="external_ids"][value="20"]').check()
    page.locator('select[name="project_id"]').select_option(label="浏览器导入验收")
    shot(page, "07-fixture-import")
    page.get_by_role("button", name="导入选中仓库").click()
    expect(page.locator("body")).to_contain_text("repository-020")
    page.goto(fixture_url + "/admin/repositories/1")
    page.locator(".release-advanced > summary").first.click()
    page.locator('[name="sync_interval_seconds"]').fill("600")
    page.get_by_role("button", name="保存并安排分析").click()
    expect(page.locator('[name="sync_interval_seconds"]')).to_have_value("600")
    shot(page, "08-fixture-config")
    assert not errors
    page.close()


@pytest.mark.parametrize("locale,headline", [
    ("zh-CN", "仓库与分支"), ("ja", "リポジトリとブランチ"), ("en", "Repositories & Branches"),
])
def test_project_overview_twelve_repositories_and_mobile(browser, fixture_url, locale, headline):
    from playwright.sync_api import expect

    page = browser.new_page(viewport={"width": 1440, "height": 1200})
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.goto(fixture_url + f"/projects/1?lang={locale}")
    expect(page.get_by_role("heading", name=headline, exact=True)).to_be_visible()
    expect(page.locator("[data-overview-repository]")).to_have_count(12)
    expect(page.locator("[data-repository-summary]")).to_have_count(12)
    expect(page.locator("[data-summary-branch-id]")).to_have_count(12 * 55)
    page.locator('.repository-branches > summary').first.click()
    expect(page.locator('.repository-branches[open]')).to_have_count(1)
    shot(page, f"project-overview-{locale}-12-repositories")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    for width in (720, 1024):
        page.set_viewport_size({"width": width, "height": 1200})
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"), width
    page.set_viewport_size({"width": 390, "height": 844})
    expect(page.locator("[data-repository-summary]").first).to_be_visible()
    expect(page.locator(".mobile-login")).to_be_visible()
    shot(page, f"project-overview-{locale}-mobile")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    assert not errors
    page.close()


@pytest.mark.parametrize(
    "locale,overview,retry,pending",
    [
        ("zh-CN", "项目概览", "重试", "请求已保存，等待队列恢复。"),
        ("ja", "プロジェクト一覧", "再試行", "リクエストを保存しました。キューの復旧を待っています。"),
        ("en", "Project overview", "Retry", "Request saved. Waiting for the queue to recover."),
    ],
)
def test_login_language_persists_for_pages_fragments_notifications_and_mobile(browser, fixture_url, locale, overview, retry, pending):
    from playwright.sync_api import expect

    page = browser.new_page(locale="zh-CN", viewport={"width": 1440, "height": 1000})
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.goto(fixture_url + "/login")
    page.set_viewport_size({"width": 390, "height": 844})
    picker = page.locator(".language-picker").first
    expect(picker).to_be_visible()
    picker.locator("select").select_option(locale)
    picker.locator("button").click()
    expect(page.locator("html")).to_have_attribute("lang", locale)
    expect(picker.locator("select")).to_have_value(locale)
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    shot(page, f"login-language-{locale}-mobile")
    page.locator(".login-browse").click()
    expect(page.locator("html")).to_have_attribute("lang", locale)
    expect(page.locator(".mobile-login")).to_be_visible()
    page.locator(".mobile-login").click()
    expect(page.locator("html")).to_have_attribute("lang", locale)
    expect(picker).to_be_visible()
    page.set_viewport_size({"width": 1440, "height": 1000})
    login(page, fixture_url, "demo-member", "browser-member-password")
    expect(page.get_by_role("heading", name=overview, exact=True)).to_be_visible()
    expect(page.locator(".language-picker")).to_have_count(1)

    page.goto(fixture_url + "/projects/1?q=login")
    expect(page.locator('[data-overview-repository="1"]')).to_contain_text("feature/login")
    page.reload()
    expect(page.locator("html")).to_have_attribute("lang", locale)
    expect(page.locator(".language-picker")).to_have_count(1)
    page.locator('a').filter(has_text="feature/login").first.click()
    branch_url = page.url
    page.route("**/jobs/*", lambda route: route.fulfill(
        json={"status": "queued", "queue_pending": True},
    ))
    page.goto(branch_url + ("&" if "?" in branch_url else "?") + "job_id=123")
    expect(page.locator(".job-status")).to_have_text(pending)
    shot(page, f"i18n-{locale}-branch")
    page.set_viewport_size({"width": 390, "height": 844})
    expect(page.locator("html")).to_have_attribute("lang", locale)
    shot(page, f"i18n-{locale}-mobile")
    assert not errors
    page.close()
