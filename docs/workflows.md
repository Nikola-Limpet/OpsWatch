# OpsWatch workflow and recovery

Start in **Workflow**. Selecting a stage shows who acts, what they produce and where to
inspect the result. The guide has no side effects. Saved preferences apply to future jobs.

## From a signal to a verified result

| Stage | Who acts | Evidence to look for | Next decision |
| --- | --- | --- | --- |
| Evidence | Monitor | Latest check time, original failure and any missing sources in **Incidents** | Restore access first if collection failed. A working health URL can coexist with missing logs. |
| Hypothesis | Investigator | A saved conversation with sources, likely cause, uncertainty and a verification step | Check the evidence. A Studio conversation cannot edit or deploy code. |
| Plan | Repair worker | For a mapped code incident, an isolated branch with checks and a draft PR, or a reason work stopped | Inspect the diff and failing check. Security and coverage incidents require operational review. |
| Verify | Owner and monitor | Passing checks, the deployed revision, a repeat of the affected operation and fresh observations in **Projects** | Confirm recovery with the relevant source. A quiet log interval alone is insufficient. |
| Report | Report agent | A saved **Reports** entry for the selected scope and time window, with sources and coverage limits | Check dates and missing sources. The latest check cannot establish past uptime. |
| Learn | Improvement agent | Evidence-backed proposals and validation criteria in the **Workflow** problem stack | Review each proposal. A status change records a decision without creating a repair. |

The default configuration leaves automatic repair and diagnosis off. When enabled, they
have separate eligibility rules. A warning's first escalation to critical can trigger a
diagnosis within the existing budget and cooldown. In Telegram's important mode, warnings
that clear before the configured delay remain available in the dashboard.

## Review code on this machine

The local repair worker processes one job at a time and gives queued fixes priority.
When the machine sleeps or the worker stops, queued work waits. The two review processes
run concurrently in separate temporary directories. They use the configured repair model,
or the selected agent model when no repair model is set. Inference sends the diff and
relevant context to the Codex provider. Only enable repositories you can share with it.

**Incident repairs.** From **Database queries**, follow a matching incident link to inspect
its recorded evidence. Viewing a sample never executes SQL. From **Incidents**, request a
fix for an eligible service. The worker runs configured checks before review. Both reviewers
see the same staged diff, recorded failure, check count and saved Workflow preferences
for principles, review focus and verification. They do not see each other's findings.
**Agent work** shows both verdicts and the original repair commit when published.

A change request gives the coding agent one opportunity to address the findings.
The revised patch must differ from the first one and pass the entire check and review
sequence again. An incomplete review, invalid response, timeout, check failure or unresolved
finding stops publication. An attempt uses at most two coding calls and four reviewer calls
under the existing repair job limit. Each call uses `repair.timeout_seconds`.
Review the draft and CI results yourself before merging. Confirm recovery after rollout.

**Existing pull requests.** In **Agent work**, choose a mapped repository and enter an open
PR number, or start from a repair's PR link and confirm the prefilled form. The CLI equivalent
is `opswatch review-pr 42 --repo your-repository-id`. Read the result with `opswatch reviews`.
The configured base branch must match. The worker checks the PR identity, open state and
both commit IDs around the diff fetch and after the reviews. If they change, request a fresh
review. The recorded verdict applies only to the displayed revision.

**Automatic PR reviews.** Discovery starts disabled. Run `opswatch auto-reviews on`
on the machine running the repair worker. The worker saves the activation time locally
and checks GitHub every two minutes. Repeating the command preserves the original time.
It checks open PRs created since activation in repositories mapped to enabled services,
on their configured base branches. A new draft becomes eligible when marked ready.
When the machine reconnects, the worker catches up on eligible PRs that are still open.

The worker queues the oldest eligible PRs first. Each repository and PR number gets one
automatic review. A prior manual request counts, and later pushes need a manual re-review.
Automatic and manual requests share `repair.max_reviews_per_day`, which defaults to four
per rolling 24 hours including failed attempts. New PRs beyond the limit remain eligible
on later scans. These reviews never post to GitHub, execute PR code or start a fix.

Check **Agent work** for results and scan warnings, or use `opswatch auto-reviews status`.
If a GitHub read fails before review, the worker retries the same automatic request for
up to 24 hours. A restart can resume an interrupted fetch. Once reviewers have started,
an interrupted job needs a manual re-review. Run `opswatch auto-reviews off` to stop
discovery and withdraw queued automatic requests. Manual reviews remain available.
Turning discovery back on starts a new interval.

Both paths require a readable text diff no larger than 128 KiB. Binary changes or content
that would be masked by the secret filter require manual inspection. Reviewers only see
the supplied changes and context. Verify behavior outside that scope separately.
The worker loads its [bundled skills](../src/opswatch/skills/) directly. For interactive
Codex use, copy each skill folder into `$CODEX_HOME/skills` or `~/.codex/skills`.

## When work stops moving

For a source installation with the standard local configuration, start with read-only checks.

```sh
uv run opswatch health --json
uv run opswatch status
uv run opswatch repairs
systemctl --user is-active opswatch opswatch-repairs opswatch-cloud-bridge
```

Use your installed release's executable if it differs from the checkout. Supply
`--config /path/to/config.yaml` before the subcommand for a custom configuration.
Keep diagnostic output private.

| Symptom | What to check |
| --- | --- |
| Monitor online, Studio heartbeat stale | Verify the local dashboard, cloud bridge or standalone Studio worker. Each can host Studio. A local lock permits one claim at a time. The embedded worker restarts after an unexpected exit, starting at two seconds and backing off to one minute. |
| Waiting for the hourly budget | Check the next slot in Studio. Diagnoses and Studio share a rolling limit. Queued work resumes automatically. Failed provider calls and cancelled calls that started still count. |
| Waiting for a conversation or report | A saved record is a read. After a minute the UI offers a retry. A read never starts inference. Check the bridge if all records are slow. |
| No confirmation after a save | Refresh the saved record before trying again. A leased command may finish after expiry. A late receipt can confirm it without repeating the operation. |
| Invalid settings or a restart warning | Correct the saved file. Studio rechecks settings before each claim. The monitor reloads enable flags and project grouping. Restart it after changing destinations, adding targets or changing other startup settings. |
| History or evidence missing | Inspect the local record. Damaged jobs are isolated and marked failed. Unreadable history stays on disk. Large cloud snapshots may omit older observations. |
| Telegram unavailable | Check the configured bot connection and delivery state. Standalone Telegram setup and delivery are retried independently of the monitoring loop. |
| Recovered security detection | OpsWatch kept the detection when the incident could not be saved. Check the local audit log for any firewall action. Recovering an alert never runs a firewall command. |

Check for running repairs and agent calls before restarting a service. Shutting down
a worker during a call can interrupt that job. The cloud dashboard cannot restart a
local process. If all services go offline together, check host power, network access and
the [external heartbeat](../README.md#check-the-monitor-itself).

## Retry a Studio job

1. Open the failed or interrupted request. Check the saved reason, scope, source age,
   provider access and available budget. Resolve any configuration issue first.
2. Select **Retry job** once. The new job keeps the question, role and scope. A report
   uses the original time window. An improvement review retains its source report.
   OpsWatch captures new monitoring evidence and links both attempts.
3. Follow the new job. Two tabs retrying the same failure get the same attempt. Cancelled
   jobs cannot be retried. If a newer request already covers the work, open that result.
   A damaged request may require a new session.

The worker retries a busy database save without reissuing the model request. Long text
has a visible truncation notice when it reaches storage or transport limits. Invalid
structured improvement output fails without adding proposals.

## Review a repair before retrying

Read the **Agent work** entry and check the retained branch, worktree, repository mapping,
original evidence and any existing PR. A failed validation takes priority over an agent's
summary. Fix the blocker before requesting another attempt. Automatic repairs suppress
a recurring error when a changed deployment cannot be established.

After inspection, an owner can request a new attempt locally for a verified
pre-publication interruption, a blocked or cancelled attempt with no publication,
or a confirmed closed, unmerged PR. Use the newest job ID even if a previous
reviewed retry failed validation.

```sh
uv run opswatch retry-repair RF-0001 --reviewed
```

Replace the example ID with the inspected job. A new attempt uses a new branch and counts
against the repair limit. The old record and worktree stay available. OpsWatch refuses
ambiguous publication, open or merged PRs, unverifiable destinations and ineligible
incidents. Each earlier PR in the retry chain must still be closed and unmerged when
you request a retry, before push and before PR creation. If a push may already
have taken place, inspect the remote branch directly. The worker never merges or deploys
the repair.
