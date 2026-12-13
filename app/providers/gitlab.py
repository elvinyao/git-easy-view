from collections.abc import Iterator
from datetime import datetime, timezone
from urllib.parse import quote, urlsplit

from app.git_service import OID
from .base import (
    EnvironmentDeployment,
    PR,
    Pipeline,
    Provider,
    ProviderError,
    Repo,
    identity,
    is_production_environment,
    optional_identity,
    optional_int,
    optional_string,
    required_string,
    timestamp,
    validate_remote_url,
)

MAX_APPROVAL_LOOKUPS = 30
MAX_PRODUCTION_ENVIRONMENTS = 3


class GitLabProvider(Provider):
    def check(self) -> dict:
        data = self._json(self._request(self.api_root + "/user"))
        if not isinstance(data, dict) or not data.get("id"):
            raise ProviderError("Provider returned an invalid identity")
        version = None
        try:
            details = self._json(self._request(self.api_root + "/version"))
            if isinstance(details, dict) and isinstance(details.get("version"), str):
                version = details["version"]
        except ProviderError:
            pass  # Older instances and restricted tokens may not expose /version.
        return {
            "external_user_id": identity(data["id"], "user identity"),
            "username": data.get("username"),
            "version": version,
            "capabilities": {"pipelines": True, "environments": True, "webhooks": True},
        }

    def repositories(self) -> list[Repo]:
        return list(self.iter_repositories())

    def iter_repositories(self) -> Iterator[Repo]:
        """Yield validated repositories without fetching unused later pages."""
        for page in self._pages("/projects", {"membership": "true", "per_page": 100, "order_by": "id", "sort": "asc"}):
            for item in page:
                yield self._repo(item)

    def repository(self, external_id: str, *, full_name: str | None = None) -> Repo:
        identifier = full_name if full_name is not None else external_id
        if not identifier or identifier.startswith("/") or ".." in identifier.split("/"):
            raise ProviderError("Invalid GitLab project identity")
        path = "/projects/" + quote(identifier, safe="")
        data = self._json(self._request(self.api_root + path))
        repo = self._repo(data)
        if full_name is None and external_id.isdecimal() and repo.external_id != external_id:
            raise ProviderError("Provider repository identity changed")
        if full_name is not None and repo.external_id != external_id:
            raise ProviderError("Provider repository identity changed")
        return repo

    def _safe_optional_url(self, value) -> str | None:
        if not isinstance(value, str) or not value:
            return None
        try:
            return validate_remote_url(value, self.web_root)
        except ProviderError:
            return None

    def _mr_approvals(self, repo_external_id: str, iid: int) -> tuple[bool | None, int | None, int | None]:
        path = (
            "/projects/"
            + quote(identity(repo_external_id, "repository identity"), safe="")
            + f"/merge_requests/{int(iid)}/approvals"
        )
        try:
            response = self._request(self.api_root + path, allow_optional_missing=True)
            if response is None:
                return None, None, None
            data = self._json(response)
        except ProviderError:
            return None, None, None
        if not isinstance(data, dict):
            return None, None, None
        approved_by = data.get("approved_by")
        count = len(approved_by) if isinstance(approved_by, list) else None
        left = optional_int(data.get("approvals_left"))
        required = optional_int(data.get("approvals_required"))
        if required is None and count is not None and left is not None:
            required = count + left
        approved = data.get("approved") if isinstance(data.get("approved"), bool) else None
        if approved is None and left is not None:
            approved = left == 0 and (required is None or required > 0 or (count or 0) > 0)
        return approved, count, required

    def pull_requests(self, repo_external_id: str, since: datetime | None, *, include_approvals: bool = True) -> list[PR]:
        path = "/projects/" + quote(identity(repo_external_id, "repository identity"), safe="") + "/merge_requests"
        result: dict[str, PR] = {}
        for state, after in (("opened", None), ("locked", None), ("all", since)):
            params = {"state": state, "per_page": 100, "order_by": "updated_at", "sort": "desc"}
            if after is not None:
                params["updated_after"] = after.astimezone(timezone.utc).isoformat()
            for page in self._pages(path, params):
                for raw in page:
                    pr = self._pr(raw)
                    if state == "opened":
                        if pr.state != "open":
                            raise ProviderError("Provider returned an MR outside requested state")
                        result[pr.external_id] = pr
                    elif state == "locked":
                        if raw.get("state") != "locked":
                            raise ProviderError("Provider returned an MR outside requested state")
                        result[pr.external_id] = pr
                    elif pr.state != "open" and (since is None or pr.updated_at is None or pr.updated_at >= since):
                        result[pr.external_id] = pr
        if include_approvals:
            open_mrs = sorted(
                (pr for pr in result.values() if pr.state == "open" and pr.iid),
                key=lambda item: item.updated_at or datetime.min.replace(tzinfo=timezone.utc),
                reverse=True,
            )[:MAX_APPROVAL_LOOKUPS]
            for pr in open_mrs:
                approved, count, required = self._mr_approvals(repo_external_id, pr.iid)
                if approved is not None or count is not None or required is not None:
                    result[pr.external_id] = PR(
                        pr.external_id, pr.title, pr.web_url, pr.state,
                        pr.source_repo_id, pr.source_branch, pr.source_oid,
                        pr.target_repo_id, pr.target_branch, pr.merge_oid,
                        pr.updated_at, pr.merged_at,
                        iid=pr.iid, draft=pr.draft, has_conflicts=pr.has_conflicts,
                        detailed_merge_status=pr.detailed_merge_status,
                        blocking_discussions_resolved=pr.blocking_discussions_resolved,
                        author_username=pr.author_username, reviewers=pr.reviewers,
                        approved=approved, approvals_count=count, approvals_required=required,
                        pipeline_status=pr.pipeline_status, pipeline_url=pr.pipeline_url,
                    )
        return list(result.values())

    def pipelines(self, repo_external_id: str, limit: int = 100) -> list[Pipeline]:
        path = "/projects/" + quote(identity(repo_external_id, "repository identity"), safe="") + "/pipelines"
        per_page = max(1, min(int(limit), 100))
        response = self._request(
            self.api_root + path,
            {"per_page": per_page, "order_by": "id", "sort": "desc"},
            allow_optional_missing=True,
        )
        if response is None:
            return []
        body = self._json(response)
        if not isinstance(body, list):
            raise ProviderError("Provider returned an invalid pipeline list")
        items = []
        for raw in body:
            if not isinstance(raw, dict):
                continue
            status = optional_string(raw.get("status"))
            if not status:
                continue
            ext_id = optional_identity(raw.get("id"))
            if not ext_id:
                continue
            items.append(
                Pipeline(
                    external_id=ext_id,
                    ref=optional_string(raw.get("ref")),
                    sha=optional_string(raw.get("sha")),
                    status=status.lower(),
                    web_url=self._safe_optional_url(raw.get("web_url")),
                    updated_at=timestamp(raw.get("updated_at") or raw.get("created_at")),
                )
            )
        return items

    def production_deployments(
        self, repo_external_id: str, environment_pattern: str = "", *, limit: int = 20
    ) -> list[EnvironmentDeployment]:
        project_id = quote(identity(repo_external_id, "repository identity"), safe="")
        env_response = self._request(
            self.api_root + f"/projects/{project_id}/environments",
            {"states": "available", "per_page": 100},
            allow_optional_missing=True,
        )
        if env_response is None:
            return []
        envs = self._json(env_response)
        if not isinstance(envs, list):
            raise ProviderError("Provider returned an invalid environment list")
        matched_envs = []
        for raw in envs:
            if not isinstance(raw, dict):
                continue
            name = optional_string(raw.get("name"))
            tier = optional_string(raw.get("tier"))
            if name and is_production_environment(name, tier, environment_pattern):
                matched_envs.append((name, tier))
        results: list[EnvironmentDeployment] = []
        per_page = max(1, min(int(limit), 100))
        for env_name, env_tier in matched_envs[:MAX_PRODUCTION_ENVIRONMENTS]:
            dep_response = self._request(
                self.api_root + f"/projects/{project_id}/deployments",
                {
                    "environment": env_name,
                    "status": "success",
                    "order_by": "id",
                    "sort": "desc",
                    "per_page": per_page,
                },
                allow_optional_missing=True,
            )
            if dep_response is None:
                continue
            deps = self._json(dep_response)
            if not isinstance(deps, list):
                continue
            for raw in deps:
                if not isinstance(raw, dict):
                    continue
                if raw.get("status") not in (None, "success"):
                    continue
                ext_id = optional_identity(raw.get("id"))
                sha = optional_string(raw.get("sha"))
                ref = optional_string(raw.get("ref"))
                deployed_at = timestamp(raw.get("updated_at") or raw.get("created_at"))
                if not ext_id or not sha or not OID.fullmatch(sha.lower()) or not ref or not deployed_at:
                    continue
                deployable = raw.get("deployable") if isinstance(raw.get("deployable"), dict) else {}
                user = raw.get("user") if isinstance(raw.get("user"), dict) else {}
                env_obj = raw.get("environment") if isinstance(raw.get("environment"), dict) else {}
                results.append(
                    EnvironmentDeployment(
                        external_id=ext_id,
                        environment_name=optional_string(env_obj.get("name")) or env_name,
                        environment_tier=optional_string(env_obj.get("tier")) or env_tier,
                        ref_name=ref,
                        is_tag=bool(raw.get("tag")),
                        commit_oid=sha.lower(),
                        deployed_at=deployed_at,
                        web_url=self._safe_optional_url(deployable.get("web_url")),
                        triggered_by=optional_string(user.get("username")),
                    )
                )
        return results

    def _repo(self, raw) -> Repo:
        if not isinstance(raw, dict):
            raise ProviderError("Provider returned an invalid repository")
        external_id = identity(raw.get("id"), "repository identity")
        name = required_string(raw.get("path_with_namespace"), "repository name")
        web = validate_remote_url(required_string(raw.get("web_url"), "repository web URL"), self.web_root)
        clone = validate_remote_url(required_string(raw.get("http_url_to_repo"), "repository clone URL"), self.web_root)
        if urlsplit(web).path + ".git" != urlsplit(clone).path:
            raise ProviderError("Provider repository URLs disagree")
        return Repo(external_id, name, web, clone, optional_string(raw.get("default_branch")))

    def _pr(self, raw) -> PR:
        if not isinstance(raw, dict):
            raise ProviderError("Provider returned an invalid merge request")
        external_id = identity(raw.get("id"), "merge request identity")
        title = required_string(raw.get("title"), "merge request title")
        web = validate_remote_url(required_string(raw.get("web_url"), "merge request URL"), self.web_root)
        state = raw.get("state")
        if state not in ("opened", "closed", "merged", "locked"):
            raise ProviderError("Provider returned an invalid merge request state")
        if state in ("locked", "opened"):
            state = "open"
        merged_at = timestamp(raw.get("merged_at")) if state == "merged" else None
        iid = optional_int(raw.get("iid"))
        draft = bool(raw.get("draft") if raw.get("draft") is not None else raw.get("work_in_progress", False))
        has_conflicts = bool(raw.get("has_conflicts", False))
        detailed_status = optional_string(raw.get("detailed_merge_status")) or optional_string(raw.get("merge_status"))
        blocking_resolved = (
            raw.get("blocking_discussions_resolved")
            if isinstance(raw.get("blocking_discussions_resolved"), bool)
            else None
        )
        author = raw.get("author") if isinstance(raw.get("author"), dict) else {}
        author_username = optional_string(author.get("username"))
        raw_reviewers = raw.get("reviewers") if isinstance(raw.get("reviewers"), list) else []
        reviewers = tuple(
            username
            for item in raw_reviewers
            if isinstance(item, dict) and (username := optional_string(item.get("username")))
        )
        head_pipeline = raw.get("head_pipeline") if isinstance(raw.get("head_pipeline"), dict) else {}
        pipeline_status = (optional_string(head_pipeline.get("status")) or "").lower() or None
        pipeline_url = self._safe_optional_url(head_pipeline.get("web_url"))
        return PR(
            external_id,
            title,
            web,
            state,
            optional_identity(raw.get("source_project_id")),
            optional_string(raw.get("source_branch")),
            optional_string(raw.get("sha")),
            optional_identity(raw.get("target_project_id")),
            optional_string(raw.get("target_branch")),
            optional_string(raw.get("merge_commit_sha") or raw.get("squash_commit_sha")) if state == "merged" else None,
            timestamp(raw.get("updated_at")),
            merged_at,
            iid=iid,
            draft=draft,
            has_conflicts=has_conflicts,
            detailed_merge_status=detailed_status,
            blocking_discussions_resolved=blocking_resolved,
            author_username=author_username,
            reviewers=reviewers,
            pipeline_status=pipeline_status,
            pipeline_url=pipeline_url,
        )
