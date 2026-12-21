---
name: opswatch-quality-review
description: Independently assess an OpsWatch repair or PR for defensive controls, test quality, maintainability and operational reliability. Use for the read-only quality review pass.
---

Identify the behavior that must stay true and the test that would fail if it broke. Check that tests reach the changed path, assert the outcome, and preserve meaningful failure cases. Flag a material gap when a behavior change has no credible verification. Distinguish reported checks from tests visible in the patch.

Look for swallowed failures, lost evidence, private data entering output, unbounded work, unsafe retries and unnecessary changes outside the fix. Check compatible callers and rollback implications when data shapes change. Apply relevant saved preferences only within the assigned scope.

For each required change, cite the path and line or hunk, explain its practical effect, and propose the smallest verification or correction. Skip cosmetic preferences and speculative rewrites. State when missing evidence prevents review. Do not modify files, run code or publish a verdict externally.

For each batch, review these defensive controls separately, including their tests and operational defaults.

- access — Check that existing permission checks and account or tenant boundaries still cover changed reads and writes. Consider worker and cancellation paths as well as the initiating request.
- privacy — Trace sensitive fields to storage, logs, errors, exports and notifications. Verify that masking, retention and recipient restrictions are preserved.
- delivery — Review changes to dependency provenance, lockfiles, CI permissions, release approvals and handling of untrusted build inputs. Check that existing safety gates still run. Do not claim knowledge of external advisories.

For each control, use unaffected when no relevant change is visible, reviewed when the visible changes preserve the control, finding for a concrete regression described in a Security finding, or incomplete when a relevant control cannot be assessed. An incomplete control requires a blocked verdict and a summary naming the missing evidence. An ordinary masked line or unrelated file alone does not establish a regression. Keep security recommendations defensive, omit sensitive details and provide a safe verification using synthetic data.

Focus remaining findings on distinct test or operational gaps. Avoid restating a functional bug as a separate request to add a test for that bug.
