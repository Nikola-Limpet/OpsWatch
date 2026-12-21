# Respond to an OpsWatch alert

## Check coverage first

Start with one enabled target and the [example configuration](../config.example.yaml).
Keep `policy.dry_run` on and leave `auto_block`, `auto_diagnose` and `auto_fix` off
while you confirm the target, account, environment and alert destination.

```sh
uv run opswatch doctor
uv run opswatch safety
uv run opswatch status
uv run opswatch incidents
uv run opswatch incident OW-0001
```

Replace `OW-0001` with the incident reference. Check the last monitor cycle and the
affected service's latest sample. `doctor` checks local prerequisites. It cannot
confirm a provider login or alert delivery. `opswatch check` actively polls enabled
targets and updates local records. Allow the continuous monitor to confirm the next cycle.

For an alert when the host goes offline, set `heartbeat_url_env` to the **name** of a
private environment variable holding an independent heartbeat URL. Configure a
missed-ping alert at the receiver and test it in a separate workspace.

### Restore Railway monitoring separately

A Railway target can set `railway_monitor_cli_user_id` to the verified ID of the local
Railway CLI user. This applies only to deployment, runtime log and HTTP log reads on
that target. The configured account still controls discovery and any existing edge
firewall integration. OpsWatch refuses the reads if the CLI switches accounts.
Keep the ID in the private configuration. Restart the monitor after changing it.
Remove this optional setting before returning to an older release that does not
recognize it.

## Review unattended settings

Run `uv run opswatch safety --json` for the configured repair, ingestion and firewall
modes plus any findings. The command reads local settings and file metadata without
opening the database or contacting providers. Keep the report private because it can
include target IDs. Exit 0 means these checks found nothing to review, 1 means there
are findings, and 2 means local settings could not be inspected.

Add `--check-relay` to test the configured dashboard and snapshot endpoints from the
command line. A running cloud bridge also checks access automatically before syncing.
See [checking relay access](deployment.md#check-relay-access) for recovery steps.

- On Unix, review group and other permissions on the configuration, environment file,
  data directory and SQLite files. Use owner-only access for a private installation.
- Keep signing secrets separate per active event source. Restrict a network listener
  to trusted clients and use [TLS](https://cheatsheetseries.owasp.org/cheatsheets/Transport_Layer_Security_Cheat_Sheet.html)
  for remote probes with private headers. Keep credentials out of probe URLs.
- Before live blocking, verify the allowlist, webhook credentials and the procedure for
  removing permanent bans. An intentional configuration can still warrant review.

The command cannot verify external firewall rules, effective permissions from ACLs,
provider credentials or whether a system has been compromised.

## Choose the next action

| Observation | First action | Evidence to look for |
| --- | --- | --- |
| Stale monitor or failed collection | Check the process, provider access and coverage limits. | New samples from every affected source. |
| Outage or slow requests | Check the endpoint, dependencies and recent deployments. | A failing request or query you can reproduce safely. |
| Repeated application error | Select **Investigate with agent** or run `uv run opswatch diagnose OW-0001` if the configured model may receive the evidence. | A consistent failure and a regression test. |
| Suspicious traffic | Verify the request source, proxy trust and allowlist. Keep blocking in dry run. | Corroborating access records and the scope of any impact. |

Keep raw evidence, user data and credentials out of public issues. Use a synthetic
reproduction and record the expected behavior. A scan alone cannot establish compromise.

## Repair and verify

1. Confirm the target's `repair_repo`, base branch, setup and checks. Use a trusted
   repository and a worker account with limited access. With the worker enabled,
   `uv run opswatch fix OW-0001` queues a repair. Follow it in **Agent work** or with
   `uv run opswatch repairs`. If Telegram commands are configured, use
   `/cancelfix RF-0001` with the repair reference to request cancellation before
   publication. Inspect a blocked or interrupted job before retrying.
   See [worker recovery and reviewed retries](workflows.md#review-a-repair-before-retrying).
2. Review the draft diff, regression test and CI results. Keep credentials, permissions,
   workflows, data migrations and production actions under owner review. Use
   [GitHub branch protection](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-protected-branches/about-protected-branches)
   to require passing checks on the default branch.
3. After rollout, verify the deployed revision, repeat the affected operation safely,
   and confirm fresh healthy probes and complete log coverage. If the failure recurs,
   record the revision and new evidence before another attempt. A quiet stream alone
   cannot confirm that the affected operation works.
