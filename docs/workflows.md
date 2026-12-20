# OpsWatch workflow and recovery

Start in **Workflow**. The top row counts the decisions waiting in each stage, and **Next up**
lists them with one action each. Select a stage to filter the list and see who acts there.
In that list, only **Investigate** starts work. It uses one request from the hourly agent budget.

## From a signal to a verified result

An open incident appears in one stage, the one its latest recorded work reached.

| Stage | Who acts | An incident waits here when | Next decision |
| --- | --- | --- | --- |
| Detect | Monitor | No agent has worked on it, or the monitor cannot collect its data | Investigate it. Restore access first if collection failed, because a working health URL can coexist with missing logs. |
| Investigate | Investigator | Findings are ready, or the investigation stopped | Check the evidence, then start a fix. A Studio conversation cannot edit or deploy code. |
| Fix | Repair worker | The worker stopped before opening a draft PR | Read the reason and supply the missing evidence. Security and coverage incidents require operational review. |
| Review | You | A draft PR is open, or a local review asked for changes | Inspect the diff, checks and findings. Merge it yourself. |
| Confirm | Monitor and you | The fix merged but the incident is still open | Check the deployed revision, then compare fresh checks with the original failure. A quiet log interval alone is insufficient. |
| Learn | Improvement agent | A proposal has no decision yet | Accept or dismiss it. A status change records a decision without creating a repair. |

Critical incidents come first, then the work closest to done. The order lives in `byUrgency` in
[`pipeline.ts`](../frontend/src/features/studio/pipeline.ts). The same file derives every count
from recorded jobs, so a new job needs no change to the page.

## Keep the agent playbooks current

Agents follow a playbook chosen by the kind of work. Application errors start with the bug fix
playbook, performance incidents with the performance playbook, and other incidents with the
investigation playbook. `INCIDENT_PLAYBOOKS` in
[`pstack.py`](../src/opswatch/pstack.py) holds this mapping, and Workflow displays it.

The playbook text comes from upstream and becomes part of agent prompts. A monthly GitHub
Actions job fails when the saved text differs from upstream. Workflow also asks for a check
once the text is more than 45 days old. To update it:

1. Run `python3 scripts/update-pstack.py` and read the Git diff.
2. Revise the step summaries in `src/opswatch/pstack.py` where the method changed.
3. Set `summaries_reviewed` in `sources.json` to the new revision, then run the tests.

The default configuration leaves automatic repair and diagnosis off. When enabled, they
have separate eligibility rules. A warning's first escalation to critical can trigger a
diagnosis within the existing budget and cooldown. In Telegram's important mode, warnings
that clear before the configured delay remain available in the dashboard.

## Review code on this machine

The repair worker checks its own fixes. A [dedicated review worker](../README.md#pull-request-reviews)
handles open PRs independently. Each batch runs two Codex processes concurrently in separate
temporary directories. One looks for bugs and the other checks code quality and test coverage.
They use the configured repair model, or the selected agent model when no repair model is set.
Inference sends the diff and relevant context to the Codex provider. Only enable repositories
you can share with it.

The worker screens each complete file diff locally before dividing it into batches. It
hides lines with detected secrets or email addresses. Git's `+` and `-` markers leave
decorators such as `@pytest.mark.parametrize` visible. A sensitive argument still hides
the entire line. The worker omits credential files, files with ambiguous multiline values,
private keys, binary data or unreadable text. The filter cannot recognize every possible
secret. Keep credentials out of source control.

**Partial review** means some changes still need manual inspection. The dashboard and
GitHub comment label these reviews even when the agents found no issues in the visible
code. If no reviewable changes remain, the worker skips both Codex calls and the comment.
Incident repair publication always requires complete review coverage.
OpsWatch loads its [bundled skills](../src/opswatch/skills/) directly. For interactive
Codex use, copy each skill folder into `$CODEX_HOME/skills` or `~/.codex/skills`.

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

### Review an open PR

In **Agent reviews**, choose a repository and enter the PR number. In mapped mode
you can also use `opswatch review-pr 42 --repo your-repository-id`. Manual reviews never
post to GitHub. Read the findings in **Agent reviews** or run `opswatch reviews`.

The worker verifies the changed file, addition and deletion counts against GitHub. If
GitHub returns an incomplete diff or rejects it for size, the worker tries to reconstruct
the diff from the merge base and head in a private temporary bare Git repository. It
removes temporary objects before review. It never checks out or runs PR code. Diffs above
32 MiB or with unverifiable coverage stop before either agent starts.

Both agents review every eligible batch in order. Each batch contains up to 128 KiB of
diff text. The worker keeps files and hunks together where possible, preserving source
line numbers and marking fragments of very long lines with UTF-8 byte offsets. Each
reviewer receives its own last four filtered summaries as context. **Agent reviews**
shows completed batches, changed files, excluded files and masked lines.

The worker checks the PR identity, open state, base branch and both commit IDs around the
fetch, between batches and after review. A changed revision, invalid response or process
failure stops the review. If an agent cannot assess a particular fragment, the reviewers
continue with the remaining changes. The incomplete verdict and any findings stay local.
The dashboard and combined comment show up to 20
distinct findings from each reviewer, with a count when more findings were reported.
A review cannot start a repair.

### Choose automatic review coverage

Discovery starts disabled. Run the command for the coverage you want on the worker machine.
Replace `YOUR_LOGIN` with the username signed in to `gh`. The worker saves the setting in
SQLite and scans GitHub every two minutes while online.

| Command | Eligible PRs | GitHub delivery |
| --- | --- | --- |
| `opswatch auto-reviews on` | New PRs targeting configured base branches of repositories mapped to enabled services. Requires enabled repairs. | None |
| `opswatch auto-reviews on --account YOUR_LOGIN` | New PRs and new pushes to open PRs on any base branch in repositories owned by the signed-in account. | None |
| `opswatch auto-reviews on --account YOUR_LOGIN --post-comments` | Same account coverage. | One comment with both verdicts per reviewed commit |

**Account coverage** includes accessible public and private repositories, even without
OpsWatch mappings. It excludes archived or disabled repositories and repositories owned by
organizations or other users. This setting grants no additional repair permissions.
Activation records the current head of each open PR. Existing PRs need a new push to qualify.
Drafts wait until ready. After downtime or several pushes before a review starts, the worker
checks the latest eligible head of each still-open PR. Intermediate commits can be skipped.
If you request a manual review before discovery reaches a PR, the worker waits for that
request. A manual review that starts on the same commit counts toward coverage and stays
local. A later push can still trigger a new automatic review and comment.

**Mapped coverage** reviews each new PR number once. A prior manual review counts, and later
pushes require a manual request. Running `opswatch auto-reviews on` again preserves the
current scope and activation time. Run `opswatch auto-reviews off` before switching back
to mapped coverage or changing accounts. Turning discovery back on starts a new interval.

**Limits and recovery.** Manual and automatic PR reviews share `repair.max_reviews_per_day`.
The default is four review requests per rolling 24 hours. Each request uses one slot when
the reviewers start, including requests that later fail. Each batch uses two Codex calls.
For example, a PR split into 250 batches uses 500 calls and one slot. Additional eligible
PRs wait for a slot and are reconsidered on later scans. Check the worker, backlog and scan
warnings in **Agent reviews** or run `opswatch auto-reviews status` for the latest scan.
The worker retries temporary GitHub
read failures before automatic reviews for up to 24 hours. A restart can resume an interrupted
fetch. Once the reviewers have started, an interrupted job needs a manual re-review.

### Check GitHub delivery

With `--post-comments`, completed automatic account reviews appear under your signed-in
GitHub account. One review uses GitHub's **Comment** action with **Bug review** and
**Code quality** sections. It never approves, formally requests changes or merges.
Everyone who can read the PR can see the posted findings. Published reviews omit saved
Workflow preferences and incident context. The worker filters generated summaries and
findings again before saving or posting. If either agent fails or returns a blocked verdict,
the review stays in OpsWatch.

Before posting, the worker checks the destination, account, open and ready state, base branch,
both commit IDs and local authorization. If delivery is uncertain, it looks for the existing
review on the same head and base commits before retrying. Each lookup checks up to
1,000 reviews over at most 20 seconds.
An incomplete lookup defers publication to avoid a duplicate. **Agent reviews** shows
pending deliveries, failed attempts and links to posted comments. The dashboard keeps the
total failure count even when older details fall outside its 20 most recent failed deliveries
or the cloud snapshot size limit. A failed comment does not change the review verdict.
If a force push restores a reviewed commit, the dashboard uses that commit's verdict again.

Run `opswatch auto-reviews on --account YOUR_LOGIN` without `--post-comments` to keep
scanning with comments disabled. For the configured account this works offline and
withdraws pending comments. Turning publication back on applies to future reviews.
Run `opswatch auto-reviews off` to stop discovery and withdraw queued automatic requests
and pending comments. Unfinished manual reviews that relied on account coverage appear as
interrupted. Posted comments remain on GitHub.

## When work stops moving

For a source installation with the standard local configuration, start with read-only checks.

```sh
uv run opswatch health --json
uv run opswatch status
uv run opswatch repairs
uv run opswatch auto-reviews status
uv run opswatch reviews
systemctl --user is-active opswatch opswatch-repairs opswatch-reviews opswatch-cloud-bridge
```

Use your installed release's executable if it differs from the checkout. Supply
`--config /path/to/config.yaml` before the subcommand for a custom configuration.
Keep diagnostic output private.

| Symptom | What to check |
| --- | --- |
| Monitor online, Studio heartbeat stale | Verify the local dashboard, cloud bridge or standalone Studio worker. Each can host Studio. A local lock permits one claim at a time. The embedded worker restarts after an unexpected exit, starting at two seconds and backing off to one minute. |
| Studio database busy | Workers share a heartbeat and skip writes when idle between updates. Brief SQLite lock conflicts retry within the poll. If warnings persist, check disk latency, free space and other writers. Check the saved job before submitting again. A pending reservation or result save retries without repeating the agent call. |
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
