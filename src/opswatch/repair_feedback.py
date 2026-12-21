"""Turn recorded review and check outcomes into bounded feedback for the coding agent.

Everything here originates from a model or a repository command. Labels only affect
ordering and wording. They never decide whether a patch can be published.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from .redact import redact_text
from .review_report import split_finding
from .review_safety import safe_report_text

# Findings recorded before labels existed could be serious. Keep them above Medium.
_RANK = {"High": 0, None: 1, "Medium": 2, "Low": 3}
# Exit 126/127 means the command itself could not start. Another edit cannot fix that.
_FAILED_COMMAND = re.compile(r"\S+ exited (?!12[67]:)\d+:")
_HIDDEN = re.compile(r"(?:redacted|omitted)\]", re.I)


def check_label(value) -> str:
    """Older records can contain full commands and private arguments."""
    if re.fullmatch(r"(?:Setup|Check) [0-9]+ of [0-9]+(?: \([\w.+-]{1,80}\))?", str(value)):
        return str(value)
    return "Configured command (inspect locally)"


def safe_output(text: str, limit: int) -> str:
    """Keep only the lines before the first sensitive one. A value can follow its name."""
    text = redact_text(text, len(text) + 1)
    kept = []
    length = 0
    for line in text.splitlines():
        if length >= limit:
            break
        if safe_report_text(line, len(line)) != line:
            kept.append("[remaining output redacted]")
            break
        kept.append(line)
        length += len(line) + 1
    # Scan the whole result again for anything that only matches across lines.
    result = "\n".join(kept)
    if redact_text(result, len(result) + 1) != result:
        return "[output redacted]"
    return result[:limit]


def check_diagnostic(output: str) -> str:
    """Keep the final assertion after long progress logs, only if the whole output is safe."""
    if safe_report_text(output, len(output) + 1) != output:
        # Never splice around a sensitive section. Keep only the leading safe lines.
        return safe_output(output, 1500)
    if len(output) <= 1500:
        return output
    return output[:350] + "\n[output shortened]\n" + output[-1100:]


class StepFailed(ValueError):
    """A configured step failed. Only a check the patch can influence is correctable."""

    def __init__(self, check: str | None, error: str, *, correctable: bool = False):
        super().__init__(error)
        self.check, self.error, self.correctable = check, error, correctable

    def feedback(self) -> dict:
        return {"failed_check": self.check, "output": self.error}


def step_failure(label, number, total, argv, error, seconds) -> StepFailed:
    # Name the configured step without disclosing arguments or private paths.
    check = f"{label} {number} of {total} ({Path(argv[0]).name})"
    if isinstance(error, TimeoutError):
        return StepFailed(check, f"The command did not finish within {seconds} seconds.")
    return StepFailed(
        check,
        safe_output(str(error) or type(error).__name__, 1800),
        correctable=label == "Check"
        and isinstance(error, RuntimeError)
        and bool(_FAILED_COMMAND.match(str(error))),
    )


def _latest_round(reviews) -> list[dict]:
    current = max((review["round"] for review in reviews), default=0)
    return [review for review in reviews if review["round"] == current]


def actionable_findings(reviews: list[dict]) -> list[dict]:
    """Merge exact repeats from both reviewers in the latest round, most severe first."""
    unique: dict[str, dict] = {}
    for review in _latest_round(reviews):
        for text in review.get("findings") or []:
            level, category, detail = split_finding(text)
            severity = level or None
            body = safe_report_text(detail, 600)
            key = detail
            if _HIDDEN.search(body):
                # Different findings can read the same once their details are hidden.
                key = f"{len(unique)}:{key}"
            entry = unique.setdefault(
                key,
                {
                    "severity": severity,
                    "category": category or None,
                    "reviewers": [],
                    "finding": body,
                },
            )
            if _RANK[severity] < _RANK[entry["severity"]]:
                entry["severity"] = severity
                if entry["category"] != "Security":
                    entry["category"] = category or None
            if category == "Security":
                entry["category"] = category
            if review["role"] not in entry["reviewers"]:
                entry["reviewers"].append(review["role"])
    ranked = sorted(unique.values(), key=lambda entry: _RANK[entry["severity"]])
    return [{"id": f"F{number}", **entry} for number, entry in enumerate(ranked, start=1)]


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}" if number == 1 else f"{number} {noun}s"


def review_failure(reviews: list[dict], *, corrected_check: bool, unpublished: str = "No PR created.") -> str:
    """Explain why the latest reviews stopped publication."""
    latest = _latest_round(reviews)
    if incomplete := [review["role"] for review in latest if review["verdict"] == "blocked"]:
        names = " and ".join("bug" if role == "bugs" else "code quality" for role in incomplete)
        return f"The {names} review could not be completed. {unpublished}"
    findings = actionable_findings(reviews)
    high = sum(entry["severity"] == "High" for entry in findings)
    remaining = _count(len(findings), "finding") + (f", {high} high severity" if high else "")
    reason = (
        "Reviewers require changes, and the only correction pass was used to fix a failed check"
        if corrected_check
        else "Reviewers still require changes after correction"
    )
    return f"{reason} ({remaining}). {unpublished}"


def prior_attempt(job: dict) -> dict | None:
    """Summarize what stopped an earlier attempt. Its patch is not part of the new worktree."""
    if job["status"] not in {"blocked", "interrupted", "cancelled", "closed"}:
        return None
    feedback = {
        "failed_check": check_label(job["failed_check"]) if job.get("failed_check") else None,
        "reason": safe_output(str(job.get("error") or ""), 1800),
        "findings": actionable_findings(job.get("reviews") or []),
        # Progress notes from an attempt that never finished coding are not an outcome.
        "agent_notes": safe_output(str(job.get("summary") or ""), 1800)
        if job["status"] == "closed" or job.get("blocked_phase") in {"coding", "validating", "reviewing"}
        else None,
    }
    feedback = {key: value for key, value in feedback.items() if value}
    if not feedback:
        return None
    outcome = "pull request closed without merging" if job["status"] == "closed" else job["status"]
    return {
        "attempt": job["id"],
        "outcome": outcome,
        "stopped_during": job.get("blocked_phase") or job.get("interrupted_phase"),
        **feedback,
    }


def report_schema(findings: list[dict]) -> dict:
    properties = {
        "outcome": {"type": "string", "enum": ["fixed", "blocked"]},
        "summary": {"type": "string"},
    }
    if findings:
        properties["responses"] = {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string", "enum": [entry["id"] for entry in findings]},
                    "action": {"type": "string", "enum": ["fixed", "disputed"]},
                    "evidence": {"type": "string"},
                },
                "required": ["id", "action", "evidence"],
                "additionalProperties": False,
            },
        }
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


def read_report(path: Path) -> dict:
    try:
        report = json.loads(path.read_text())
    except (OSError, ValueError):
        report = None
    return validate_report(report)


def validate_report(report) -> dict:
    if (
        not isinstance(report, dict)
        or report.get("outcome") not in ("fixed", "blocked")
        or not isinstance(report.get("summary"), str)
    ):
        raise ValueError("The coding agent did not return a valid report. Its changes were not used.")
    return report


def _answers(findings: list[dict], responses) -> dict[str, dict]:
    """Accept one complete answer per known finding. Conflicting answers count as none."""
    known = {entry["id"] for entry in findings}
    answers: dict[str, dict | None] = {}
    for response in responses if isinstance(responses, list) else []:
        if not isinstance(response, dict):
            continue
        ref = response.get("id")
        if not isinstance(ref, str) or ref not in known:
            continue
        evidence = response.get("evidence")
        valid = (
            ref not in answers
            and response.get("action") in ("fixed", "disputed")
            and isinstance(evidence, str)
            and evidence.strip()
        )
        answers[ref] = response if valid else None
    return {ref: response for ref, response in answers.items() if response}


def correction_notes(findings: list[dict], report: dict) -> str:
    """Account for every finding. These are the agent's claims, so fresh reviews still decide."""
    if not findings:
        return ""
    answers = _answers(findings, report.get("responses"))
    grouped = {"fixed": [], "disputed": [], "unanswered": []}
    for entry in findings:
        answer = answers.get(entry["id"])
        grouped[answer["action"] if answer else "unanswered"].append(entry)
    counts = ", ".join(f"{len(entries)} {action}" for action, entries in grouped.items() if entries)
    lines = [f"Agent's response to {_count(len(findings), 'review finding')}: {counts}."]
    for entry in grouped["disputed"]:
        evidence = safe_report_text(answers[entry["id"]]["evidence"].strip(), 240)
        lines.append(f"Disputed: {entry['finding'][:120]} Reason: {evidence}")
    for entry in grouped["unanswered"]:
        lines.append(f"Unanswered: {entry['finding'][:120]}")
    return "\n".join(lines)
