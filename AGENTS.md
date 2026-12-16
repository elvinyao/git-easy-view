# Repository Guidelines

## Project Structure & Module Organization

`app/` contains the Python 3.13 FastAPI application focused on online GitLab delivery visibility: HTTP routes and GitLab webhook receiver in `app/routes/`, the GitLab REST API v4 adapter in `app/providers/`, shared web/form helpers in `app/web.py`, first-run setup in `app/first_run.py`, needs-action and unreleased-change views in `app/attention.py` and `app/unreleased.py`, release and GitLab production-environment tracking in `app/releases.py`, and blobless bare Git analysis (`--filter=blob:none`), scoped synchronization, and SQLite job execution in service modules. Jinja templates live in `app/templates/`, static CSS/JS and vendored jQuery in `app/static/`, and three-language strings (`zh-CN`, `ja`, `en`) in `app/locales/messages.json`. Migrations are in `alembic/versions/`, tests in `tests/`, three-language guides in `docs/`, and the single deployment implementation (Dockerfile, Compose, proxy/CA support) in `deploy/`.

## Docker Execution Policy

Use host file tools only for inspection and editing. Deploy and operate through `./gev ...`; run every other command (dependencies, builds, tests, migrations, Git mutations) through `bash .agent/run.sh ...`. Never invoke `docker run` directly, use host shell redirection, or execute project code on the host. Put compound commands inside Docker: `bash .agent/run.sh sh -lc 'cmd1 && cmd2'`.

## Build, Test, and Development Commands

```bash
./gev up
./gev test -q
bash .agent/run.sh .venv/bin/pytest -q
bash .agent/run.sh python .agent/check-docs.py
```

- `./gev up` configures `runtime/local.env`, builds the single SQLite web/worker container, runs migrations, and serves `http://127.0.0.1:8766`. `./gev help` lists start/stop, logs, backup and the other commands; add `-p` for the production environment.
- No accounts are created automatically. The first browser visit creates the administrator at `/setup` (production also asks for the code from `./gev -p setup-code`). `./gev seed` loads demo accounts (`demo-admin` / `demo-member`, passwords in `runtime/demo-access.json`) into an empty local instance, and `./gev create-admin NAME` creates an administrator from the terminal.
- Keep `docs/{zh-CN,ja,en}/` and `deploy/README{,.ja,.en}.md` synchronized when commands or behavior change.

## Coding Style, Testing & Security

- **Style**: 4-space Python (`snake_case` functions/modules, `PascalCase` classes, typed service interfaces); 2-space HTML/JS. Keep provider logic in `app/providers/` and add Alembic migrations for schema changes.
- **Testing**: `tests/test_*.py` reusing `tests/conftest.py` fixtures. Optional suites require `GEV_SCALE=1` or `GEV_E2E=1` (see `README.md`).
- **Commits & Security**: Imperative commit summaries (`feat:`, `fix:`, `docs:`). Keep `.env` and `runtime/` untracked. Project/release dashboards are public read-only unless an administrator turns on “Require sign-in to view”; public routes must depend on `optional_user`, which enforces that switch. Configuration and job triggers require an admin with CSRF validation; remote providers are strictly read-only with TLS verification.

## Product Rules That Code Must Keep

- **GitLab only, read-only.** GitHub and local-directory sources were removed (migration `0005` disables old connections). Never add merge, push or deploy actions; link out to GitLab instead.
- **Production version (`current_production` in `app/releases.py`)**: recorded deployments (manual or CI via `POST /api/deployments`) and GitLab Environment deployments are real sources; the newer one wins, and a manual rollback stays authoritative. The Tag rule is only a fallback for repositories with **no** real record. A Tag must never override what actually shipped, because Tags are usually created before release. Global search (`app/search.py`) builds its “已上线” verdict on this, so a wrong production version gives a wrong answer.
- **Release items** auto-confirm deployment only from GitLab Environment or CI deployments made at or after `ReleasePlan.activated_at`. Set `activated_at` on every path that activates a plan.
- **`/api/*` routes** (GitLab webhook, CI deployments) authenticate with their own tokens, skip CSRF and the sign-in switch, and must refuse ambiguous input rather than guess (for example, a short repository name that matches several repositories gets 409). CI writes are attributed to the inactive system user `ci-deployment` (`SYSTEM_USERS` in `app/auth.py`); exclude it from user lists and from “has users” checks.

## Change Checklist

- **User-visible text**: the Chinese source string is the catalog key. Add `ja`/`en` entries to `app/locales/messages.json` for every new string in templates, `Message(...)` or `HTTPException` details. `tests/test_i18n.py` scans templates plus an explicit module list, so add new modules to that list. Use `Message(source, **values)` for interpolated text, and render strings stored in the database with `t(...)`, which falls back to the source text.
- **Schema**: add the next migration in `alembic/versions/` (head is `0006`), bump the head assertion in `tests/test_release_tags.py`, and backfill existing rows. Any migration that disables or drops data must be explained in the upgrade section of `docs/*/docker-deployment.md`.
- **Pages**: `tests/test_pages.py` holds SQL query budgets for the home and project pages. Keep extra queries constant, not per project or per repository.
- **Docs**: run `.agent/check-docs.py`. Commands in fenced bash blocks must be identical across the three languages.

## Testing and CI Notes

- Unit tests must run in the project container: the deployment tests expect the repository at `/workspace` and create `runtime/`. CI (`.github/workflows/ci.yml`) runs the unit and docs job through `.agent/run.sh` and only triggers on pushes to `main` and on pull requests.
- Do not run the suite from a `git worktree` checkout. Its `.git` file points to a host path the container cannot see, so Git-based tests fail with exit 128. Use a normal clone.
- Browser suites (`GEV_E2E=1`) use `.agent/Dockerfile.browser` with Playwright pinned to 1.65.2 (1.66 upgrades `http://web:8000` to HTTPS). Change the pin deliberately and rerun the suites.
- Demo data (`app/demo.py`) has a paused GitLab connection, so its repositories show sync attention. Its GitLab production deployment points at the `release/2026.09` head from seed time, so the production version is already known: the production editor starts collapsed, and the GitLab history panel (`data-production-history="gitlab"`) sits beside the recorded one (`data-production-history="recorded"`).
- Git commits from the container have no identity: `bash .agent/run.sh git -c safe.directory=/workspace -c user.name=NAME -c user.email=EMAIL commit ...`.
- Behind a TLS-intercepting proxy, container `pip` needs `PIP_CERT` pointing at the proxy CA, and `./gev up` needs that CA under `runtime/ca/` (see `deploy/README.md`). If the network blocks Debian mirrors, the browser image cannot be built locally; rely on CI for the browser suites.
