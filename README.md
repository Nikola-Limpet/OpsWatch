# OpsWatch

![OpsWatch: a friendly robot watches service health beside a laptop and servers. Production monitoring. AI-assisted repairs.](assets/readme/opswatch-banner.png)

[![CI](https://github.com/Nikola-Limpet/OpsWatch/actions/workflows/ci.yml/badge.svg)](https://github.com/Nikola-Limpet/OpsWatch/actions/workflows/ci.yml)

A personal workspace for watching production applications and supervising AI-assisted repairs.

I built OpsWatch to keep track of the applications I maintain, collect useful evidence when something breaks, and let an agent investigate without giving it an open-ended mandate to change production. It brings service health, incidents, database timings, Telegram alerts, and repair attempts into one place.

This is my personal side project. The source is public so others can explore and adapt it, but the dashboard, credentials, monitored applications, and incident data are private. It is built around my workflow and is still evolving.

## What it does

- Checks HTTP endpoints, Railway and Vercel deployments/logs, Sentry issues, PostgreSQL databases, and configured server services.
- Records redacted evidence in SQLite and distinguishes application problems from collection failures and stale readings.
- Groups matching collection errors by provider account while keeping each affected incident accessible.
- Sends Telegram alerts with production context and links to the evidence.
- Uses Hermes or Codex to help investigate incidents. Deterministic monitoring keeps working without an LLM.
- Runs code repair attempts in isolated Git worktrees, validates changes, and prepares draft pull requests for review.
- Runs independent bug and quality reviews with explicit security checks before opening a draft PR.
- Ranks PR findings in **Agent reviews** and filters by severity, category, file or text.
- Fixes a reviewed PR on request, then pushes one reviewed commit to the same branch.
- Scans a full Git commit on demand for possible credentials, workflow permissions, infrastructure configuration and dependency advisories.
- Can review new PRs and pushes across your GitHub repositories and post both reviewers' findings as one scored review with inline comments.
- Keeps persistent application-aware agent conversations, saved engineering reports, and a reviewable problem stack.
- Saves explicit engineering preferences and feedback for later investigator, report, and improvement runs.
- Provides a local dashboard and an optional private Vercel dashboard through an outbound bridge.

Repairs do **not** merge, deploy, or run production migrations. Automatic diagnosis, automatic repairs, and firewall blocking are separate settings and are disabled in the example configuration.

Use the [workflow and recovery guide](docs/workflows.md) to see who handles each step and what to do
when a job stops. The [incident response guide](docs/configuration.md) covers monitoring setup,
repair eligibility and verification in production.

## Dashboard

The incident queue keeps the original evidence, service status and next actions
in view. A collection gap is shown separately from a confirmed failure. The
[dark overview](assets/readme/overview-dark.png) and [mobile incident view](assets/readme/incident-mobile.png)
show the same workflow at different screen sizes. All screenshots use fictional data.

![OpsWatch incident queue with a checkout outage selected and a separate billing collection gap](assets/readme/incidents.png)

## How it fits together

| Component | Responsibility |
| --- | --- |
| Local monitor | Collect checks, maintain incidents, and deliver alerts |
| SQLite store | Keep recorded checks, redacted evidence, delivery state, and repair jobs |
| Hermes / Codex | Diagnose evidence and investigate code in a bounded workflow |
| Repair worker | Run repository checks and publish validated changes as draft PRs |
| Review worker | Review PRs, deliver opted-in comments and run private repository scans |
| Agent Studio worker | Process durable chat, reporting, and improvement jobs with pinned evidence and preferences |
| React / TanStack | Route the workspace, manage server state, and render monitoring and agent interfaces |
| FastAPI dashboard | Serve the compiled frontend and protected monitoring, repair, and Studio APIs |
| Cloud bridge | Publish redacted snapshots and process supported dashboard commands |
| Vercel dashboard | Display the relay snapshot and queue commands back to the local worker |

The cloud dashboard does not collect production signals or execute repairs. Provider credentials and operational database connections stay with the local processes.

## Run locally

Requirements:

- Python 3.12+ and [uv](https://docs.astral.sh/uv/).
- Node.js 22.12+ for the React build, development server, and frontend tests.
- The provider CLIs needed for the integrations you enable. GitHub CLI and Git are needed for draft PR repairs; Hermes or Codex is needed for agent features.

```sh
git clone https://github.com/Nikola-Limpet/OpsWatch.git
cd OpsWatch
uv sync --frozen --group dev
npm ci --prefix frontend
npm run build --prefix frontend
cp config.example.yaml config.local.yaml
cp .env.example .env
```

Edit `config.local.yaml` to select the services you want to monitor. All example targets start disabled. Add credentials only to your local environment or `.env`, then check the setup:

```sh
uv run opswatch doctor
uv run opswatch check
```

`check` collects once and records incidents without sending Telegram messages or changing firewall rules. Start continuous monitoring and the dashboard in separate terminals:

```sh
uv run opswatch run
uv run opswatch dashboard
```

Open [http://127.0.0.1:8767](http://127.0.0.1:8767). The dashboard reads recorded data; opening it does not start checks or repairs. A different port can be selected with `dashboard --port 8768`.

The dashboard also runs the local Studio job processor. Agent inference starts only after an explicit
message, report, or improvement request. The cloud bridge runs the same processor when the local
dashboard is closed; a filesystem lock serializes work across processes. A standalone processor is
available with `uv run opswatch studio-worker`.

For frontend development, keep the FastAPI dashboard running on port 8767 and run
`npm run dev --prefix frontend`. The Vite development server proxies the API and favicon paths.
Rebuild the frontend before running the bundled dashboard or packaging a deployment.
For another local backend port, run
`OPSWATCH_DEV_BACKEND=http://127.0.0.1:8768 npm run dev --prefix frontend`.
Development HTML receives a fresh CSRF token from the running backend; reload it after restarting
the dashboard.

For Linux autostart:

```sh
uv run opswatch install-service
systemctl --user daemon-reload
systemctl --user enable --now opswatch
```

## Check the monitor itself

Run `uv run opswatch health` for a local summary or `uv run opswatch health --json` for a
supervisor. Both read the existing database without collecting data, sending messages or
starting jobs. `opswatch status` shows the recorded application results. A service can be down
while OpsWatch is correctly reporting the outage.

| Exit code | Meaning | What to check |
| --- | --- | --- |
| 0 | Monitoring is current | Use `opswatch incidents` for application failures. |
| 1 | Monitoring needs attention | Read the reported target IDs and check names. Verify the monitor, enabled targets and any affected worker or delivery channel. |
| 2 | Configuration or storage is unavailable | Verify the config path, local file permissions and SQLite database. |

The monitor needs a completed loop within three minutes. A one-time `opswatch check` does
not refresh this heartbeat. Collection and processing results expire after three target
intervals plus 30 seconds. The command checks configured Railway, Vercel and Sentry
coverage. It also reports recorded journal or file gaps, blocked HTTP probes, missing
Vercel health URLs and unavailable query statistics. It expects a heartbeat in the last
60 seconds for enabled repairs, automatic PR reviews and queued or running PR reviews
or repository scans. Studio work uses a 30-second limit.
It flags saved monitor settings that need a restart, unavailable standalone Telegram
commands and alerts that failed delivery or have waited over three minutes. It cannot verify that a person
received a message. JSON includes target IDs, so keep it private.

If a database writer delays deployment verification after checks are saved,
`health` flags `verification` as `deferred` after two minutes in the monitor
or immediately after a one-shot check. Open **System readiness** in the dashboard
to see how long verification has been waiting, even if the monitor is online.
If the delay is unavailable, check access to the data directory. Empty owner-only markers in the data
directory preserve the warning across restarts. A successful full verification
clears it. Let the monitor retry or run `opswatch check` after contention subsides.

If the monitor's machine sleeps or loses power, a local command cannot alert you. To use
an independent missing-heartbeat alert, set `heartbeat_url_env: OPSWATCH_HEARTBEAT_URL`
in the local YAML and store the private HTTPS ping URL in that environment variable.
The continuous monitor attempts a GET about once a minute. A missing success for three
minutes also appears in `health`. This ping reports loop progress, even during outages.

## Configure integrations

Start with [config.example.yaml](config.example.yaml) and [.env.example](.env.example). Configuration is validated before use.

- **HTTP:** choose an endpoint, expected response statuses, and an optional body assertion.
- **Railway / Vercel / Sentry:** sign in to the appropriate CLI, discover inventory, and explicitly enable the targets you intend to monitor. Use named accounts and explicit Vercel team scopes when needed.
- **PostgreSQL / Neon:** use an environment-referenced monitoring DSN. SQL checks use read-only transactions and a statement timeout.
- **Servers:** configure an SSH alias and the systemd units or Docker containers to inspect.
- **Telegram:** set the bot token, destination chat, and allowed sender IDs locally. Choose standalone polling or the existing Hermes gateway.

```sh
uv run opswatch discover --providers railway vercel sentry neon
```

Discovery uses your signed-in accounts. Review the resulting local inventory and enabled targets before starting continuous monitoring.

## Agent-assisted repairs

Map a target to a verified repository and configure the setup/check commands that establish a valid change. Enable the repair worker separately:

```sh
uv run opswatch install-repair-service
systemctl --user daemon-reload
systemctl --user enable --now opswatch-repairs
```

Start an investigation or code repair directly from incident details in the dashboard. Investigations keep their evidence, progress, and findings in Agent Studio and Agent work. Configuration and security incidents can be investigated without a repository mapping; mapped code repairs run in isolated worktrees and prepare draft PRs.

Telegram primarily delivers incident, recovery, and repair-progress notifications with links back to the dashboard. Set `telegram.dashboard_url` or `OPSWATCH_RELAY_URL` for those links. Interactive Telegram buttons are optional through `telegram.interactive_controls: true`.

The CLI is also available:

```sh
uv run opswatch fix OW-0001 --repo your-repository-id
uv run opswatch repairs
```

The local worker fixes an incident in an isolated worktree, runs the configured checks and asks
two independent Codex processes to review the validated diff. One looks for bugs and the other
checks defensive controls, code quality and test coverage. Both must pass before the
worker opens a draft PR. A failed check or reviewer feedback can use the same single
correction pass. The revised patch must pass all checks and both reviews. **Agent work**
shows what stopped an attempt and how to follow up. A blocked attempt retains its
worktree and findings.

To stop a queued or running repair locally, run `uv run opswatch cancel-repair RF-0001`
with the reference from `opswatch repairs`. A queued job stops immediately. For an active
job, wait for `cancelled` before retrying. Once publication starts, inspect the branch
and draft PR directly. Cancellation cannot undo a push.

The worker checks one recorded PR per minute in rotation. It can record a merge, closure
or reopening after checking the GitHub repository, URL, base and head branch. Read failures
leave the existing state in place. For an interrupted repair or a closed, unmerged PR,
follow the [reviewed retry procedure](docs/workflows.md#review-a-repair-before-retrying).

The worker checks the saved target selection, repository destination and cancellation state between
phases. Automatic work also requires current, repeated error evidence. A queued job created before
destination tracking is cancelled on upgrade. Confirm the mapping and queue it again if needed.
If a request becomes ineligible during a push, inspect the recorded branch before retrying.

Setup and checks use a private home directory for each job. Put dependency installation in the
configured setup commands. By default, the coding agent uses the saved Codex login and runs shell commands
with networking disabled. GitHub credentials are reserved for the controller's GitHub operations.
Use trusted repositories and commands. Setup and checks still run locally under the worker's
operating-system account, with its file access and network privileges.

Validation must leave the staged patch, branch and tracked files unchanged. Changes under
`.github/workflows/` or `.github/actions/` stop for local review because a branch push can
trigger CI before draft review. Keep [workflow permissions](https://docs.github.com/en/actions/reference/security/secure-use)
narrow even for ordinary application patches. The controller pushes one commit containing
the validated tree on the original base. The draft describes the incident
reference and check count. Review the detailed summary and command list locally before merging.

### Open a thread in T3 Code Nightly

On the local dashboard, open **Agent work** or **Agent reviews** and choose **Coding**,
**Bug review** or **Quality & security** under **Open in T3 Code Nightly**. The browser
may ask to open the desktop app. Each batch and citation retry opens a new thread.
The latest links appear by role and round. Expand **Earlier calls** for previous
threads. Only calls with a recorded destination have a link.

For desktop routing, install Nightly’s bundled CLI at `~/.t3/bin/t3` and keep the app
running. Set `OPSWATCH_CODING_BACKEND=t3-nightly` on the repair worker for coding.
Set `OPSWATCH_NIGHTLY_REVIEW_PROJECT` to the ID of a dedicated empty Nightly project
on both workers for reviews. Nightly requires a same-repository PR authored by
the signed-in GitHub account. Every commit, including the head, must list only
that account as author. Missing or potentially truncated history (100 or more commits)
blocks the desktop review before a review slot is charged. These checks use GitHub
attribution and do not establish the authenticity of an unsigned commit. For
collaborator PRs, leave the project variable unset to use the read-only Codex
reviewer. Restart affected workers when idle.

For stronger protection, set `repair.require_signed_commits: true` in the local YAML
and check the mode with `opswatch doctor`. This requires every commit sent to a Nightly
PR review or checked out for a PR fix to have a personal signature verified by GitHub
for the signed-in account. The default is author attribution only.
See [signature requirements and unsigned follow-ups](docs/workflows.md#require-signed-pr-inputs).

Nightly runs with full desktop access and retains prompts in thread history. The
diff-only review instructions do not enforce a read-only sandbox. A worker timeout
or cancellation can leave the desktop turn running. Check its thread before retrying.
The cloud dashboard does not receive these thread links.

## Pull request reviews

Open **Agent reviews** at `/reviews` to request a review, inspect findings or check GitHub
delivery. Paste a GitHub PR URL in **PR number** to fill in the repository and number.
Click **Queue review** to start. Once reviews exist, the form folds under **Review a pull
request** so results come first. Choose **Needs attention**, then filter by severity,
category or text. **Copy fix brief** copies the displayed findings and reviewed commit for
a coding agent. It starts no work. On a review that requested changes, **Fix and push to PR**
starts a local agent that fixes the findings and pushes one commit to the PR branch — see
[how it works and what it refuses](docs/workflows.md#fix-a-reviewed-pr). **Set up another
review** fills in the form for a fresh review of the latest revision.

The quality reviewer checks access control, data handling, and build and dependency
changes in the visible diff. Local filtering flags possible credential material before
inference. For coverage beyond the PR diff, run a [repository security scan](#repository-security).

The dedicated worker needs signed-in GitHub and Codex CLIs on this machine. Run
`uv run opswatch review-worker` in a terminal or install the Linux user service below.
If upgrading from a combined worker, [restart the updated repair service first](docs/deployment.md#upgrade-the-local-workers).

```sh
uv run opswatch install-review-service
systemctl --user daemon-reload
systemctl --user enable --now opswatch-reviews
```

Manual requests never post to GitHub. To review new PRs and new pushes to open PRs across
your own repositories, replace `YOUR_LOGIN` with the signed-in GitHub username. Include
`--post-comments` only if you want a GitHub review with both reviewers' findings and inline comments.
Account mode includes accessible private repositories. OpsWatch filters each file locally
before either agent sees it. Both agents review all eligible changes in batches of up to
128 KiB each. The dashboard and GitHub comment show coverage and identify how many files
or lines need manual inspection. Fully hidden, unverified or oversized diffs stay local.

```sh
uv run opswatch auto-reviews on --account YOUR_LOGIN --post-comments
uv run opswatch auto-reviews status
uv run opswatch reviews
```

Activation records existing PRs without reviewing them. The worker checks every two
minutes while online. By default, manual and automatic requests share four PR reviews
per rolling 24 hours. One PR revision uses one slot and two Codex calls per batch.
By default a request can use 16 batches and one extra call to correct an invalid citation,
up to 33 calls in total. Larger requests stop before inference. Excess automatic requests
wait for capacity. Run
`uv run opswatch auto-reviews off` to stop discovery and pending comments. See the
[review workflow](docs/workflows.md#review-code-on-this-machine) for mapped repositories,
drafts, revision checks and delivery retries.

### Compare local outcomes

Open **Compare local outcomes** in Agent reviews or run `opswatch outcomes --days 7`
to compare the last week with the previous week. Use `--days 30` for two 30-day
windows or `--json` for the numbers. **Review time and usage** shows the breakdown
for each measured request.

- Queue time runs from request to final claim, including quota waits and earlier
  GitHub read retries. Runtime covers the last attempt. Request to findings ends
  at the revision-checked verdict, before GitHub delivery. Request to GitHub
  receipt measures the time from queueing to recording a confirmed post, including
  retries. It also works with older outbox records that have consistent timestamps.
- **Why reviews stopped** counts each blocked or interrupted request once.
  `reviews.stopped_by_reason` uses fixed categories such as `timeout`, `rejected`,
  `superseded` and `over_budget`. Older rows can identify some worker messages.
  A started review that was blocked without an error is inconclusive. The
  comparison never reads the reviewer replies to guess a reason.
- In **Filter agent reviews**, use **Stopped** for blocked or interrupted requests,
  **Limited coverage** for finished reviews with omissions or masked lines, or
  **Lockfiles omitted** to find dependency changes that need a scan. **Files
  omitted** in the comparison counts each file once per finished review that
  recorded file totals. A file included in several revisions counts each time.
  Older omissions without a recorded reason are unclassified.
- **Calls by requested model** groups measured calls and their reported tokens
  in `reviews.by_model`. Private aliases and older calls with no recorded model
  share the unattributed group. A request stopped before the first call adds
  no model usage.
- Each timed call measures how long the worker waited for one reviewer, including
  setup, validation and failed attempts. Use the mean and slowest call to spot
  delays even when Nightly has no token receipts. Reviewers run in parallel, so
  their times can overlap. The mean excludes calls without timing data.
  **Calls on stopped reviews** counts every call on a blocked or interrupted
  request, including calls that succeeded before the review stopped.
- Token counts come from [Codex CLI completion events](https://developers.openai.com/codex/noninteractive).
  Cached input is part of total input. Missing or ambiguous receipts, including
  Nightly calls, stay unmeasured. Check the number of reporting calls before
  comparing totals. Tokens per review include input plus output once for each
  finished review where every call reported usage. Prompt bytes describe input
  size only. No billing estimate is made.
- Choose **Needs rating** under **Finding rating** to work through the local
  findings that still need a decision. Mark each one **Confirmed** or **False
  positive**. Select the same rating again to clear it. **Copy fix brief** uses
  the visible findings. **Fix and push to PR** checks the entire review.
  Ratings never change the verdict or start a fix.
- Precision is the fraction of rated findings you confirmed. Check the sample
  size before comparing periods. Unrated findings are excluded, and corrections
  update the original review period. In JSON, `ratings.rated` is the sample size
  and `ratings.precision` is a fraction or `null` when nothing is rated.
- Counts reflect retained records. Jobs use the request date and scans use their
  last update. A merge only counts as a verified recovery after deployment and
  observation. Time saved and real-world accuracy require separate evidence.

`opswatch health --json` includes `review_metrics` once
a PR review finishes. Totals cover up to 1,000 recent requests, including blocked
requests. Divide `elapsed_ms` by `reviews` for mean worker time including GitHub
reads. `batches` and `calls` count attempts, including failed reviewer calls.
`citation_retries`, `citation_successes` and `over_budget` count extra attempts,
accepted corrections and batch-limit rejections. `timed_queue` and `usage_calls`
are the sample counts for queue time and tokens. Review measurements and ratings
stay in local SQLite and are omitted from comments and the cloud relay. No CLI
event logs or prompts are saved with the measurements.

## Repository security

Open **Agent reviews → Repository security**, choose a repository and click **Scan repository**.
The review worker scans the configured base branch, or the default branch for an owned
repository. With two or more scanned repositories, **Scanned repositories** lists them by
critical and high findings first. Choose **Scan history** to compare runs. The URL keeps the
open tab and scan, so a link reopens the same view. Filter findings by severity, category,
package, advisory ID, file path or availability of a fixed version. A scan uses no Codex
calls or PR review slots. It never posts to GitHub or starts a repair.

On the Linux worker, install Git, Bubblewrap, util-linux and a verified static
[Trivy binary](https://trivy.dev/docs/latest/getting-started/installation/) on the worker's
PATH or beside its Python executable. The integration was tested with Trivy 0.77.0.
Run `opswatch doctor` to check the tools and advisory date. **Workflow** links directly
to the latest high or critical findings, interrupted jobs and incomplete scans.
Refresh the public advisory data before first use and when it ages. From the OpsWatch checkout,
run these commands to check the latest local commit.

```sh
uv run opswatch scan-db
uv run opswatch scan-repo .
```

For optional daily updates on Linux, run `opswatch install-scan-db-timer`, then
`systemctl --user daemon-reload` and `systemctl --user enable --now opswatch-scan-db.timer`.
The installer only writes the user units.

When a PR review omits a lockfile, **Copy scan command** gives you
`opswatch scan-repo . --commit FULL_SHA`. Run it in a local clone containing that commit.
It reads the exact committed files without fetching, switching branches or touching your edits.
The command fails if the commit is missing. A queued scan uses the configured branch
or default HEAD and may check a different revision.

Local path scans print a report without needing a monitor configuration. For machine-readable
results use `opswatch scan-repo /path/to/repo --json`. Exit status 0 means no findings in the
completed checks, 1 means findings, and 2 means partial coverage or failure. Inspect findings
even on exit 2. To queue a configured GitHub repository instead, use
`opswatch scan-repo --repo your-repository-id`, then read `opswatch scans` or
`opswatch scans SC-0001`. See [coverage and privacy](docs/workflows.md#scan-a-whole-repository)
for exclusions, limits and how to handle a partial result.

## Agent Studio and engineering workflow

**Agent Studio** has persistent, scoped sessions. Choose the whole workspace, a project, or an
individual service, then use the investigator, report, or improvement role. Each run records its
redacted application context, source references, workflow preference revision, and job status.
Conversations survive navigation and worker restarts. **Retry job** creates one new request
with fresh evidence for a failed or interrupted job. A report keeps its original date range.
The engine uses the configured Hermes or Codex backend.

### Investigation credentials

Diagnoses and Studio jobs start with a limited environment. Codex uses its saved CLI login
or `CODEX_API_KEY` and starts in an empty temporary directory. See the
[Codex authentication guide](https://learn.chatgpt.com/docs/non-interactive-mode#authenticate-in-automation).
Hermes must support `chat --quiet --query-file -` to receive prompts through standard input.
OpsWatch does not fall back to putting a prompt in the process arguments.
Hermes uses its saved provider login or the selected provider's supported environment
variables. For custom OpenAI-compatible endpoints it receives `OPENAI_BASE_URL` and
`OPENAI_API_KEY`. OpsWatch rewrites its dedicated Hermes profile's `config.yaml` on
each run. Keep your settings outside that generated file. The full list of forwarded
variables is in [investigation_environment](src/opswatch/agent.py).
Arbitrary environment variables, including proxy settings, are no longer inherited.

Keep model credentials separate from monitoring credentials. When a variable is also
configured for monitoring, OpsWatch leaves it out of the investigation environment.
Environment filtering does not isolate files accessible to the same operating-system
account. Run the worker under a dedicated account if it needs a separate trust boundary.

### Sessions and reports

The chat interface integrates the MIT-licensed [assistant-ui](https://github.com/assistant-ui/assistant-ui)
React runtime and primitives. OpsWatch owns its session history and message storage. No hosted chat
account is required. [TanStack Router](https://tanstack.com/router) handles navigation, Query manages
server data, Table supports service tables, and Form supports preference editing.

**Workflow** shows where every open incident stands and the next decision for each one. See the
[workflow guide](docs/workflows.md) for its stages. Within a session, agents reason in this order:

1. **Evidence:** identify affected services, timestamps, recorded failures, and missing observations.
2. **Hypothesis:** state a possible cause separately from confirmed facts and identify what could disprove it.
3. **Plan:** propose a focused change, its scope, risks, and a rollback. Start code repairs explicitly through the existing repair workflow.
4. **Verify:** run meaningful checks and record actual results. A draft PR does not establish production recovery.
5. **Report:** save the findings, open questions, next actions, and source references.
6. **Learn:** propose recurring reliability work and review whether the approach matched the owner's preferences.

Edit principles, preferred technology stack, review focus, verification habits, and notes in
**Workflow**. Preference saves use revisions so one browser cannot silently overwrite another.
Helpful/unhelpful feedback is retained for later runs. It does not silently rewrite the owner's rules.

**Reports** generate saved, scoped day/week/custom-window reports from retained evidence. Latest
check samples cannot establish historical uptime or latency trends; the report context says so.
**Improvement agent** runs propose problems with priority, evidence, and validation criteria. Review
proposals in **Workflow**, then accept, dismiss, start, or finish them explicitly.

The engineering guidance comes from the MIT-licensed [pstack plugin](https://github.com/cursor/plugins/tree/main/pstack)
by Lauren Tan. OpsWatch vendors a pinned revision of its investigation, bug-fix, feature,
refactoring, performance, and reflection playbooks plus seven engineering principles. Choose a
playbook when creating a session. Incident investigations select one by incident type. Workflow
shows when each playbook applies, its adapted steps, source revision and sync date.
See [how to update the playbooks](docs/workflows.md#keep-the-agent-playbooks-current).
Each job pins the complete selected source with its context. Cursor-specific orchestration and
model defaults are reference material; the local engine reports only work it actually performed.
Reflection produces proposals for review and does not edit global skills automatically. The
vendored source and its license are in `src/opswatch/workflow_sources/pstack/`.

Studio actions use the same-origin CSRF token and request UUID. Cloud requests enqueue bounded local
actions; model inference never occupies a serverless request. Session history pages and report
details travel through the existing command relay when requested. Credentials and raw local
configuration are excluded from the evidence document.
Relay history pages are temporary transport results; durable sessions, reports, and proposals stay
local. Completed read results expire after ten minutes, while mutation receipts retain their
idempotency guarantees.

## Optional Telegram commands

When the Hermes integration is configured:

| Command | Purpose |
| --- | --- |
| `/opsstatus` | Current application and monitor status |
| `/incidents` | List incidents |
| `/incident OW-0001` | Inspect recorded evidence |
| `/diagnose OW-0001` | Request a diagnosis |
| `/fix OW-0001` | Start a mapped repair attempt |
| `/repairs` | List repair jobs |
| `/repair RF-0001` | Inspect a repair attempt |
| `/cancelfix RF-0001` | Request cancellation before publication |
| `/queries` | Inspect measured query evidence |
| `/opshelp` | Available commands |

The plugin is in [scripts/hermes-plugin](scripts/hermes-plugin). Telegram buttons and dashboard controls use the same underlying incident and repair records.

## Optional private cloud dashboard

The repository includes a Vercel entrypoint at [api/index.py](api/index.py). A dedicated PostgreSQL relay stores redacted dashboard snapshots and supported commands. The local bridge makes outbound requests, so the monitor does not need an inbound public tunnel.

See [the deployment guide](docs/deployment.md) for environment variables, relay initialization, Git deployment, and bridge setup. Keep authentication enabled on every dashboard deployment. Publishing this repository does not make a monitoring workspace public.

## Development

```sh
uv sync --frozen --group dev
npm ci --prefix frontend
npm run typecheck --prefix frontend
npm test --prefix frontend
npm run build --prefix frontend
uv run pytest -q
uv run ruff check src scripts tests api
uv run ruff format --check src scripts tests api
```

After building, run `npm run smoke --prefix frontend` with Chrome installed. If Chrome
is absent, the test uses a matching Playwright Chromium installation. To provision
that fallback, run `cd frontend && npx --no-install playwright-core install chromium`.
The test exercises all nine routes with empty data, populated data and disconnected
workers, in light and dark themes at desktop and phone widths. The 108 journeys
check keyboard focus, text contrast, overflow, browser errors, unexpected requests
and the production content security policy. They run axe-core on pages and open
panels, failing on serious or critical violations. These automated checks complement
manual keyboard and screen reader testing. All responses come from temporary fixtures. CI also runs
the staged relay in a fresh Python environment with only the pinned runtime packages.

Tests use temporary data and isolated fixtures. PostgreSQL relay integration tests are skipped unless `OPSWATCH_TEST_DATABASE_URL` points to a dedicated test database. Do not use a production database for tests.

| Path | Contents |
| --- | --- |
| `src/opswatch/` | Monitoring, incidents, notifications, agents, and repairs |
| `frontend/` | React, TypeScript, shadcn/ui, TanStack, assistant-ui, and frontend behavior tests |
| `src/opswatch/dashboard_assets/` | Compiled React application and bundled fonts |
| `src/opswatch/studio.py` | Durable conversations, evidence, reports, problems, preferences, and worker |
| `api/` | Vercel dashboard entrypoint |
| `scripts/` | Cloud bundle builder, event sender, firewall helper, and Hermes integration |
| `tests/` | Monitoring, repair, cloud, privacy, and UI behavior coverage |

The dashboard serves DM Sans and Geist Mono locally. See the [interface guide](DESIGN.md)
for the theme and incident workflow. The [bundled notices](src/opswatch/dashboard_assets/web/assets/THIRD-PARTY-LICENSES.txt)
include font and component licenses. Geist retains its [original license](src/opswatch/dashboard_assets/FONT-LICENSE.txt).

## Practical limits

Agent diagnoses and Studio jobs share the configured `agent.max_per_hour` budget, which defaults to six runs per rolling hour. Studio requests wait in the saved queue when it is used and resume automatically when capacity returns. Failed provider attempts still count toward the budget. Increasing the limit permits more model calls.

Monitoring stops when the machine running it sleeps, disconnects, or shuts down. Use an always-on host and an external missing-heartbeat alert if continuous coverage matters. Provider polling and bounded log windows cannot guarantee capture of every event on busy applications.

**Quiet** means 15 minutes elapsed since the last matching failure and the configured number of consecutive polls confirmed coverage. Railway requires both HTTP and runtime logs. A missing, malformed, or capped page interrupts confirmation. After a cap, the next log poll retries the full 15-minute window. Earlier gaps can still contain lost events.

Signed push events and failures seen through both push and polling stay open because a poll cannot confirm that a push producer is still sending events. Check the producer separately. The original failure and the latest recovery observation are stored separately in the incident evidence. Use fresh production checks to verify a deployed fix. A quiet stream or a draft PR alone cannot confirm recovery.

## Project direction

I am using this project to improve my own development and operations workflow. The workspace now
keeps conversations, reports, preferences, and recurring reliability proposals together. Further
work includes stronger deployment correlation and production verification after reviewed fixes.
Issues and suggestions are welcome, but there is no support commitment or fixed roadmap.
