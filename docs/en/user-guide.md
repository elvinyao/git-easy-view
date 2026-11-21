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

Production is scoped to a project and repository, and supports three recording methods:

- **Automatic CI write-back**: Configure a write-only deployment token on `/admin`, then have CI call `POST /api/deployments` (`X-Deployment-Token` or `Authorization: Bearer`) after deploying to record the production version and mark matching active release items deployed.
- **Automatic inference from Tag rules**: Configure a tag glob pattern (such as `v*`) globally or per repository; if the latest matching tag is newer than the last recorded deployment, it is treated as the current production version.
- **Manual fallback**: From **Production overview**, choose **Record production**, select the running branch and optional tag, and save. History and rollback controls stay under **Production history**.

For a local repository, expand the optional **Automatic MR verification** section. Choose a verified read-only GitLab/GitHub connection, click **Load repositories**, search and select a repository by name, then **Verify and link**. If the repository is missing from the list, **Advanced: use repository ID** accepts a numeric GitLab project ID or GitHub repository ID. Failed lookups retain the current selection and can be retried. The platform is contacted for the list only when an administrator explicitly loads it, not on normal page views. The binding reads only MR metadata; code still comes from the local directory. It applies to all projects sharing that repository. Remote repositories use their existing connection. MR status updates run through background synchronization; manual confirmation with evidence remains available without a platform binding.

Automatic confirmation requires a specific linked MR with matching repository identities, source branch, target branch and exact pinned source SHA, plus the platform's merge timestamp. Platform evidence supports squash merges. Different SHAs, failed/stale APIs, missing bindings or missing records do not complete releases automatically. Synchronize again or provide auditable manual evidence. Late MR events never overwrite newer production. Scheduled dates, deployment inputs, and displayed timestamps use the instance timezone configured on `/admin` (default `UTC`).

## 1. What the application does

Git Easy View brings branches and latest commits from GitHub, GitLab, or local Git repositories into one project dashboard, with PR/MR relationships for remote sources. Use it to check main / master, release, and feature activity across a dozen repositories at a glance.

The application reads platform APIs, HTTPS Git, or local repositories mounted read-only. It does not perform checkout, merge, push, or remote branch deletion. Pages display local snapshots obtained by background synchronization.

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

The **global search bar (`/search`)** at the top of every page lets you paste a commit hash, branch name, or PR number (such as `#12`) and trace it in one chain: `1. In main branch → 2. In release branch → 3. Release plan → 4. Production status and date`.

Select a project from the home page, for example `/projects/1`. The project page uses **one table**: each repository is a row comparing production version / next release, default main branch, release branch, newest feature branch, and a three-state sync indicator (`Healthy / Stale / Failed` + `Updated Xm ago`). Expand “Expand branch list” under a row to inspect all live branches for that repository.

Filters are simplified to **one search box** (matching both repository and branch names) plus **role shortcut pills** (All roles, Main, Release, Feature, Other). Click any branch to open the **branch detail page (`/repositories/{id}/branches/{branch_id}`)**: the first sentence states the plain-language conclusion (for example, `feature/login has 3 commits not in main yet, PR #12 is waiting to merge, and is not in production yet.`), while low-level Git evidence (pinned OIDs, merge bases, source candidates, comparison targets) stays collapsed by default. Branch configuration keeps only a searchable **Merge target** dropdown; source branch and primary comparison target are inferred automatically.

### 3.1 Needs action and unreleased changes

“Needs action”, at the top right of a project page, turns snapshots into conclusions. The number is the count of items to act on, and project cards on the home page show it too. It lists five kinds of item: repositories whose synchronization failed or whose connection is paused; release plans past their planned date and still incomplete; release branches with commits not merged back to main (usually fixes made on the release branch); feature branches whose commits are all contained in main and can be deleted; and branches with no commits for more than 90 days that still have unmerged changes. Each kind shows at most 50 items. Conclusions rely only on the latest synchronized snapshot and do not contact the remote; delete branches and merge on your code platform.

“Unreleased changes” compares each repository's recorded production version with its default main branch and lists the commits on main that are not in production yet (the latest 50 are shown) and the merged PRs/MRs that have not shipped, which works as a draft of release notes. It also warns when production has commits that main lacks, so a fix is not lost in the next release. Repositories without a recorded production version prompt you to record one first.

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

## 5. Git workspace and commit details

Open `/repositories/{id}/branches` for an IDEA Git Log-style three-pane workspace:

1. Left: search and select branches, grouped by role.
2. Center: browse the actual commit graph and select a commit.
3. Right: inspect the full hash, author, message, changed files, and branch relationships.

Selecting a branch filters history. Selecting a commit updates its details. Selections, filters, and pagination are stored in the URL and support Back, reload, and sharing.

The workspace reads at most 100 commits and 200 changed files. Merge changes are compared with the first parent. It reads local Git objects and does not trigger remote synchronization. The sample's three commits have empty trees, so they have no changed files; actual repositories display real paths and change statuses.

## 6. PR/MR records and freshness

Repository pages and branch details include PR/MR records and platform links. Normal synchronization fetches all open records and closed / merged records updated in the previous 90 days. Incremental synchronization can retain older records, and an administrator can request a historical start date.

Commit time describes the commit; Git sync time describes branch snapshot retrieval; API sync time describes PR/MR retrieval. Check them separately. Git and API freshness are evaluated independently, using twice the configured synchronization interval with a minimum of 60 seconds.

Normal pages read stored snapshots; refreshing the page rereads cached data, while only an administrator's immediate synchronization action schedules remote retrieval. Failed synchronization or a paused connection leaves older snapshots readable, with status indicators explaining the limitation.

After import or manual synchronization, progress lists queued, running, completed, or failed outcomes per repository. Successful completion refreshes snapshots; failures are never labelled successful. Retry an unavailable status request, or refresh status manually after automatic polling pauses for a long-running job. First-sync waiting, initial failure, an empty repository, and no filter matches have distinct messages. Existing snapshots remain readable during synchronization.

## 7. Administrator setup

On a new instance you create the administrator on the first visit (see the [deployment guide](docker-deployment.md#3-create-an-administrator-or-an-optional-demo)). The “Set up in three steps” checklist at the top of the admin workbench then walks you through the first steps below and disappears once they are complete.

1. Create a project on `/admin` with a name, unique slug, and description.
2. Create a GitHub or GitLab connection with its HTTPS instance URL, token, and optional company CA path inside the container.
3. Save and check the connection. Credential or CA changes pause it until verification succeeds.
4. Search names or namespaces, choose the target project, and select 1–50 repositories. Select the current page and retain selections while paging. Check imported labels and the selection count before submitting. Follow asynchronous initial synchronization on the project page.
5. Configure global default sync interval and release / feature prefixes under **Advanced** on `/admin`, overriding individual repositories only when needed.
6. Set a branch's merge target if needed (source and primary comparison target are inferred automatically), configure webhook notifications (Slack / Teams / Feishu) and instance timezone on `/admin`, and monitor worker heartbeat, failed jobs, connection token errors, and cache disk usage on `/admin/status`.

A repository can belong to several projects and reuse its cache and analysis. A connection with existing repositories cannot change platform or instance; create another connection. Account management supports creation, password reset, activation, and administrator rights. Web password forms require 12–1024 characters. The current administrator cannot deactivate themselves or remove their own administrator role.

Tokens are encrypted in the database and old tokens are not redisplayed. See [Docker and automated deployment](docker-deployment.md#5-platform-tokens-and-company-ca) for scopes and company CA configuration.

Validation errors appear on the original form and retain nonsecret inputs. Correct the identified fields; passwords and tokens must be entered again. Signing in for administration returns you to the original destination. Account identity and logout remain available on mobile.

### 7.1 Import local Git repositories in batches

To work without GitHub or GitLab, first [mount a repository root](docker-deployment.md#61-mount-local-repositories) from the application server. For example, `/Users/elvinyao/workspace` appears as `/data/local-git` in the page.

1. Open `/admin/connections/new`, choose “Local Git directory” as the repository source, and enter a name.
2. Click “Choose directory…”, navigate to a subdirectory, then select “Use this directory”. You can also enter a container path inside the mounted root.
3. Click “Save directory and scan repositories”. Discovery recursively finds regular and bare repositories, stops inside detected repositories, and skips hidden and dependency directories.
4. Choose the destination project, select repositories, and import. Each batch supports up to 50 repositories with selections retained across pages. Follow synchronization progress and browse the complete branch overview on the project page.

Local sources need no token and never contact remote platforms. They read local `refs/heads` branches and committed history; remote-tracking branches and uncommitted changes are excluded. The default branch prefers `main`, then `master`, then HEAD. API and PR/MR are “Not applicable”. Scheduled or manual synchronization rereads the local directory into a separate analysis cache; source repositories remain read-only.

The picker browses the application server, not a visitor's computer. Scans allow up to 1,000 repositories, 5,000 directories, and 12 levels. If a limit is reached or a directory is unreadable, the page explicitly reports partial results. Import the repositories found, then choose a smaller directory to continue scanning. Linked worktree metadata must also be inside the mounted root, with paths valid inside the container. Keep the mapping stable after import; create a new source when moving repositories or changing roots.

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
