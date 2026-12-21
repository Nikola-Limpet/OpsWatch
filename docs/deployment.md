# Private dashboard deployment

The monitor, repair worker and PR review worker run locally. Vercel runs the private
dashboard relay. Keep GitHub and Codex credentials on the worker machine. A dashboard
deployment alone cannot start a worker or enable GitHub comments.

## Vercel configuration

Connect the repository to your existing Vercel project and use the repository root as its Root Directory. Select the Other framework preset. The committed `vercel.json` routes dashboard requests to `api/index.py`, includes the UI assets, and excludes local runtime data and development artifacts. Python is pinned to 3.12.

The build command installs `frontend/package-lock.json` with `npm ci` and compiles the React app
into `src/opswatch/dashboard_assets/web`. FastAPI serves that build and the protected relay API.
Node.js 22.12+ is needed during the build; the deployed relay remains a Python application.
The explicit `public` output contains only `robots.txt`. Application HTML stays inside the Python
function so FastAPI can inject its CSRF token; frontend sources and Node dependencies are excluded
from the function bundle after compilation.

The current configuration uses Singapore (`sin1`). If you deploy your own instance, choose a suitable region near the dedicated relay database.

The relay uses the exact runtime versions in `requirements.txt`. The manual bundle
copies the same validated manifest. After an intentional dependency update, generate
the pins from the frozen environment on Linux with CPython 3.12. Review the diff
before committing it.

```sh
uv sync --frozen --group dev
uv run --frozen python scripts/relay-requirements.py > requirements.next &&
  mv requirements.next requirements.txt
uv run --frozen pytest -q tests/test_cloud_bundle.py
```

CI checks for missing, modified and extra dashboard assets after building. A second
job verifies a pinned Trivy archive, refreshes public advisories, runs an isolated
fixture and scans the checked-out commit. Findings, failed scans and partial coverage
fail this job. Only totals and coverage warnings appear in the CI log. Use
`opswatch scan-repo . --refresh-db` at that commit for local details.

Configure these as sensitive environment variables on the dashboard project:

| Variable | Purpose |
| --- | --- |
| `OPSWATCH_RELAY_DATABASE_URL` | PostgreSQL connection for the dedicated relay |
| `OPSWATCH_RELAY_BRIDGE_TOKEN` | Authenticate the local bridge |
| `OPSWATCH_RELAY_CSRF_TOKEN` | Stable, distinct browser action token |

Use different values for the bridge token and CSRF token. Keep provider credentials, monitoring DSNs, and Telegram credentials out of the Vercel project. Preserve Vercel Authentication for all deployments and any existing firewall restrictions.

Configure Production to deploy from `main`. Other branches can produce protected Preview deployments. Preview deployments need their own initialized relay database and matching environment variables if they will be exercised as a separate workspace; never silently point an experimental instance at production.

Vercel's Git integration deploys repository commits. No Vercel API token needs to be stored in GitHub Actions. The included GitHub workflow runs tests, lint, formatting, and UI behavior checks; it does not change production resources.

## Check relay access

For a private dashboard, include production domains in
[Vercel Deployment Protection](https://vercel.com/docs/deployment-protection).
Standard Protection excludes production domains. A CSRF token protects a browser action
only after the viewer has been authenticated.

Before starting the bridge or changing its destination, configure `OPSWATCH_RELAY_URL`
and run `uv run opswatch safety --check-relay`. The bridge checks the same two paths
before its first upload and again when the last successful check reaches 60 seconds.
Each anonymous GET to `/` and `/api/snapshot` uses an independent client without cookies,
bridge credentials, environment proxies or the [automation bypass header](https://vercel.com/docs/deployment-protection/methods-to-bypass-deployment-protection/protection-bypass-automation).
It follows no redirects and reads no response body.

Both paths must return **401 or 403**. If an HTTPS gateway redirects to a recognized
absolute HTTPS sign-in path, OpsWatch makes one fresh anonymous request to the **original path** with
`Accept: application/json`. It never visits the sign-in URL or sends the challenge cookie.
Vercel's SSO endpoint requires a 302, the exact host and path, a matching return URL
and a single nonempty nonce. The second request must itself return 401 or 403.
The report shows the initial redirect status
in `relay_dashboard_challenge` or `relay_snapshot_challenge` when that happens.
For any other result the bridge pauses uploads and command
polling. Check `uv run opswatch health --json` locally for the reason. Run
`uv run opswatch safety --check-relay --json` to see the separate HTTP status codes in
`controls.relay_dashboard` and `controls.relay_snapshot`. Repeat with
`OPSWATCH_RELAY_URL` set to the preview origin before promoting a deployment. The report
omits origins, cookies, headers, redirects and response bodies.

| Status | What to do |
| --- | --- |
| `relay_access` | An anonymous request succeeded. Protect the affected deployment and check for unintended access to previous snapshots. |
| `relay_login_redirect` | Configure the sign-in gateway to return a denial to unauthenticated bridge probes. A redirect alone cannot establish access control. |
| `relay_unverified` | Check the destination, TLS, network and response status. The bridge retries on the next poll. |

After anonymous success, the bridge rejects commands whose expiry could place them
in the exposure window, including after restart. Allow for 30 seconds of clock skew
when retrying a fresh action after protection returns. Check the local result first.
Pausing sync cannot retract an existing snapshot. Check every production and preview
domain separately. The bridge only tests its configured origin from the worker.

## Initialize the relay

Provision a dedicated PostgreSQL database. Initialize its relay tables once from a trusted local environment with the relay DSN supplied privately:

```sh
uv run python -c 'import os; from opswatch.cloud_store import PostgresRelay; PostgresRelay(os.environ["OPSWATCH_RELAY_DATABASE_URL"]).initialize()'
```

Initialization creates only OpsWatch relay tables. Do not point this command at an application database.

## Connect the local bridge

Configure these on the machine running the monitor:

| Variable | Purpose |
| --- | --- |
| `OPSWATCH_RELAY_URL` | Dashboard HTTPS origin, without a path or query |
| `OPSWATCH_RELAY_BRIDGE_TOKEN` | Same bridge token configured on Vercel |
| `OPSWATCH_RELAY_BYPASS_TOKEN` | Vercel automation bypass token for the bridge, when authentication requires it |

The bypass token is sent as a request header, never in a URL or browser bundle. It remains local. The browser still signs in normally.

```sh
uv run opswatch install-cloud-service
systemctl --user daemon-reload
systemctl --user enable --now opswatch-cloud-bridge
```

The bridge publishes snapshots every 30 seconds and polls for commands every 10 seconds.
For 30 seconds after a command it polls every two seconds. Reads return receipts without
forcing another snapshot. A mutation makes a new snapshot due. Cloud readings become stale
after 60 seconds without a fresh publication. New control requests are rejected while the
bridge is offline. The bridge may shorten history for transport. Current checks, open
incidents and active jobs take priority. If these cannot fit, the previous snapshot goes stale.

The bridge publishes Studio summaries, processes validated Studio actions, and runs the
durable local agent job processor.
Rerun the idempotent relay initialization command above when upgrading; it adds indexes for the
active queue and temporary read results. Completed Studio history pages expire from the relay and
local transport receipts ten minutes after their request deadline. Conversations, reports, and
proposals stay in the local Studio database. Mutation receipts remain available for idempotency.
The relay stores only public display records and bounded command results. Full conversation history,
queued job evidence, preference revisions, and feedback remain in local SQLite. Older message pages
and report details are fetched through bounded read actions. Queued inference continues independently
of the browser and is not limited by the serverless request duration.

## Upgrade the local workers

Back up SQLite with its backup API, retain the previous runtime and let active jobs finish.
Point the local services at the same updated release, configuration and data directory.
When upgrading from a release that handled PRs inside `opswatch-repairs`, **restart the
updated repair worker before starting the review worker**. Otherwise two processes can
consume the same PR queue.

For the first upgrade from the combined Linux service, run these commands from the updated
checkout. The installer records the current executable, config path and search path. Make
sure the service user has access to the signed-in `gh` and `codex` CLIs.

```sh
uv run opswatch install-review-service
systemctl --user daemon-reload
systemctl --user restart opswatch-repairs
systemctl --user enable --now opswatch-reviews
```

For later upgrades, restart the existing review service after updating its executable.
Restart the updated monitor, local dashboard and bridge. Verify fresh worker heartbeats
and check `uv run opswatch auto-reviews status` before deploying the matching dashboard.
The previous mapped setting persists. [Account coverage and GitHub comments](workflows.md#choose-automatic-review-coverage)
require explicit activation on the local machine. Account coverage includes private repository
names and review findings in protected snapshots. Keep relay access restricted.

## Verify a deployment

1. Confirm Vercel reports the deployment as Ready.
2. Sign in to the protected dashboard and check that recorded health and worker status are current.
3. Inspect incident evidence, project groups and **Agent work** without starting a repair.
4. In **Agent reviews** (`/reviews`), check the review worker, scan scope and comment setting.
   Compare with the local dashboard and [recovery guide](workflows.md#when-work-stops-moving).
5. Check local bridge logs if readings remain stale:

```sh
systemctl --user status opswatch-cloud-bridge
journalctl --user -u opswatch-cloud-bridge -n 30
```

## Optional allowlisted CLI bundle

For manual deployments, the existing builder creates a minimal source bundle under the ignored `data/` directory:

```sh
npm ci --prefix frontend
npm run build --prefix frontend
python scripts/build-cloud-dashboard.py
```

Link and deploy the printed directory to the intended Vercel project. The builder copies only the relay modules, dashboard assets, runtime requirements, and Vercel configuration. It does not copy the local configuration, SQLite database, provider sessions, or `.env`.

## Public repository boundaries

Local `.env` files, configuration, discovery inventories, databases, worktrees, Vercel links, live screenshots, saved dashboard HTML, and internal work notes are ignored by Git. Keep those exclusions when adapting the project. Before adding a screenshot or incident example to an issue or README, replace operational details with synthetic data and review it manually.

References: [Vercel Git deployments](https://vercel.com/docs/git), [Python runtime](https://vercel.com/docs/functions/runtimes/python), and [function configuration](https://vercel.com/docs/project-configuration/vercel-json).
