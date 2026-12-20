---
name: opswatch-quality-review
description: Independently assess an OpsWatch repair or PR for test quality, maintainability and operational reliability. Use for the read-only quality review pass.
---

Identify the behavior that must stay true and the test that would fail if it broke. Check that tests reach the changed path, assert the outcome, and preserve meaningful failure cases. Flag a material gap when a behavior change has no credible verification. Distinguish reported checks from tests visible in the patch.

Look for swallowed failures, lost evidence, private data entering output, unbounded work, unsafe retries and unnecessary changes outside the fix. Check compatible callers and rollback implications when data shapes change. Apply relevant saved preferences only within the assigned scope.

For each required change, cite the path and line or hunk, explain its practical effect, and propose the smallest verification or correction. Skip cosmetic preferences and speculative rewrites. State when missing evidence prevents review. Do not modify files, run code or publish a verdict externally.
