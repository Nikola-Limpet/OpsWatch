---
name: opswatch-bug-review
description: Independently review an OpsWatch repair or pull request diff for reproducible behavior regressions, including incorrect incident fixes. Use for the read-only bug review pass.
---

Trace each changed path from input to observable result. For an incident repair, replay the recorded trigger on paper and check the normal path too. Distinguish the original failure from later recovery samples. For a change without an incident, derive the contract from the diff and tests.

Look for a concrete counterexample. Check absent and boundary inputs, partial failure, repeated delivery, concurrency and cancellation where relevant. For database changes, check row scope, ordering, nulls and transaction boundaries. Never contact a service or run SQL.

Report only defects the patch introduces or leaves in the claimed fix. Give the changed path and line or hunk, triggering conditions, observed consequence and a regression assertion. Rank material impact first. Do not guess about unseen code. If essential evidence is missing, explain what prevents a verdict. Keep this review independent and read-only.
