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

With `telegram.interactive_controls` enabled, both standalone polling and the Hermes
gateway accept incident and repair buttons from the configured chat and allowlisted
users. A duplicate callback cannot run the same action twice. Turn off controls for
links and text commands only. To alert sooner in important mode, set
`telegram.important_error_threshold` to the number of observed HTTP 5xx log errors
or Sentry updates for the same incident. Zero keeps the normal warning delay.
The reminder limit still applies. Failed repair messages retry independently after
15 seconds with a doubling delay up to one hour. A new status skips its predecessor’s
delay. A bot-wide rate limit pauses delivery for the requested interval.
Only a delivered suggestion starts the automatic diagnosis cooldown. Failed provider
calls still count against the hourly budget.

### Slow query follow-up

The dashboard keeps the latest measured interval and timestamp. PostgreSQL statistics
cover up to 200 statements by cumulative execution time. A missing query or an interval
below `min_query_calls` displays **No recent sample**. After 15 minutes of comparable
polls and at least two consecutive observations, the incident can move to **Quiet**.
Higher configured recovery counts also apply. A statistics reset, failed collection
or long gap interrupts that window. Quiet leaves current speed unknown. A measured
recovery requires enough consecutive qualifying intervals below or at the threshold.

## Review code on this machine

The repair worker checks its own fixes. A [dedicated review worker](../README.md#pull-request-reviews)
handles open PRs independently. By default, each batch runs two Codex processes in separate
temporary directories. One checks behavior and the other checks defensive controls, code
quality and test coverage.
Set `repair.model` to the Codex model you want for reviews and repairs. If you omit it,
the workers can reuse the diagnosis model when the agent uses Codex directly or through
the Hermes Codex provider. A different diagnosis provider requires an explicit repair
model. Changing the diagnosis model during a repair does not change its correction pass.

Run `opswatch doctor` as the worker user to check the selected model and local access.
The workers check for a saved Codex login or a configured `CODEX_API_KEY` before inference.
Only Codex receives that key. Repository setup, configured checks, Git and GitHub CLI
commands use separate environments. A local check cannot verify a key or model entitlement
with the provider. The first inference does that.
With [Nightly routing](../README.md#open-a-thread-in-t3-code-nightly), the worker checks the
desktop CLI and review project before reserving a daily slot. It refuses fork PRs.
Desktop turns have full access. Use only repositories and changes you trust.
Inference sends the diff and relevant context to the Codex provider. Only enable repositories
you can share with it.

The worker screens each complete file diff locally before dividing it into batches. It
hides lines with detected secrets or email addresses. In test files, a small set of quoted
fixtures such as `alice@example.invalid` can pass the address check. The other secret checks
still apply. Git's `+` and `-` markers leave
decorators such as `@pytest.mark.parametrize` visible. A sensitive argument still hides
the entire line. The worker omits credential files, files with ambiguous multiline values,
private keys, binary data or unreadable text. It also excludes cloud credential files such
as `.aws/credentials`, `.docker/config.json` and `.kube/config`. An added line matching
a recognized provider token, private key marker, JWT or database URL containing
credentials raises a warning with only the number
of affected files. Ordinary masking and removal of old credentials do not by themselves
raise this warning. Inspect the flagged additions privately. The filter cannot recognize
every possible secret. Keep credentials out of source control.

The quality reviewer records three checks for each batch. **Access control** covers
permissions and account boundaries. **Data handling** covers masking, storage and who
receives sensitive fields. **Build and dependencies** covers dependency changes, CI
permissions and release checks. Each area can be unaffected, reviewed, have a finding
or be incomplete. Missing or inconsistent responses block the review. An incomplete
check also blocks publication. These are assessments of visible changes by the reviewer.
Run a [repository scan](#scan-a-whole-repository) separately for unchanged files and dependency advisories.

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

A repair has **one correction pass**. A failed validation command or patch formatting
check can use it before the first review. The agent gets filtered failure output and
the staged patch. **Correcting failed check** means this pass is in progress. When
the diagnostic contains no detected sensitive data, the worker keeps both ends of a
long log so the agent can see the final assertion. Setup failures, missing executables,
timeouts and unexpected branch or index changes stop the attempt. The worker removes non-ignored, untracked check
artifacts in its private worktree before the correction.

If both reviews finish and either asks for changes while that pass is still available, the
agent receives ranked findings with IDs. It records which it fixed or disputed.
Missing responses are marked unanswered. These notes describe the agent's claims.
The revised patch must differ from the first, pass every check and receive two fresh
passing reviews. A second failed check, an incomplete review or remaining finding stops
publication. At most two coding calls and four reviewer calls run per repair. Each uses
`repair.timeout_seconds`. A fresh attempt on the same incident and destination can
receive filtered notes from an earlier attempt. It starts from a fresh checkout.
Review the draft and CI results yourself before merging. Confirm recovery after rollout.

### Scan a whole repository

After [setting up the scanner](../README.md#repository-security), open **Agent reviews →
Repository security**. Choose **Scan repository** to queue a job. You can leave the page
while the review worker reads the branch and checks the commit. **Workflow** highlights
high or critical findings, incomplete scans and failures. Its link selects the recorded
scan, even after a newer result arrives. The worker deduplicates
active requests per destination and processes one scan at a time alongside PR reviews.
The queue accepts up to ten pending or running scans. After interruption, request a fresh
scan. A result always belongs to the displayed commit and advisory date. Rerun it after
changes or advisory updates.

The dashboard accepts only a repository ID already in review scope. GitHub credentials
are used for a shallow fetch into a private, temporary bare repository. The worker reads
regular files directly from Git objects. Local scans use the supplied checkout's HEAD
by default and print a report without queuing or saving a job. To check a PR's dependency
versions, use **Copy scan command** beside an omitted lockfile or run
`opswatch scan-repo /path/to/clone --commit FULL_SHA --json`. Check `head_sha` against
the PR revision. The local clone must contain that exact commit. Short IDs, branch names,
tags and combining `--commit` with `--repo` are rejected. No checkout, package installation
or fetch is needed for the local scan. Both modes check one committed tree, excluding
untracked files, working-tree edits and other commits.

| Check | How to read it |
| --- | --- |
| Possible credentials | Trivy rules and a separate local check for provider tokens and private key headers. Review the indicated location privately. Test fixtures can match. Rotate any confirmed exposed credentials. |
| Workflows | Checks workflow and composite-action YAML for mutable external and Docker actions, missing token permissions, broad write grants, privileged PR and `workflow_run` triggers and event data interpolated into shell steps. Review the flagged context before changing permissions. Unsupported workflows are reported as incomplete. |
| Infrastructure | Trivy's embedded checks assess recognized configuration files such as Dockerfiles and Kubernetes manifests. Zero targets means no configuration files were reported. |
| Dependencies | Trivy checks resolved versions in recognized nested lockfiles and manifests against its local database. Development dependencies are requested where supported. Counts are package entries, including recorded transitive versions, and can repeat across inputs. |

Use **Dependency coverage** to inspect the inputs that returned package versions. Nested
npm, pnpm and uv projects can share a parent lockfile when it lists their workspace paths.
Cargo members must also match the workspace member list and a local package in its lock. A range
such as `>=1` cannot establish the installed version. Verify a resolved lockfile or a
fully pinned deployment manifest and rescan. Unrecognized formats, private packages
without published advisories, optional packages and dynamically resolved versions can
escape detection. This scan cannot establish that application logic is secure. Check the
PR reviews and run relevant tests before merging.

The scanner runs offline in a Bubblewrap namespace with read-only inputs and a private
temporary home. It disables project Trivy configuration, ignore files, telemetry and
automatic updates. Use `opswatch scan-db` to request the public advisory database or
`opswatch scan-repo . --refresh-db` to refresh missing or stale data before a scan.
For [daily refreshes](../README.md#repository-security), the optional systemd user timer
runs only `opswatch scan-db`. It catches up after downtime and adds up to 30 minutes
of jitter. Disable it with `systemctl --user disable --now opswatch-scan-db.timer`.
Once a dashboard scan is queued, `opswatch health` also reports missing or stale data. OpsWatch
stores the data under `$XDG_CACHE_HOME/opswatch/trivy` or `~/.cache/opswatch/trivy`.
Missing data or a database over 48 hours old produces partial coverage. Missing scanner
tools, invalid results and timeouts produce a failed scan. Git LFS pointers, symlinks,
submodules, unsupported paths, files over 16 MiB and entries beyond 50,000 files or
512 MiB are counted as omissions. Very large Git trees and reports can fail the scan.
The worker also compares image and font headers with file extensions, checks minimum
header sizes and flags Git execute permissions. This covers PNG, JPEG, GIF, WebP, BMP,
ICO, WOFF, WOFF2, TTF, OTF and TTC. The worker checks the end markers of PNG and JPEG
files and the declared lengths of WebP and WOFF files. A size limit still allows a
check of Git execute permissions. Filter by **Image or font** to inspect a mismatch locally. The worker reads
committed bytes without rendering them. These checks cannot establish that a binary
is safe to open, and text checks have limited coverage on binaries.

The dashboard shows the latest 20 visible jobs plus active work and the most recent
retained result per repository. Local storage keeps 100 recent jobs, active work and
the latest job for each destination. Results include up to 500 prioritized findings, 50
dependency inputs with package counts and 20 unresolved paths. The private cloud relay
receives only scan status, revision, counts, timestamps and coverage notices. Inspect
file locations, advisory IDs and available fix versions locally. Raw scanner output and
matched secret values are excluded from stored reports.

### Review an open PR

In **Agent reviews**, choose a repository and enter the PR number, or paste a GitHub
PR link into **PR number**. The link must match an available repository. Confirm the
target and choose **Queue review**. In mapped mode you can also use
`opswatch review-pr 42 --repo your-repository-id`. Manual requests never post to GitHub.
Read results in **Agent reviews** or run `opswatch reviews`.

1. Choose **Needs attention** for current work and delivery failures. Filter by severity,
   category or text. **Security** also includes local credential warnings and incomplete
   security checks when you leave severity and search unrestricted. Older findings remain
   available under **Unrated** and **Uncategorized**.
2. Read the problem, proposed fix and regression check. New findings must cite a changed
   line visible in that batch or file-level metadata. Exact duplicates share the highest
   severity and retain a security label if either reviewer assigned it. Reports from
   different reviewers at one line in the same category share a row. You can still filter,
   read and rate each distinct explanation. Masked reports stay separate.
3. On a current review with requested changes, **Copy fix brief** copies the reviewed
   commit and only the findings shown. Check the repository, revision and findings
   before handing the brief to a coding agent. Nothing is sent automatically.
4. To let OpsWatch make the changes, choose **Fix and push to PR**. See
   [Fix a reviewed PR](#fix-a-reviewed-pr).
5. After a new push, use **Set up another review** to prefill the form. Check for an
   active automatic review before submitting. A new manual run consumes a review slot.

The worker verifies the changed file, addition and deletion counts against GitHub. If
GitHub returns an incomplete diff or rejects it for size, the worker tries to reconstruct
the diff from the merge base and the pull ref in a private temporary bare Git repository.
It verifies both fetched commit IDs and can try one alternate rename representation
when the initial change counts differ. An unresolved mismatch stops the review. It
removes temporary objects before review. It never checks out or runs PR code. Diffs above
32 MiB or with unverifiable coverage stop before either agent starts.

Both agents review every eligible batch in order. Each batch contains up to 128 KiB of
diff text. If three batches fit into two by separating complete hunks of an ordinary
file, the worker does that before applying the request limit. It counts the repeated
file header against the size limit. Otherwise it keeps files together where possible, preserving source
line numbers and marking fragments of very long lines with UTF-8 byte offsets. Each
reviewer receives its own last four filtered summaries as context. **Agent reviews**
shows completed batches, changed files, excluded files and masked lines.

Standalone PR reviews count lockfiles, bundles and source maps, new minified assets and
minified output under build directories separately. The models receive the counts
without the file contents. Long replacements
in ordinary source stay paired, with matching edges trimmed to focus on changes. Any file
omission means partial coverage. Run the repository scan on a checkout of the exact PR
commit for dependency advisories. A scan of the default branch may cover different code.
When no source remains the worker stops before spending a review slot. Repair publication
continues to require a complete, single-batch review.

The worker checks the PR identity, open state, base branch and both commit IDs around the
fetch, between batches and after review. A changed revision, invalid report or failed
invocation stops the review. An inconclusive verdict permits inspection of later batches.
That verdict and any findings stay local. The dashboard and combined comment show up to 20
distinct findings from each reviewer, with a count when more findings were reported.
A review never starts a fix by itself.

### Fix a reviewed PR

**Fix and push to PR** appears on the latest review of an open PR when that review requested
changes. You can also run `opswatch fix PR-0010`. It needs `repair.enabled: true` and a running
repair worker. Progress appears on the review.

1. The worker confirms that the PR is open, comes from the same repository and still points
   to the reviewed commit. It checks out that commit in a private worktree.
2. The coding agent receives up to 20 saved findings, most severe first. It fixes or disputes
   each one. Its shell has no network access and no GitHub credentials.
3. Your configured `setup` and `checks` for that repository run. Both reviewers then review
   the fix. One correction pass is available for a failed check or a new finding.
4. The worker pushes one commit to the PR branch, then requests another review of the whole
   PR. The commit uses your GitHub no-reply address, not your local Git email.

**Setup and checks run the code of the PR on your computer.** The signed-in account
must have opened the PR and authored every commit. The worker stops if GitHub returns
incomplete commit or author information, omits the reviewed tip or returns 100 or more
commits. Inspect the branch before running it.

A repository without an entry in `repair.repositories` has no local checks. The dashboard says
so before you start, and only the two reviews run before the push.

Nothing is pushed if the branch moved, the PR closed, a check failed or a reviewer still
requests changes. The worker never overwrites another commit, pushes to a default or
configured base branch, changes a fork, edits GitHub Actions files or merges the PR.

Fixes have their own limit of `repair.max_per_day` in 24 hours, separate from incident
repairs. The repair worker runs one job at a time and takes incident repairs first. Run
`opswatch repairs` to list fixes and `opswatch cancel-repair FX-0001` to stop one before it
is pushed.

### Require signed PR inputs

For repositories with multiple writers, set `require_signed_commits: true` under
`repair` in your local YAML. The default is `false`. Run `opswatch doctor` to
check the configured policy. Restart the workers when idle after changing it.
An active worker also honors a newly tightened policy at its next authorization check.

Nightly PR reviews and **Fix and push to PR** additionally require
[GitHub signature verification](https://docs.github.com/en/authentication/managing-commit-signature-verification/about-commit-signature-verification)
for every commit. OpsWatch compares the account ID and login, repository, PR, base,
head and complete list of commit IDs using [GitHub signature metadata](https://docs.github.com/en/graphql/reference/git).
Missing or invalid signatures, GitHub-signed web commits and signatures from other
accounts block the operation. A verification record can outlive a revoked key. Review trusted inputs
carefully even with the option enabled.

OpsWatch never requests a private signing key. A locally generated fix commit is
unsigned. Strict Nightly skips the automatic follow-up on that exact commit and
shows the reason on the pushed fix. Request a read-only Codex review or sign the
fix locally and push the signed revision. Further PR fixes require every commit
to pass the signature check. A repository that requires
signed pushes may reject the generated commit. The worker leaves its worktree for
local review and signing. The policy does not change incident repairs on a configured
base branch or read-only Codex PR reviews.

### Choose automatic review coverage

Discovery starts disabled. Run the command for the coverage you want on the worker machine.
Replace `YOUR_LOGIN` with the username signed in to `gh`. The worker saves the setting in
SQLite and scans GitHub every two minutes while online.

| Command | Eligible PRs | GitHub delivery |
| --- | --- | --- |
| `opswatch auto-reviews on` | New PRs targeting configured base branches of repositories mapped to enabled services. Requires enabled repairs. | None |
| `opswatch auto-reviews on --account YOUR_LOGIN` | New PRs and new pushes to open PRs on any base branch in repositories owned by the signed-in account. | None |
| `opswatch auto-reviews on --account YOUR_LOGIN --post-comments` | Same account coverage. | One review per reviewed commit, with inline comments on affected lines |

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
The default `repair.max_batches_per_review` is 16. Larger requests stop before inference
with an estimate of the calls needed. The worker allows 30 minutes across the review
batches (`repair.review_timeout_seconds`). One invalid line citation can trigger one extra
call for that reviewer after a revision check. The retry includes the screened issue text
and checklist, excluding the rejected locations and summary. If filtering would change
any issue field, the worker skips the retry. A correction can change locations only.
Changing a finding or security check blocks the review and prevents publication.
Set `repair.retry_review_citation: false` to disable the extra call.
The default ceiling is 33 calls per PR. Lower saved limits apply to new work
immediately. Restart the worker after raising a limit. Additional eligible
PRs wait for a slot and are reconsidered on later scans. Check the worker, backlog and scan
warnings in **Agent reviews** or run `opswatch auto-reviews status` for the latest scan.
The worker retries temporary GitHub
read failures before automatic reviews for up to 24 hours. A restart can resume an interrupted
fetch. Once the reviewers have started, an interrupted job needs a manual re-review.

### Check GitHub delivery

With `--post-comments`, completed automatic account reviews appear under your signed-in
GitHub account. One GitHub **Comment** opens with a merge confidence score, then shows
both verdicts, security areas, coverage and the five highest-ranked findings. Expand the
other findings, reviewer summaries or a prompt you can copy to a coding agent as needed.

OpsWatch calculates the score from the recorded findings. The reviewers do not choose it.

| Score | Rule |
| --- | --- |
| 5 | No findings and full coverage |
| 4 | Only low severity findings, or a partial review with no findings |
| 3 | At least one medium or unrated finding |
| 2 | One high severity finding |
| 1 | Several distinct high severity reports, a high severity security finding, or possible credentials |

When both reviewers report the same category on the same side of a line, GitHub shows
one thread. A shared location can contain two different problems. The confidence score
counts both high severity reports unless they are exact duplicates. High and medium
findings also appear on the exact added or deleted line, up to ten per
review. The summary keeps their description and points to the inline comment for the fix.
Low findings, and findings without a confirmed line, stay in the summary. If GitHub rejects
an inline position, OpsWatch posts the complete summary without inline comments. Each new
push gets a new review, so a finding that remains can receive another inline comment.

The score does not change the verdict or replace CI and human review.
OpsWatch never approves, formally requests changes or merges.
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

## Verify a deployed repair and recurring failures

After a repair PR merges, OpsWatch tracks a single incident timeline per repair using only
recorded identifiers and sanitized evidence: target, environment, incident reference, repair
reference, reviewed commit, merge commit, and provider deployment revision.

- **Awaiting deployment:** Shown until the provider confirms an active deployment matching
  the merged repair commit in that environment. Unrelated rollouts stay awaiting deployment.
  If the provider cannot supply a reliable commit link, verification is marked **Deployment
  link unknown**.
- **Fresh probes and source coverage:** After a matching deployment is confirmed, OpsWatch
  requires a running monitor, fresh post-deployment probes, and complete post-deployment
  source coverage from that environment. A rollback, stopped monitor, failed or challenged
  probe, or delayed or partial log coverage never produces a verified state.
- **Manual verification** applies when an incident recovered before the fix went live,
  when the original incident expired without a verified recovery, or when quiet logs
  cannot prove the failing operation works. Exercise the operation on the active release.
  After the original incident expires, a saved verification can still confirm the same
  deployment with fresh health and coverage checks. A rollback invalidates that proof.
- **Recurring failures:** If the same failure returns after a merged repair or verified
  recovery, OpsWatch links the new incident to the earlier repair attempt, sends one
  recurrence alert, shows the last known working revision when available, and pauses
  duplicate automatic repair attempts while you review it. Deployment, rollback, firewall,
  and merge permissions remain outside this feature.
