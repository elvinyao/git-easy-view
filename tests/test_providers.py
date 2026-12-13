from datetime import datetime, timezone
from importlib import import_module
import traceback

import httpx
import pytest

from app.models import PlatformConnection


def provider(kind, base_url, handler, token="secret", **connection_kwargs):
    module = import_module("app.providers")
    connection = PlatformConnection(name="test", kind=kind, base_url=base_url, **connection_kwargs)
    client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)
    return module.get_provider(connection, token, client=client)


def gl_repo(id=1, name="team/sub/repo", host="gitlab.com", prefix=""):
    return {
        "id": id,
        "path_with_namespace": name,
        "web_url": f"https://{host}{prefix}/{name}",
        "http_url_to_repo": f"https://{host}{prefix}/{name}.git",
        "default_branch": "main",
    }


def test_unsupported_provider_kinds_are_rejected():
    errors = import_module("app.providers.base")
    for kind, base_url in (("github", "https://github.com"), ("local", "/data/local-git"), ("bitbucket", "https://bitbucket.org")):
        with pytest.raises(errors.ProviderError):
            provider(kind, base_url, lambda req: httpx.Response(200, json=[]))


def test_gitlab_subgroup_lookup_pages_and_mr_scope():
    seen = []

    def respond(req):
        seen.append((req.url.path, dict(req.url.params)))
        if req.url.path == "/api/v4/projects" and req.url.params.get("page") != "2":
            return httpx.Response(200, headers={"X-Next-Page": "2"}, json=[gl_repo()])
        if req.url.path == "/api/v4/projects" and req.url.params.get("page") == "2":
            return httpx.Response(200, json=[gl_repo(2, "team/sub/other")])
        if req.url.raw_path.split(b"?")[0] == b"/api/v4/projects/team%2Fsub%2Frepo":
            return httpx.Response(200, json=gl_repo())
        if req.url.path == "/api/v4/projects/1/merge_requests":
            state = req.url.params.get("state")
            if state == "opened":
                return httpx.Response(200, json=[{
                    "id": 301, "iid": 4, "title": "fork",
                    "web_url": "https://gitlab.com/team/sub/repo/-/merge_requests/4",
                    "state": "opened", "source_project_id": 8, "target_project_id": 1,
                    "source_branch": "topic", "target_branch": "main", "sha": "abc",
                    "draft": True, "has_conflicts": True, "detailed_merge_status": "conflict",
                    "author": {"username": "alice"}, "reviewers": [{"username": "bob"}],
                    "updated_at": "2020-01-01T00:00:00Z",
                }])
            if state == "locked":
                return httpx.Response(200, json=[])
            return httpx.Response(200, json=[{
                "id": 302, "iid": 5, "title": "merged",
                "web_url": "https://gitlab.com/team/sub/repo/-/merge_requests/5",
                "state": "merged", "source_project_id": None, "target_project_id": 1,
                "source_branch": "gone", "target_branch": "main", "merge_commit_sha": "merge",
                "updated_at": "2025-01-01T00:00:00Z", "merged_at": "2025-01-01T00:00:00Z",
            }])
        if req.url.path == "/api/v4/projects/1/merge_requests/4/approvals":
            return httpx.Response(200, json={"approved": False, "approvals_left": 1, "approvals_required": 2, "approved_by": [{"user": {"username": "bob"}}]})
        raise AssertionError(req.url)

    p = provider("gitlab", "https://gitlab.com/", respond)
    assert [r.external_id for r in p.repositories()] == ["1", "2"]
    assert p.repository("team/sub/repo").external_id == "1"
    prs = p.pull_requests("1", datetime(2024, 1, 1, tzinfo=timezone.utc))
    assert [pr.external_id for pr in prs] == ["301", "302"]
    assert prs[0].iid == 4 and prs[0].draft is True and prs[0].has_conflicts is True
    assert prs[0].detailed_merge_status == "conflict" and prs[0].author_username == "alice"
    assert prs[0].reviewers == ("bob",) and prs[0].approved is False and prs[0].approvals_count == 1 and prs[0].approvals_required == 2
    assert prs[0].source_repo_id == "8" and prs[0].source_oid == "abc"
    assert prs[1].iid == 5 and prs[1].source_repo_id is None and prs[1].merge_oid == "merge"
    assert any(q.get("state") == "opened" and "updated_after" not in q for _, q in seen)
    assert any(q.get("updated_after") for _, q in seen)


def test_gitlab_subpath_prefix_and_private_token_header():
    seen = []

    def respond(req):
        seen.append((str(req.url), req.headers.get("private-token")))
        return httpx.Response(200, json=gl_repo(host="git.example", prefix="/corp"))

    p = provider("gitlab", "https://git.example/corp/", respond)
    repo = p.repository("1")
    assert repo.external_id == "1"
    assert seen == [("https://git.example/corp/api/v4/projects/1", "secret")]


def test_interrupted_pagination_and_bad_shapes_fail():
    errors = import_module("app.providers.base")
    for mode in ("next_fails", "malformed"):
        def respond(req):
            if mode == "malformed":
                return httpx.Response(200, json=[{"name": "identity missing"}])
            if req.url.params.get("page") == "2":
                return httpx.Response(503, text="secret response")
            return httpx.Response(200, headers={"X-Next-Page": "2"}, json=[gl_repo()])
        with pytest.raises(errors.ProviderError) as exc:
            provider("gitlab", "https://gitlab.com", respond).repositories()
        assert "secret response" not in str(exc.value)


def test_auth_rate_limit_and_redirect_are_typed_and_do_not_leak_token():
    errors = import_module("app.providers.base")
    for status, headers, error_type in (
        (401, {}, errors.AuthenticationError),
        (429, {"Retry-After": "12"}, errors.RateLimitError),
        (302, {"Location": "https://evil.example/steal"}, errors.ProviderError),
    ):
        seen = []
        def respond(req):
            seen.append(str(req.url))
            return httpx.Response(status, headers=headers, text="secret")
        with pytest.raises(error_type) as exc:
            provider("gitlab", "https://gitlab.com", respond).repositories()
        assert len(seen) == 1
        assert "secret" not in str(exc.value)
        if status == 429:
            assert exc.value.retry_after == 12


def test_cross_origin_and_path_escape_links_are_rejected():
    errors = import_module("app.providers.base")
    for url in (
        "https://evil.example/steal",
        "//evil.example/steal",
        "https://gitlab.com/api/v4/evil",
        "https://user:pass@gitlab.com/api/v4/projects?page=2",
    ):
        seen = []
        def respond(req):
            seen.append(req.url.host)
            return httpx.Response(200, headers={"Link": f'<{url}>; rel="next"'}, json=[gl_repo()])
        with pytest.raises(errors.ProviderError):
            provider("gitlab", "https://gitlab.com", respond).repositories()
        assert seen == ["gitlab.com"]


def test_repository_urls_must_match_configured_web_instance():
    errors = import_module("app.providers.base")
    for bad in (
        dict(gl_repo(), http_url_to_repo="https://evil.example/team/sub/repo.git"),
        dict(gl_repo(), web_url="https://evil.example/team/sub/repo"),
    ):
        with pytest.raises(errors.ProviderError):
            provider("gitlab", "https://gitlab.com", lambda req: httpx.Response(200, json=[bad])).repositories()


def test_https_required_and_page_limit_fails_explicitly():
    errors = import_module("app.providers.base")
    with pytest.raises(errors.ProviderError):
        provider("gitlab", "http://gitlab.com", lambda req: httpx.Response(200, json=[]))
    def respond(req):
        return httpx.Response(200, headers={"X-Next-Page": str(int(req.url.params.get("page", "1")) + 1)}, json=[gl_repo()])
    p = provider("gitlab", "https://gitlab.com", respond)
    p.max_pages = 2
    with pytest.raises(errors.ProviderError, match="page limit"):
        p.repositories()


def test_gitlab_inconsistent_page_headers_fail_instead_of_publishing_partial_list():
    errors = import_module("app.providers.base")
    def respond(req):
        return httpx.Response(200, headers={"X-Page": "1", "X-Total-Pages": "3", "X-Next-Page": ""}, json=[gl_repo()])
    with pytest.raises(errors.ProviderError, match="pagination"):
        provider("gitlab", "https://gitlab.com", respond).repositories()


def test_check_uses_identity_endpoint_without_version_dependency():
    seen = []
    def respond(req):
        seen.append(req.url.path)
        if req.url.path.endswith("/version"):
            return httpx.Response(404, json={"message": "unsupported"})
        return httpx.Response(200, json={"id": 77, "username": "alice"})
    result = provider("gitlab", "https://gitlab.example/corp", respond).check()
    assert result["external_user_id"] == "77"
    assert result["version"] is None
    assert seen == ["/corp/api/v4/user", "/corp/api/v4/version"]


def test_company_ca_bundle_is_passed_to_http_client(monkeypatch):
    created = []
    original = httpx.Client
    def capture(*args, **kwargs):
        created.append(kwargs)
        return original(transport=httpx.MockTransport(lambda req: httpx.Response(200, json=[])), **kwargs)
    monkeypatch.setattr(httpx, "Client", capture)
    connection = PlatformConnection(name="corp", kind="gitlab", base_url="https://gitlab.example", ca_bundle_path="/company/roots.pem")
    import_module("app.providers").get_provider(connection, "secret")
    assert created[0]["verify"] == "/company/roots.pem"
    assert created[0]["timeout"] > 0


def test_repository_detail_rejects_mismatched_identity():
    errors = import_module("app.providers.base")
    with pytest.raises(errors.ProviderError):
        provider("gitlab", "https://gitlab.com", lambda req: httpx.Response(200, json=gl_repo(2, "team/other"))).repository("1")


def test_secondary_rate_limit_and_replacement_token():
    errors = import_module("app.providers.base")
    seen = []
    def respond(req):
        seen.append(req.headers.get("private-token"))
        return httpx.Response(403, headers={"Retry-After": "30"}, text="hidden")
    with pytest.raises(errors.RateLimitError) as exc:
        provider("gitlab", "https://gitlab.com", respond, auth_disabled=True).check()
    assert exc.value.retry_after == 30
    assert seen == ["secret"]


def test_gitlab_locked_merge_request_is_not_claimed_closed_or_merged():
    def respond(req):
        if req.url.params.get("state") != "locked":
            return httpx.Response(200, json=[])
        return httpx.Response(200, json=[{"id": 77, "iid": 1, "title": "locked", "web_url": "https://gitlab.com/team/repo/-/merge_requests/1", "state": "locked", "source_project_id": 2, "target_project_id": 1, "updated_at": "2020-01-01T00:00:00Z"}])
    prs = provider("gitlab", "https://gitlab.com", respond).pull_requests("1", datetime(2024, 1, 1, tzinfo=timezone.utc), include_approvals=False)
    assert len(prs) == 1
    assert prs[0].state == "open" and prs[0].merge_oid is None and prs[0].iid == 1


def test_provider_owns_only_its_created_client():
    provided = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, json=[])))
    p = import_module("app.providers").get_provider(PlatformConnection(name="test", kind="gitlab", base_url="https://gitlab.com"), "secret", provided)
    p.close()
    assert not provided.is_closed
    provided.close()


def test_full_page_without_pagination_headers_fetches_next_page():
    seen = []
    def respond(req):
        seen.append(req.url.params.get("page"))
        if req.url.params.get("page") == "2":
            return httpx.Response(200, json=[gl_repo(101, "team/next")])
        items = [gl_repo(i, f"team/repo{i}") for i in range(1, 101)]
        return httpx.Response(200, json=items)
    assert len(provider("gitlab", "https://gitlab.com", respond).repositories()) == 101
    assert seen == [None, "2"]


def test_check_reports_available_version_without_requiring_it():
    def gitlab(req):
        if req.url.path.endswith("/version"):
            return httpx.Response(200, json={"version": "17.8.0", "revision": "abc"})
        return httpx.Response(200, json={"id": 1})
    result = provider("gitlab", "https://gitlab.example", gitlab).check()
    assert result["version"] == "17.8.0"
    assert result["capabilities"]["webhooks"] is True

    def gitlab_no_version(req):
        if req.url.path.endswith("/version"):
            return httpx.Response(403, json={"message": "forbidden"})
        return httpx.Response(200, json={"id": 1})
    assert provider("gitlab", "https://gitlab.example", gitlab_no_version).check()["version"] is None


def test_encoded_path_traversal_is_rejected_for_remote_urls():
    errors = import_module("app.providers.base")
    for path in ("/corp/%2e%2e/outside.git", "/corp/%252e%252e/outside.git"):
        with pytest.raises(errors.ProviderError):
            errors.validate_remote_url("https://git.example" + path, "https://git.example/corp")
    assert errors.validate_remote_url("https://git.example/corp/group%2Fsub/repo.git", "https://git.example/corp")


def test_gitlab_squash_commit_is_merge_evidence_only_after_merge():
    def respond(req):
        if req.url.path.endswith("/approvals"):
            return httpx.Response(403, json={"message": "forbidden"})
        state = req.url.params.get("state")
        if state == "opened":
            return httpx.Response(200, json=[{"id": 81, "iid": 81, "title": "still open", "web_url": "https://gitlab.com/team/repo/-/merge_requests/81", "state": "opened", "sha": "source", "merge_commit_sha": "preview", "squash_commit_sha": "preview-squash"}])
        if state == "locked":
            return httpx.Response(200, json=[])
        return httpx.Response(200, json=[{"id": 82, "iid": 82, "title": "squashed", "web_url": "https://gitlab.com/team/repo/-/merge_requests/82", "state": "merged", "sha": "source", "merge_commit_sha": None, "squash_commit_sha": "squash-result"}])
    prs = provider("gitlab", "https://gitlab.com", respond).pull_requests("1", None)
    assert [(pr.external_id, pr.merge_oid) for pr in prs] == [("81", None), ("82", "squash-result")]


def test_gitlab_explicit_default_port_is_same_api_origin():
    seen = []
    def respond(req):
        seen.append(str(req.url))
        if req.url.params.get("page") == "2":
            return httpx.Response(200, json=[gl_repo(2, "team/second")])
        return httpx.Response(200, headers={"Link": '<https://gitlab.com:443/api/v4/projects?page=2>; rel="next"'}, json=[gl_repo()])
    assert [repo.external_id for repo in provider("gitlab", "https://gitlab.com", respond).repositories()] == ["1", "2"]
    assert len(seen) == 2


def test_gitlab_nondefault_port_in_pagination_is_rejected():
    errors = import_module("app.providers.base")
    seen = []
    def respond(req):
        seen.append(str(req.url))
        return httpx.Response(200, headers={"Link": '<https://gitlab.com:444/api/v4/projects?page=2>; rel="next"'}, json=[gl_repo()])
    with pytest.raises(errors.ProviderError):
        provider("gitlab", "https://gitlab.com", respond).repositories()
    assert len(seen) == 1


def test_provider_errors_never_show_credential_in_formatted_traceback():
    errors = import_module("app.providers.base")
    token = "fixture-secret\nline"
    with pytest.raises(errors.ProviderError) as invalid:
        provider("gitlab", "https://gitlab.com", lambda req: httpx.Response(200, json=[]), token=token)
    assert "fixture-secret" not in "".join(traceback.format_exception(invalid.value))

    token = "fixture-secret"
    def fail(req):
        raise httpx.LocalProtocolError(f"PRIVATE-TOKEN: {token}")
    with pytest.raises(errors.ProviderError) as request_error:
        provider("gitlab", "https://gitlab.com", fail, token=token).repositories()
    assert token not in "".join(traceback.format_exception(request_error.value))
