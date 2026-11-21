"""Project drill-downs preserve their baseline and authorized return context."""

from html import unescape
from urllib.parse import parse_qs, urlsplit
import re

import pytest
from sqlalchemy.orm import Session

from app.git_service import FileChange, GitService, LogCommit
from app.models import Branch, BranchConfig, Comparison, PullRequest, Repository, utc_now
from test_pages import pages


@pytest.fixture
def snapshot(client, app, pages, monkeypatch):
    def history(self, heads, limit=100):
        return [LogCommit(heads[0], "<script>author</script>", utc_now(), "Full <img src=x> subject", ())]

    monkeypatch.setattr(GitService, "history", history)
    monkeypatch.setattr(GitService, "changed_files", lambda self, entry: [FileChange("<file>.txt", "A")])
    with Session(app.state.engine) as session:
        release = Branch(repository_id=pages["repo"], name="release/1", head_oid="d" * 40)
        session.add(release)
        session.flush()
        session.add_all([
            BranchConfig(branch_id=pages["feature"], manual_targets=[release.id]),
            Comparison(repository_id=pages["repo"], source_oid="b" * 40, target_oid=release.head_oid,
                       state="contained", ahead=0, behind=1),
        ])
        session.commit()
        return dict(pages, release=release.id)


@pytest.mark.parametrize("suffix", ["/log", "/branches/{feature}"])
def test_drilldown_uses_project_baseline_without_rewriting_plan(client, snapshot, suffix):
    response = client.get(f"/repositories/{snapshot['repo']}" + suffix.format(**snapshot), params={
        "branch_id": snapshot["feature"], "target_id": snapshot["main"], "detail": "branch",
    })
    assert response.status_code == 200
    assert 'state-diverged' in response.text and "release/1" in response.text
    assert "本次选择的比较对象" in response.text
    assert 'state-contained' not in response.text or suffix.startswith("/branches/{")


@pytest.mark.parametrize("suffix", ["", "/log", "/branches/{feature}"])
def test_project_return_and_baseline_survive_navigation(client, snapshot, suffix):
    return_to = f"/projects/{snapshot['project']}?q=login&role=feature#repository-{snapshot['repo']}"
    response = client.get(f"/repositories/{snapshot['repo']}" + suffix.format(**snapshot), params={
        "return_to": return_to, "target_id": snapshot["main"], "branch_id": snapshot["feature"], "detail": "branch",
    })
    assert response.status_code == 200
    if suffix == "":
        # /repositories/{id} redirects directly to the project table row.
        assert f'id="repository-{snapshot["repo"]}"' in response.text
        return
    assert f'href="{return_to.replace("&", "&amp;")}"' in response.text
    assert "返回项目" in response.text
    if suffix == "/log":
        links = [unescape(value) for value in re.findall(r'href="([^"]+)"', response.text)]
        context_links = [link for link in links if "detail=" in link or f"/branches/{snapshot['feature']}?" in link]
        assert context_links
        for link in context_links:
            params = parse_qs(urlsplit(link).query)
            assert params["target_id"] == [str(snapshot["main"])]
            assert params["return_to"] == [return_to]


@pytest.mark.parametrize("unsafe", ["https://evil.example/projects/1", "//evil.example", "/projects/{private}",
                                    "/projects/{project}/edit", "/projects/{project}?q=x\n", "/projects/{project}#%0d", "/projects/0"])
def test_unsafe_or_unrelated_project_return_is_discarded(client, snapshot, unsafe):
    response = client.get(f"/repositories/{snapshot['repo']}/branches/{snapshot['feature']}", params={"return_to": unsafe.format(**snapshot)})
    assert response.status_code == 200
    assert 'class="project-return"' not in response.text
    assert "return_to=" not in response.text


@pytest.mark.parametrize("suffix", ["/log", "/branches/{feature}"])
def test_foreign_and_deleted_baselines_are_rejected(client, app, snapshot, suffix):
    with Session(app.state.engine) as session:
        foreign = Repository(connection_id=snapshot["connection"], external_id="foreign", name="foreign",
                             full_name="foreign", web_url="https://example.com/foreign", clone_url="https://example.com/foreign.git")
        session.add(foreign)
        session.flush()
        target = Branch(repository_id=foreign.id, name="main", head_oid="c" * 40)
        session.add(target)
        session.get(Branch, snapshot["release"]).deleted = True
        session.commit()
        foreign_id = target.id
    path = f"/repositories/{snapshot['repo']}" + suffix.format(**snapshot)
    for target, expected in ((foreign_id, 404), (snapshot["release"], 400), ("invalid", 404)):
        assert client.get(path, params={"branch_id": snapshot["feature"], "target_id": target}).status_code == expected


@pytest.mark.parametrize("suffix", ["/log", "/branches/{feature}"])
def test_same_oid_is_identical_without_comparison_row(client, app, snapshot, suffix):
    with Session(app.state.engine) as session:
        session.get(Branch, snapshot["feature"]).head_oid = "a" * 40
        session.commit()
    response = client.get(f"/repositories/{snapshot['repo']}" + suffix.format(**snapshot), params={
        "branch_id": snapshot["feature"], "target_id": snapshot["main"], "detail": "branch",
    })
    assert response.status_code == 200
    assert 'state-identical' in response.text
    assert re.search(r'<strong>0</strong>', response.text)
    with Session(app.state.engine) as session:
        assert session.query(Comparison).count() == 2


def test_project_query_fields_are_bounded_and_preserved(client, pages):
    response = client.get(f"/projects/{pages['project']}", params={"q": "a" * 300, "role": "feature"})
    assert ('value="' + "a" * 200 + '"') in response.text
    assert "a" * 201 not in response.text


@pytest.fixture
def platform_snapshot(app, snapshot):
    with Session(app.state.engine) as session:
        pr = PullRequest(
            connection_id=snapshot["connection"], repository_id=snapshot["repo"],
            external_id="navigation", title="Feature navigation", state="open",
            web_url="https://github.com/team/api/pull/1",
            source_repository_id=snapshot["repo"], source_branch="feature/login",
            target_repository_id=snapshot["repo"], target_branch="main",
        )
        session.add(pr)
        session.commit()
        return dict(snapshot, pr=pr.id)


@pytest.mark.parametrize("suffix", ["/log", "/pull-requests"])
def test_platform_evidence_round_trip_preserves_project_and_baseline(client, platform_snapshot, suffix):
    snapshot = platform_snapshot
    client.cookies.clear()
    root = f"/repositories/{snapshot['repo']}"
    return_to = f"/projects/{snapshot['project']}?q=login#repository-{snapshot['repo']}"
    response = client.get(root + suffix, params={
        "branch_id": snapshot["feature"], "target_id": snapshot["main"],
        "return_to": return_to, "detail": "branch",
    })

    def links(response):
        assert response.status_code == 200
        return [unescape(value) for value in re.findall(r'href="([^"]+)"', response.text)]

    def assert_context(link):
        query = parse_qs(urlsplit(link).query)
        assert query.get("return_to") == [return_to]
        assert query.get("target_id") == [str(snapshot["main"])]

    assert return_to in links(response)
    detail_link = next(link for link in links(response) if urlsplit(link).path == root + f"/pull-requests/{snapshot['pr']}")
    assert_context(detail_link)
    detail = client.get(detail_link)
    assert return_to in links(detail)
    repository_link = next(link for link in links(detail) if urlsplit(link).path == root)
    assert_context(repository_link)
    if suffix == "/pull-requests":
        assert_context(next(link for link in links(response) if urlsplit(link).path == root))


@pytest.mark.parametrize("suffix", ["/pull-requests", "/pull-requests/{pr}"])
@pytest.mark.parametrize("unsafe", ["https://evil.example/projects/1", "/projects/{private}", "/projects/{project}#%0d"])
def test_platform_evidence_discards_unsafe_project_return(client, platform_snapshot, suffix, unsafe):
    response = client.get(f"/repositories/{platform_snapshot['repo']}" + suffix.format(**platform_snapshot), params={
        "return_to": unsafe.format(**platform_snapshot),
    })
    assert response.status_code == 200
    assert 'class="project-return"' not in response.text
    assert "return_to=" not in response.text
