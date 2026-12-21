"""Reduce an offline scanner result to local remediation metadata, never source or matches."""

from __future__ import annotations

import re
import time
from collections import Counter
from itertools import islice
from pathlib import Path, PurePosixPath

from .review_safety import credential_lines, safe_report_text
from .scan_dependencies import dependency_inputs
from .scan_tree import Tree
from .scan_workflows import workflow_findings

SEVERITIES = ("critical", "high", "medium", "low", "unknown")
MAX_FINDINGS = 500
MAX_DB_AGE = 48 * 3600
_SAFE_VALUE = re.compile(r"[A-Za-z0-9@._/+,:~!*<=>^|(); -]{1,180}")
_RULE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,90}")


def _safe(value):
    if not isinstance(value, str) or not _SAFE_VALUE.fullmatch(value) or "://" in value:
        return "[redacted]"
    return safe_report_text(value, 180)


def _location(name):
    return safe_report_text(name, 240) if len(name) <= 240 else "[long path]"


def _line(issue):
    number = issue.get("StartLine") or (issue.get("CauseMetadata") or {}).get("StartLine")
    return number if type(number) is int and 0 < number <= 100_000_000 else None


def _findings(result, path):
    for field, kind, key in (
        ("Vulnerabilities", "dependency", "VulnerabilityID"),
        ("Misconfigurations", "configuration", "ID"),
        ("Secrets", "credential", "RuleID"),
    ):
        items = result.get(field, [])
        if not isinstance(items, list):
            raise ValueError("Invalid finding list.")
        for item in items:
            if kind == "configuration" and item.get("Status") in {"PASS", "EXCEPTION"}:
                continue
            level = item.get("Severity", "UNKNOWN").lower()
            rule = item[key]
            if not _RULE.fullmatch(rule):
                raise ValueError("Invalid scanner rule.")
            finding = {
                "kind": kind,
                "severity": level if level in SEVERITIES else "unknown",
                "rule": _safe(rule),
                "path": _location(path),
                "line": _line(item),
            }
            if kind == "dependency":
                finding.update(
                    package=_safe(item["PkgName"]),
                    installed=_safe(item["InstalledVersion"]),
                    fixed=_safe(item["FixedVersion"]) if item.get("FixedVersion") else None,
                )
            elif kind == "configuration":
                # Embedded rule titles are static. Message and CauseMetadata may contain source.
                finding["title"] = safe_report_text(item["Title"], 180)
            else:
                finding["title"] = "Inspect privately. Revoke and replace any real credential."
            yield finding


def summarize(document: dict, tree: Tree, source: Path, updated: float | None) -> dict:
    if (
        document.get("SchemaVersion") != 2
        or document.get("ArtifactType") != "filesystem"
        or document.get("ArtifactName") != "/source"
        or not isinstance(document.get("Results", []), list)
    ):
        raise ValueError("Invalid scan report.")
    expected, unresolved = dependency_inputs(source, tree.paths)
    # IaC tools can group a module or a chart under a single directory target.
    modules = {str(PurePosixPath(path).parent) for path in tree.paths if path.endswith((".tf", ".tf.json"))}
    charts = {
        str(PurePosixPath(path).parent) for path in tree.paths if PurePosixPath(path).name == "Chart.yaml"
    }
    findings = list(islice(workflow_findings(source, sorted(tree.paths), _location), MAX_FINDINGS + 1))
    checked, configs = {}, set()
    warnings = []
    if any(item["rule"] == "CI-COVERAGE" for item in findings):
        warnings.append("Some GitHub Actions files could not be fully checked.")
    if len(findings) > MAX_FINDINGS:
        warnings.append(
            "Workflow findings exceeded the reporting limit. Check the remaining workflows locally."
        )
    findings.extend(tree.assets.findings(_location))
    flagged = set()
    if tree.omitted:
        reasons = ", ".join(f"{count} {key}" for key, count in sorted(tree.skipped.items()))
        warnings.append("Omitted tracked entries · " + (reasons or str(tree.omitted)))
    if updated is None:
        warnings.append("Dependency database unavailable. Run opswatch scan-db, then scan again.")
    elif not -300 <= time.time() - updated <= MAX_DB_AGE:
        warnings.append(
            "Dependency database date is stale or invalid. Run opswatch scan-db, then scan again."
        )
    for result in document.get("Results", []):
        target = result["Target"]
        path = (
            "." if target in {"/source", "/source/"} else target.removeprefix("/source/").removeprefix("./")
        )
        module = result["Class"] == "config" and (
            (result.get("Type") == "terraform" and path in modules)
            or (result.get("Type") in {"helm", "kubernetes"} and path in charts)
        )
        if path not in tree.paths and not module:
            raise ValueError("Unknown scan target.")
        if result["Class"] in {"lang-pkgs", "os-pkgs"}:
            packages = result.get("Packages", [])
            if not isinstance(packages, list):
                raise ValueError("Invalid package inventory.")
            if packages and updated is not None:
                checked[path] = sum(bool(p.get("Name") and p.get("Version")) for p in packages)
                if checked[path] < len(packages):
                    unresolved.add(path)
        if result["Class"] == "config":
            configs.add(path)
        for item in _findings(result, path):
            findings.append(item)
            if item["kind"] == "credential":
                flagged.add((path, item["line"]))
    remaining = MAX_FINDINGS
    for path in sorted(tree.paths):
        for line in credential_lines(source / path):
            if (path, line) in flagged:
                continue
            if not remaining:
                warnings.append(
                    "Additional credential markers exceeded the reporting limit. Inspect locally."
                )
                break
            findings.append(
                {
                    "kind": "credential",
                    "severity": "high",
                    "rule": "CREDENTIAL-MARKER",
                    "line": line,
                    "path": _location(path),
                    "title": "Inspect privately. Revoke and replace any real credential.",
                }
            )
            remaining -= 1
        else:
            continue
        break
    unresolved.update(expected.difference(checked))
    if unresolved:
        warnings.append("Some dependency inputs lack a matching lockfile or full version coverage.")
    # Overlapping package paths can surface the same advisory repeatedly.
    unique = {tuple(item.items()): item for item in findings}
    ordered = sorted(
        unique.values(),
        key=lambda item: (
            SEVERITIES.index(item["severity"]),
            item["kind"],
            item["path"],
            item["line"] or 0,
            item["rule"],
        ),
    )
    return {
        "head_sha": tree.revision,
        "files": tree.files,
        "omitted_files": tree.omitted,
        "omission_counts": dict(tree.skipped),
        "binary_files": tree.binary,
        "checked_assets": tree.assets.checked,
        "configs": len(configs),
        "database_updated": updated,
        "manifests": len(expected.union(checked)),
        "checked_manifests": len(checked),
        "packages": sum(checked.values()),
        "unresolved": len(unresolved),
        "unresolved_paths": [_location(path) for path in sorted(unresolved)[:20]],
        "inventory": [{"path": _location(path), "packages": n} for path, n in sorted(checked.items())[:50]],
        "finding_count": len(ordered),
        "by_severity": dict(Counter(item["severity"] for item in ordered)),
        "by_kind": dict(Counter(item["kind"] for item in ordered)),
        "findings": ordered[:MAX_FINDINGS],
        "warnings": warnings,
        "status": "partial" if warnings else "complete",
    }
