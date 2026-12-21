"""Correction passes against real Git worktrees. Reviews and the coding agent are scripted."""

import json
import subprocess
from pathlib import Path

import pytest

from opswatch import repairs
from opswatch.config import Config
from opswatch.dashboard import public_repair
from opswatch.process import run as real_run
from opswatch.repair_feedback import (
    actionable_findings,
    correction_notes,
    prior_attempt,
    report_schema,
    review_failure,
    step_failure,
)
from opswatch.storage import Store
from opswatch.types import Observation

HIGH = "[High][Security] app.py:1 — Query is unscoped. Fix: filter by owner. Verify: add a test."
LOW = "[Low][Testing] app.py:1 — No boundary test. Fix: add one. Verify: run it."
LEGACY = "app.py:1 Missing customer throws."
IDENTITY = {
    f"GIT_{role}_{field}": value
    for role in ("AUTHOR", "COMMITTER")
    for field, value in (("NAME", "Test"), ("EMAIL", "test@example.com"))
}


def report(role, verdict="pass", findings=(), round=1):
    return {"role": role, "round": round, "verdict": verdict, "summary": "Done", "findings": list(findings)}


class Flow:
    def __init__(self, tmp_path, monkeypatch):
        source = tmp_path / "source"
        self.remote = tmp_path / "remote.git"
        source.mkdir()
        (source / "app.py").write_text("value = 1\n")
        for args in (["init", "-b", "main"], ["add", "."], ["commit", "-m", "baseline"]):
            self.git(*args, cwd=source)
        self.git("clone", "--bare", str(source), str(self.remote), cwd=tmp_path)
        self.config = Config.model_validate(
            {
                "data_dir": str(tmp_path / "data"),
                "repair": {
                    "enabled": True,
                    "repositories": [{"id": "web", "github": "owner/web", "checks": [["true"]]}],
                },
                "targets": [
                    {
                        "id": "web",
                        "name": "Web",
                        "kind": "http",
                        "url": "https://example.com",
                        "repair_repo": "web",
                    }
                ],
            }
        )
        self.store = Store(self.config.data_dir)
        self.worker = repairs.RepairWorker(self.config, self.store)
        self.jobs = self.worker.jobs
        self.store.observe(
            Observation("web", "error", "application error", False, "Exception", {}, immediate=True),
            self.config,
        )
        self.prompts, self.schemas, self.reviewed, self.published = [], [], [], []
        self.edits, self.verdicts = [], []
        monkeypatch.setattr(repairs, "run", self.run)
        monkeypatch.setattr(repairs, "review_patch", self.review)

    @staticmethod
    def git(*args, cwd):
        return subprocess.run(
            ["git", *args], cwd=cwd, check=True, capture_output=True, text=True, env=IDENTITY
        ).stdout

    def checks(self, *scripts):
        self.config.repair.repositories[0].checks = [["python3", "-B", "-c", script] for script in scripts]

    async def run(self, argv, **options):
        argv = [str(self.remote) if part == "https://github.com/owner/web.git" else part for part in argv]
        if argv[:3] == ["gh", "repo", "view"]:
            return json.dumps({"nameWithOwner": "owner/web", "viewerPermission": "WRITE"})
        if argv[:3] == ["gh", "pr", "create"]:
            self.published.append(argv)
            return "https://github.com/owner/web/pull/1"
        if argv[0] == "codex":
            self.prompts.append(options["stdin"])
            self.schemas.append(json.loads(Path(argv[argv.index("--output-schema") + 1]).read_text()))
            content, result = self.edits.pop(0)
            if callable(content):
                content(Path(options["cwd"]))
            elif content is not None:
                (Path(options["cwd"]) / "app.py").write_text(content)
            output = Path(argv[argv.index("--output-last-message") + 1])
            output.write_text(json.dumps({"outcome": "fixed", "summary": "Corrected it", **result}))
            return ""
        options["env"] = {**options["env"], **IDENTITY}
        return await real_run(argv, **options)

    async def review(self, config, model, patch, context, *, runner, round_number):
        self.reviewed.append((patch, context))
        verdict, findings = self.verdicts.pop(0)
        return [
            report("bugs", verdict, findings, round_number),
            report("quality", round=round_number),
        ]

    async def execute(self):
        self.jobs.enqueue("OW-0001", "owner")
        job = self.jobs.claim()
        await self.worker.execute(job)
        return self.jobs.get(job["id"])

    def context(self, index):
        prompt = self.prompts[index]
        return json.loads(prompt[prompt.index('{"repository"') :])


@pytest.fixture
def flow(tmp_path, monkeypatch, codex_login):
    value = Flow(tmp_path, monkeypatch)
    yield value
    value.store.close()


async def test_failed_check_is_corrected_once_then_fully_rechecked_and_reviewed(flow):
    flow.checks("print('first')", "from app import value; assert value == 3, value")
    flow.edits = [("value = 2\n", {}), ("value = 3\n", {})]
    flow.verdicts = [("pass", [])]
    result = await flow.execute()
    assert result["status"] == "pr_open", result
    assert "AssertionError: 2" in flow.context(1)["failed_check"]["output"]
    assert "value = 2" not in flow.reviewed[0][0]
    # One pass over an unreviewed patch is still the first review round.
    assert result["review_round"] == 1
    assert not result["failed_check"]
    assert "failed_check" not in public_repair(result)


async def test_second_check_failure_stops_without_another_agent_run_or_review(flow):
    flow.checks("from app import value; assert value == 3, value")
    flow.edits = [("value = 2\n", {}), ("value = 4\n", {})]
    result = await flow.execute()
    assert result["status"] == "blocked"
    assert result["failed_check"] == "Check 1 of 1 (python3)"
    assert "AssertionError: 4" in result["error"]
    assert "Failed check · Check 1 of 1 (python3)" in repairs.repair_message(result)
    assert (flow.edits, flow.reviewed, flow.published) == ([], [], [])


async def test_review_after_check_correction_cannot_start_a_third_pass(flow):
    flow.checks("from app import value; assert value == 3")
    flow.edits = [("value = 2\n", {}), ("value = 3\n", {})]
    flow.verdicts = [("changes_requested", [HIGH])]
    result = await flow.execute()
    assert result["status"] == "blocked"
    assert "only correction pass was used to fix a failed check (1 finding, 1 high" in result["error"]
    assert flow.published == []


@pytest.mark.parametrize("argv", [["command-that-does-not-exist"], ["sh", "-c", "exit 127"], ["sleep", "20"]])
async def test_environment_failures_do_not_spend_a_correction(flow, argv):
    flow.config.repair.repositories[0].checks = [argv]
    flow.config.repair.check_timeout_seconds = 1
    flow.edits = [("value = 2\n", {})]
    result = await flow.execute()
    assert result["status"] == "blocked"
    assert result["failed_check"] == f"Check 1 of 1 ({argv[0]})"
    assert len(flow.prompts) == 1


async def test_cancellation_during_a_failed_check_prevents_correction(flow, monkeypatch):
    flow.edits = [("value = 2\n", {})]
    flow.config.repair.repositories[0].checks = [["false"]]
    original = flow.run

    async def cancel(argv, **options):
        if argv == ["false"]:
            flow.jobs.cancel("RF-0001")
        return await original(argv, **options)

    monkeypatch.setattr(repairs, "run", cancel)
    result = await flow.execute()
    assert result["status"] == "cancelled"
    assert len(flow.prompts) == 1


async def test_files_written_by_checks_never_enter_a_corrected_patch(flow):
    flow.checks("from pathlib import Path; Path('report.xml').write_text('private results')")
    flow.edits = [("value = 2\n", {}), ("value = 3\n", {})]
    flow.verdicts = [("changes_requested", [LEGACY]), ("pass", [])]
    result = await flow.execute()
    assert result["status"] == "pr_open", result
    assert result["changed_files"] == ["app.py"]
    assert "report.xml" not in flow.reviewed[1][0]
    assert flow.git("ls-tree", "--name-only", result["branch"], cwd=flow.remote) == "app.py\n"


async def test_correction_starts_from_the_recorded_patch_after_a_check_edits_files(flow):
    flow.checks(
        "from app import value; from pathlib import Path\n"
        "if value == 2: Path('app.py').write_text('broken'); raise SystemExit(1)"
    )

    def correct(tree):
        assert (tree / "app.py").read_text() == "value = 2\n"
        (tree / "app.py").write_text("value = 3\n")

    flow.edits = [("value = 2\n", {}), (correct, {})]
    flow.verdicts = [("pass", [])]
    assert (await flow.execute())["status"] == "pr_open"


@pytest.mark.parametrize(
    "mutation",
    [
        "git commit -qm unexpected",
        "git checkout -q -b elsewhere",
        "git checkout -q --detach",
        "echo 'value = 9' > app.py; git add app.py",
        "rm .git",
        "rm .git; git init -q .",
    ],
)
async def test_failed_check_that_moves_the_worktree_stops_before_cleanup_or_coding(
    flow, tmp_path, monkeypatch, mutation
):
    # The data directory can sit inside the operator's checkout. Never clean that repository.
    outer = tmp_path / "data"
    flow.git("init", "-q", cwd=outer)
    (outer / "unsaved.txt").write_text("owner's work")
    flow.config.repair.repositories[0].checks = [["sh", "-c", f"{mutation}; touch left-behind; exit 1"]]
    flow.edits = [("value = 2\n", {})]
    commands = []
    original = flow.run

    async def record(argv, **options):
        commands.append(argv)
        return await original(argv, **options)

    monkeypatch.setattr(repairs, "run", record)
    result = await flow.execute()
    assert result["status"] == "blocked"
    assert "no correction was attempted" in result["error"]
    assert result["failed_check"] == "Check 1 of 1 (sh)"
    assert len(flow.prompts) == 1
    assert not any("clean" in argv or "read-tree" in argv for argv in commands)
    assert (outer / "unsaved.txt").read_text() == "owner's work"
    assert (Path(result["worktree"]) / "left-behind").exists()


@pytest.mark.parametrize("during", ["read-tree", "clean"])
@pytest.mark.parametrize("after_review", [False, True])
async def test_cancellation_during_cleanup_prevents_another_agent_run(
    flow, monkeypatch, during, after_review
):
    flow.config.repair.repositories[0].checks = [["true" if after_review else "false"]]
    flow.edits = [("value = 2\n", {})]
    flow.verdicts = [("changes_requested", [HIGH])]
    original = flow.run

    async def cancel(argv, **options):
        if during in argv:
            flow.jobs.cancel("RF-0001")
        return await original(argv, **options)

    monkeypatch.setattr(repairs, "run", cancel)
    assert (await flow.execute())["status"] == "cancelled"
    assert len(flow.prompts) == 1


async def test_check_output_secrets_never_reach_a_prompt_or_the_record(flow):
    secret = "synthetic-private-value"
    flow.checks(f"import sys; sys.exit('useful line\\npassword:\\n{secret}')")
    flow.edits = [("value = 2\n", {}), ("value = 3\n", {})]
    result = await flow.execute()
    flow.edits = [("value = 4\n", {}), ("value = 5\n", {})]
    await flow.execute()
    assert "useful line" in flow.context(1)["failed_check"]["output"]
    assert "useful line" in flow.context(2)["previous_attempt"]["reason"]
    assert secret not in "".join(flow.prompts) + json.dumps(result)


async def test_whitespace_errors_can_be_corrected(flow):
    flow.edits = [("value = 2  \n", {}), ("value = 2\n", {})]
    flow.verdicts = [("pass", [])]
    assert (await flow.execute())["status"] == "pr_open"
    assert "trailing whitespace" in flow.context(1)["failed_check"]["output"]


async def test_findings_are_ranked_accounted_for_and_hidden_from_fresh_reviewers(flow):
    responses = [{"id": "F1", "action": "fixed", "evidence": "Scoped the query"}]
    flow.edits = [("value = 2\n", {}), ("value = 3\n", {"responses": responses})]
    flow.verdicts = [("changes_requested", [LOW, HIGH]), ("pass", [])]
    result = await flow.execute()
    findings = flow.context(1)["review_findings"]
    assert [(f["id"], f["severity"]) for f in findings] == [("F1", "High"), ("F2", "Low")]
    assert "responses" not in flow.schemas[0]["properties"]
    assert flow.schemas[1]["required"] == ["outcome", "summary", "responses"]
    assert "1 fixed, 1 unanswered" in result["summary"]
    assert "unscoped" not in json.dumps(flow.reviewed[1][1])
    assert "Scoped the query" not in json.dumps(flow.reviewed[1][1])


async def test_disputed_findings_without_a_change_stay_with_the_operator(flow):
    responses = [{"id": "F1", "action": "disputed", "evidence": "The caller filters by owner."}]
    flow.edits = [("value = 2\n", {}), (None, {"responses": responses})]
    flow.verdicts = [("changes_requested", [HIGH])]
    result = await flow.execute()
    assert result["status"] == "blocked"
    assert "review findings still stand" in result["error"]
    assert "Disputed: app.py:1" in result["summary"]
    assert "The caller filters by owner." in result["summary"]
    assert flow.published == []


async def test_new_attempt_receives_the_previous_outcome_but_not_its_patch(flow):
    flow.edits = [("value = 2\n", {}), ("value = 3\n", {})]
    flow.verdicts = [("changes_requested", [LEGACY]), ("changes_requested", [LOW, HIGH])]
    first = await flow.execute()
    assert "after correction (2 findings, 1 high severity)" in first["error"]
    assert public_repair(first)["error"] == first["error"]
    flow.edits = [("value = 4\n", {})]
    flow.verdicts = [("pass", [])]
    second = await flow.execute()
    assert second["status"] == "pr_open", second
    previous = flow.context(2)["previous_attempt"]
    assert previous["attempt"] == first["id"]
    assert [f["severity"] for f in previous["findings"]] == ["High", "Low"]
    assert "value = 1" in flow.reviewed[2][0]


async def test_feedback_never_crosses_destinations_or_incidents(flow):
    flow.config.repair.repositories[0].checks = [["false"]]
    flow.edits = [("value = 2\n", {}), ("value = 3\n", {})]
    first = await flow.execute()
    job = {**first, "id": "RF-0002"}
    assert flow.jobs.previous_feedback(job)["failed_check"] == "Check 1 of 1 (false)"
    assert flow.jobs.previous_feedback({**job, "destination": ["owner/other", "main"]}) is None
    other = {**job["evidence"], "opened": 1}
    assert flow.jobs.previous_feedback({**job, "evidence": other}) is None


async def test_invalid_agent_report_is_explained(flow):
    flow.edits = [("value = 2\n", {"summary": None})]
    result = await flow.execute()
    assert result["status"] == "blocked"
    assert "did not return a valid report" in result["error"]


def test_findings_merge_exact_repeats_and_keep_unlabelled_text_above_medium():
    medium = "[medium][performance] a.py:2 — Slow."
    reviews = [
        report("bugs", "changes_requested", ["old"], 1),
        report("bugs", "changes_requested", [LOW, medium, LEGACY], 2),
        report("quality", "changes_requested", [LOW.replace("[Low]", "[High]"), "[Critical][X] odd"], 2),
    ]
    findings = actionable_findings(reviews)
    assert [f["severity"] for f in findings] == ["High", None, None, "Medium"]
    assert findings[0]["reviewers"] == ["bugs", "quality"]
    assert findings[2]["finding"] == "[Critical][X] odd"
    assert actionable_findings([]) == []


def test_distinct_findings_stay_separate_after_redaction():
    reviews = [
        report("bugs", "changes_requested", ["[redacted]", "a.py:1 token=synthetic-one"]),
        report("quality", "changes_requested", ["[redacted]", "a.py:1 token=synthetic-two"]),
    ]
    findings = actionable_findings(reviews)
    assert [f["id"] for f in findings] == ["F1", "F2", "F3", "F4"]
    assert "synthetic" not in json.dumps(findings)


def test_incomplete_review_names_the_reviewer():
    reviews = [report("bugs", "changes_requested", [HIGH]), report("quality", "blocked")]
    assert review_failure(reviews, corrected_check=False).startswith("The code quality review could not")


def test_responses_tolerate_malformed_and_duplicate_claims():
    findings = actionable_findings([report("bugs", "changes_requested", [HIGH, LOW])])
    fixed = {"id": "F1", "action": "fixed", "evidence": "Scoped it"}
    for claims in (
        None,
        7,
        {"id": "F1"},
        [None, "F1", {}],
        [{**fixed, "id": "F9"}, {**fixed, "id": ["F1"]}],
        [{**fixed, "action": "ignored"}],
        [{**fixed, "action": ["fixed"]}],
        [{**fixed, "evidence": " "}],
        [{**fixed, "evidence": 3}],
        [fixed, {**fixed, "action": "disputed"}],
        [fixed, fixed, fixed],
    ):
        assert "2 unanswered" in correction_notes(findings, {"responses": claims}), claims
    assert "1 fixed, 1 unanswered" in correction_notes(findings, {"responses": [fixed]})
    leaked = {**fixed, "action": "disputed", "evidence": "token=synthetic-private-value"}
    assert "synthetic-private-value" not in correction_notes(findings, {"responses": [leaked]})
    assert report_schema(findings)["properties"]["responses"]["items"]["properties"]["id"]["enum"] == [
        "F1",
        "F2",
    ]


def test_prior_attempt_skips_attempts_without_an_outcome():
    job = {"id": "RF-0001", "status": "cancelled", "summary": "Cancelled by operator"}
    assert prior_attempt(job) is None
    assert prior_attempt({**job, "status": "pr_open", "error": "x"}) is None
    closed = prior_attempt({**job, "status": "closed", "summary": "Added a guard"})
    assert closed["outcome"] == "pull request closed without merging"


def test_step_failures_name_timeouts_and_never_correct_setup():
    timeout = step_failure("Check", 1, 2, ["/opt/bin/pytest", "-q"], TimeoutError(), 30)
    assert (timeout.check, timeout.correctable) == ("Check 1 of 2 (pytest)", False)
    assert "30 seconds" in timeout.error
    error = RuntimeError("npm exited 1: failed")
    assert not step_failure("Setup", 1, 1, ["npm"], error, 30).correctable
    assert step_failure("Check", 1, 1, ["npm"], error, 30).correctable


def test_private_legacy_command_is_not_repeated_in_prompts_or_notifications():
    failed = {
        "status": "blocked",
        "incident": "OW-0001",
        "repository": "web",
        "id": "RF-0001",
        "failed_check": "run --config /private/config --param example-private-input",
    }
    assert prior_attempt(failed)["failed_check"] == "Configured command (inspect locally)"
    assert "private" not in repairs.repair_message(failed)


async def test_unknown_original_worktree_never_allows_cleanup_or_another_paid_run(flow, monkeypatch):
    monkeypatch.setattr(repairs, "_worktree_link", lambda _: None)
    flow.config.repair.repositories[0].checks = [["false"]]
    flow.edits = [("value = 2\n", {})]
    result = await flow.execute()
    assert result["status"] == "blocked"
    assert "no correction was attempted" in result["error"]
    assert len(flow.prompts) == 1


def test_merging_review_feedback_preserves_security_and_case_sensitive_file_paths():
    finding = "src/Cart.py:42 — Check the response."
    reviews = [
        report("bugs", "changes_requested", ["[High][Correctness] " + finding]),
        report(
            "quality",
            "changes_requested",
            [
                "[Low][Security] " + finding,
                "[Medium][Testing] " + finding.replace("Cart", "cart"),
            ],
        ),
    ]
    first, second = actionable_findings(reviews)
    assert (first["severity"], first["category"]) == ("High", "Security")
    assert second["finding"].startswith("src/cart.py:")


async def test_long_validation_log_keeps_final_assertion_in_the_correction(flow):
    flow.checks(
        "from app import value; import sys; print('progress ' * 1000, file=sys.stderr); "
        "assert value == 3, 'wrong total'"
    )
    flow.edits = [("value = 2\n", {}), ("value = 3\n", {})]
    flow.verdicts = [("pass", [])]
    assert (await flow.execute())["status"] == "pr_open"
    diagnostic = flow.context(1)["failed_check"]["output"]
    assert "output shortened" in diagnostic
    assert "AssertionError: wrong total" in diagnostic
    assert len(diagnostic) <= 1800


def test_long_diagnostic_does_not_splice_around_sensitive_sections():
    from opswatch.repair_feedback import check_diagnostic

    lines = "started\n" + "progress\n" * 100 + "password:\n" + "x" * 1800 + "\nprivate tail"
    detail = check_diagnostic(lines)
    assert "started" in detail
    assert "private tail" not in detail and "xxx" not in detail


async def test_busy_publication_receipt_does_not_repeat_github(flow, transient_writer, monkeypatch):
    flow.edits = [("value = 2\n", {})]
    flow.verdicts = [("pass", [])]

    async def command(argv, **options):
        result = await flow.run(argv, **options)
        if argv[:3] == ["gh", "pr", "create"]:
            transient_writer(flow.store)
        return result

    monkeypatch.setattr(repairs, "run", command)
    result = await flow.execute()
    assert result["status"] == "pr_open", result
    assert len(flow.published) == len(flow.prompts) == len(flow.reviewed) == 1
