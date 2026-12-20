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
