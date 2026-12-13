# User Guide

[Documentation index](../README.md) · [简体中文](../zh-CN/user-guide.md) · [日本語](../ja/user-guide.md)

## Release plans and production versions

Open **Release management** from a project. Reading is public; changes require an administrator. The **Release plans** tab shows draft, active and completed plans. The separate **Production overview** tab lets you search repositories, check versions actually running and record production where it is missing.

Create a release plan on a single-page form:

1. **Plan basics**: Enter a name, scheduled date in the configured instance timezone, and optional notes.
2. **Select repositories**: Search by name or namespace and choose 1–50 repositories. You can select the filtered results, clear the selection and check the selected count, or preselect repositories from the project overview.
3. **Choose versions and start**: Version rows appear immediately on the same page for each selected repository. Search and select actual branches and tags from the lists, then check the short hash, commit summary and time. Expand **More settings** to change the default merge target or link an MR. Tags are synchronized from Git, including lightweight and annotated tags pointing to commits. Non-commit tags are excluded. Choose **Save draft** before tags are ready, or **Save and start plan** once every selected repository has a valid branch, tag and merge target. Starting pins all versions and prevents further edits.

If submission fails, the original form retains the name, date, selections, MR and notes, with errors beside the affected fields. Select an unavailable branch or tag again; the form does not silently switch to the latest version.

Plan details show each repository in a row with its planned version, deployment status, merge status and **Next action**, plus completion counts at the top. After actual deployment, **Confirm deployment** opens the corresponding drawer form. Confirm that the pinned version is running to update production for this project. Expand the optional controls to adjust deployment time or add notes. Then use **Verify merge** to link a specific MR for verification after synchronization, or enter the required merge evidence for manual confirmation. Read-only users can inspect the same status and evidence through **Details**. A repository is complete only when deployment and merge are both confirmed; every repository must complete before the plan completes. Overdue plans are highlighted. Cancelling a plan preserves deployments and does not undo them.

Production is scoped to a project and repository and fuses four sources (real deployments take priority over tag inference):

- **Automatic GitLab Environment sync (primary)**: Background sync and GitLab `Deployment Hook` events automatically pull successful deployments matching `tier == "production"` or `prod*` / `production` (customizable globally or per repository) and mark matching active release plan items deployed (only deployments made after the plan was started and its versions locked count; an earlier deployment of the same commit does not).
- **Automatic CI write-back**: Configure a write-only deployment token on `/admin`, then have CI call `POST /api/deployments` (`X-Deployment-Token` or `Authorization: Bearer`).
- **Tag-rule fallback**: Configure a tag glob pattern (such as `v*`) globally or per repository; only when a repository has no manual, CI or GitLab Environment record at all is the latest matching tag shown as production (labelled "Tag rule"). Tags are usually created before they ship, so a tag never overrides a real record.
- **Manual recording and rollback**: From **Production overview**, record or roll back versions manually; manual rollbacks are never overwritten by older GitLab deployments.

Automatic merge confirmation requires a specific linked MR with matching repository identities, source branch, target branch and exact pinned source SHA, plus the platform's merge timestamp. Platform evidence supports squash merges. Late MR events never overwrite newer production. Scheduled dates, deployment inputs, and displayed timestamps use the instance timezone configured on `/admin` (default `UTC`).

## 1. What the application does

Git Easy View is a **Multi-Repository GitLab Delivery Control Tower**. It brings branches, CI pipelines, MR readiness, and production deployments across many online or self-managed GitLab repositories into one project dashboard.

The application reads GitLab REST API v4 and HTTPS Git (using `--filter=blob:none` blobless bare caches, with automatic fallback for older servers). It does not perform checkout, merge, push, or remote branch deletion; code diffs and actions link directly to GitLab.

## 2. Access, permissions, and language

The default local address is [http://127.0.0.1:8766](http://127.0.0.1:8766). Your operator supplies the production address. The first visit to a new instance opens first-run setup, where you create the first administrator in the browser; a production instance also asks for a setup code from your operator. To explore with examples locally, run `./gev seed` to create `demo-admin` and the read-only `demo-member` (passwords are in `runtime/demo-access.json`; see [Documentation index](../README.md)).

| Visitor | Available actions |
|---|---|
| Anonymous | Read all projects, project-linked repositories, branches, commits, relationships, and PR/MR history |
| Read-only account | The same read access as an anonymous visitor; signs in to view when “Require sign-in to view” is on |
| Administrator | Read access plus project, account, token, repository configuration, synchronization, and comparison management |

By default projects are public and read-only: names such as “administrator only” do not restrict reading. To restrict access, an administrator turns on “Require sign-in to view” under Access control on the admin workbench. Every page then requires signing in, and colleagues who only need to view get read-only accounts. A repository with no project association is readable only by administrators. Linking a repository shows its snapshots to everyone who can view; administrators should confirm the intended audience before importing it.

Switch between 简体中文, 日本語, and English anytime from the sidebar (as well as `/login` and `/setup`). The browser remembers your choice. Resolution order is the URL `lang` parameter, language cookie, browser language, then Chinese. Repository names, branch names, commit messages, and PR/MR titles remain in their original language. Times are displayed in the configured instance timezone.

## 3. Project overview and global search

The **global search bar (`/search`)** at the top of every page lets you paste a commit hash, branch name, or GitLab MR number (such as `!12`) and trace it in one chain: `1. In main branch → 2. In release branch → 3. Release plan → 4. Production status and date`.

Select a project from the home page, for example `/projects/1`. The project page uses **one table**: each repository is a row comparing production version (with GitLab environment badge) / next release, default main branch, release branch, active MRs / feature branches (with CI pipeline badges, conflict/failure counts), and sync status (`Healthy / Stale / Failed` + `Webhook live`). Expand “Expand branch list” under a row to inspect live branches, CI pills, MR chips, and direct GitLab links.

### 3.1 Needs action and unreleased changes

“Needs action” surfaces seven cross-repository groups with direct GitLab links: sync failures or paused connections; failed CI pipelines on default main or release branches; overdue release plans; release branches with commits not merged back to main; active non-draft MRs with merge conflicts or failed CI; merged feature branches ready to delete; and branches stale for more than 90 days.

“Unreleased changes” compares each repository's production version with its default main branch, lists unreleased commits (up to 50) and merged MRs (`!iid`), and provides a one-click GitLab Compare Diff link.

## 4. Interpret branch relationships

Relationships refer to the current source and target OIDs shown on the page. The project overview compares against the default branch; branch details can use another explicit target.

| State | Meaning | Example |
|---|---|---|
| Identical | Both branches point to the same commit | `feature/a` and `main` have the same hash |
| Commits contained | The source tip is reachable from the target's history | The feature has no unique commits; the target may have advanced |
| Not fully contained | The source has commits absent from the target | `ahead=3, behind=0` means three ahead; `ahead=3, behind=2` means both sides have diverged |
| Unrelated | There is no common ancestor in the current graph | Do not interpret this as ordinary ahead / behind |
| Not analyzed / unavailable | A cached comparison for the fixed tips is unavailable | Wait for synchronization or ask an administrator to schedule comparison |

Read these kinds of evidence separately:

1. **Source candidates:** a common-ancestor inference or an administrator's declaration. Git does not permanently record which branch a branch was created from.
2. **Planned targets:** open PR/MR targets or manual configuration. These express intent.
3. **Current containment and historical merges:** containment describes present Git reachability; a merged PR/MR records a past platform event. Force pushes, later commits, and squash / rebase merges can make them differ.

A feature can show `ahead=2` after its PR was merged if two more commits were added. Missing historical PR/MR records do not prove a branch was never merged; check the stated history window. The application does not infer content equivalence after cherry-pick, revert, or squash.

Navigation from the project into the drawer, workspace, or evidence keeps the project's default branch as the explicit comparison target. Labels identify that baseline; manual planned targets appear separately. Uncontained commits are normal development relationships, not synchronization failures.

## 5. Direct GitLab links and MR / CI status

To stay lightweight, the three-pane Git workspace has been removed; commit graphs, file diffs, code review, and branch cleanup open directly in GitLab via origin-validated links. MR views (`/repositories/{id}/pull-requests`) display project-scoped `!iid`, Draft, conflicts, approvals, reviewers, and CI pipeline status.

## 6. MRs, Pipelines, and freshness

Standard synchronization fetches all open MRs, closed/merged MRs updated in the previous 90 days, the latest 100 pipelines, and successful deployments from matching production environments. With GitLab Webhooks enabled, incoming events trigger scoped incremental refreshes while scheduled polling acts as a low-frequency fallback.

## 7. Administrator setup

On a new instance you create the administrator on the first visit (see the [deployment guide](docker-deployment.md#3-create-an-administrator-or-an-optional-demo)). The “Set up in three steps” checklist at the top of the admin workbench then walks you through the first steps below and disappears once they are complete.

1. Create a project on `/admin` with a name, unique slug, and description.
2. Create a GitLab connection with its HTTPS instance URL, read-only token (`read_api` + `read_repository`), and optional company CA path inside the container.
3. Save and check the connection. Credential or CA changes pause it until verification succeeds.
4. Search names or namespaces, choose the target project, and select 1–50 repositories to import.
5. Configure global default sync interval, role prefixes, production environment pattern, and tag fallback rule on `/admin`, overriding individual repositories only when needed.
6. Monitor worker heartbeat, GitLab webhook status, failed jobs, token errors, and cache disk usage on `/admin/status`.

### 7.1 Configure GitLab Webhooks for real-time incremental sync

Open `/admin/connections/{id}`, generate a Webhook Secret (shown once), copy the endpoint URL `/api/webhooks/gitlab/{connection_id}` and Secret Token, and configure them in GitLab Group or Project `Settings → Webhooks` with Push, Tag push, Merge request, Pipeline, and Deployment events. Once enabled, you can increase the fallback polling interval on repositories.

## 8. Common questions

| Symptom | Action |
|---|---|
| No projects | A fresh instance is empty; an administrator must create a project and import repositories |
| A branch is missing | Clear filters and expand its repository; check pagination and Git sync. Deleted branches are omitted |
| A hash has no message yet | Objects may be missing or the cache busy; refresh later and request synchronization if it persists |
| A new commit is absent | View refresh does not fetch; wait for the scheduler or ask an administrator to synchronize |
| A merged PR still has unique commits | Check current OIDs, the target, subsequent commits, and rewritten history |
| No administration link / HTTP 403 | Sign in as an administrator; regular accounts are readers |
| Anonymous repository URL returns 404 | The repository is missing or has no project association |
| Production login returns to the login page | Use HTTPS and check the proxy, Secure cookie, and stable session secret |

When reporting a problem, include the page URL, repository / branch, time, short hash, and a screenshot. Exclude tokens, passwords, env files, and session cookies.
