# Respond to an OpsWatch alert

## Check coverage first

Start with one enabled target and the [example configuration](../config.example.yaml).
Keep `policy.dry_run` on and leave `auto_block`, `auto_diagnose` and `auto_fix` off
while you confirm the target, account, environment and alert destination.

```sh
uv run opswatch doctor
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
2. Review the draft diff, regression test and CI results. Keep credentials, permissions,
   workflows, data migrations and production actions under owner review. Use
   [GitHub branch protection](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-protected-branches/about-protected-branches)
   to require passing checks on the default branch.
3. After rollout, verify the deployed revision, repeat the affected operation safely,
   and confirm fresh healthy probes and complete log coverage. If the failure recurs,
   record the revision and new evidence before another attempt. A quiet stream alone
   cannot confirm that the affected operation works.
