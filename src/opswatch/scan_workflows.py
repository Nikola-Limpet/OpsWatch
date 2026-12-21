"""Inspect the structure of Actions YAML without evaluating tags, templates or shell input."""

from __future__ import annotations

import re

import yaml
from yaml.nodes import MappingNode, ScalarNode, SequenceNode

_EVENT = re.compile(r"\$\{\{[^}]*\bgithub\s*\.\s*(?:event\b|head_ref\b)", re.I)
_EXTERNAL = re.compile(r"[\w.-]+/[\w./-]+@(.+)")
_SHA = re.compile(r"[0-9a-fA-F]{40}")


class _WorkflowLoader(yaml.BaseLoader):
    """Bound parsing even on malformed input. Preserve YAML 1.2 keys such as 'on'."""

    remaining = 30000
    depth = 0

    def compose_node(self, parent, index):
        self.remaining -= 1
        if self.remaining < 0 or self.depth >= 64 or self.check_event(yaml.AliasEvent):
            raise ValueError("Unsupported workflow structure")
        self.depth += 1
        try:
            return super().compose_node(parent, index)
        finally:
            self.depth -= 1


def _fields(node):
    if node is None:
        return {}
    if not isinstance(node, MappingNode):
        raise ValueError("Expected a mapping")
    fields = {}
    for key, value in node.value:
        if not isinstance(key, ScalarNode) or key.value in fields or key.value == "<<":
            raise ValueError("Ambiguous workflow key")
        fields[key.value] = value
    return fields


def _scalar(node):
    return node.value if isinstance(node, ScalarNode) else ""


def _triggers(value):
    if isinstance(value, SequenceNode):
        nodes = value.value
    elif isinstance(value, MappingNode):
        nodes = [key for key, _ in value.value]
    else:
        nodes = [value]
    return {_scalar(node): node for node in nodes}


def _permissions(block, broad):
    permissions = block.get("permissions")
    if _scalar(permissions) == "write-all":
        yield permissions, "CI-WRITE-ALL", "Restrict workflow permissions to the scopes each job needs."
    if broad and isinstance(permissions, MappingNode):
        for value in _fields(permissions).values():
            if _scalar(value) == "write":
                yield value, "CI-WRITE", "Grant write scopes only to specific trusted jobs."


def _checks(root, composite):
    fields = _fields(root)
    if not fields:
        raise ValueError("Empty workflow")
    jobs = [_fields(job) for job in _fields(fields.get("jobs")).values()]
    triggers = _triggers(fields.get("on"))
    privileged = {"pull_request", "pull_request_target", "workflow_run"}.intersection(triggers)
    if not composite:
        if event := triggers.get("workflow_run"):
            yield (
                event,
                "CI-WORKFLOW-RUN",
                "Verify the upstream workflow and artifacts before privileged use.",
            )
        if event := triggers.get("pull_request_target"):
            yield event, "CI-PR-TARGET", "Keep untrusted pull request code out of privileged jobs."
        if "permissions" not in fields and not (jobs and all("permissions" in job for job in jobs)):
            yield root, "CI-PERMISSIONS", "Set explicit minimum token permissions for this workflow."
    for block in (fields, *jobs, _fields(fields.get("runs"))):
        yield from _permissions(block, block is fields or privileged)
        steps = block.get("steps")
        if steps is not None and not isinstance(steps, SequenceNode):
            raise ValueError("Invalid workflow steps")
        actions = [_fields(v) for v in steps.value] if steps else []
        for step in (block, *actions):
            uses = step.get("uses")
            if _scalar(uses).startswith("docker://") and not re.fullmatch(
                r"docker://[^@\s]+@sha256:[0-9a-fA-F]{64}", _scalar(uses)
            ):
                yield uses, "CI-DOCKER-PIN", "Pin the Docker action to a reviewed SHA-256 digest."
            action = _EXTERNAL.fullmatch(_scalar(uses))
            if action and not _scalar(uses).startswith(".") and not _SHA.fullmatch(action[1]):
                yield uses, "CI-PIN", "Pin this external action to a reviewed full commit SHA."
            run = step.get("run")
            if _EVENT.search(_scalar(run)):
                yield run, "CI-EVENT-SHELL", "Pass event data through a quoted environment variable."


def workflow_findings(source, paths, location):
    for path in paths:
        composite = path.startswith(".github/actions/") and path.endswith(("/action.yml", "/action.yaml"))
        if not composite and not (path.startswith(".github/workflows/") and path.endswith((".yml", ".yaml"))):
            continue
        file = source / path
        try:
            if file.stat().st_size > 1024**2:
                raise ValueError("Oversized workflow")
            doc = yaml.compose(file.read_bytes(), Loader=_WorkflowLoader)
            for node, rule, title in _checks(doc, composite):
                yield {
                    "kind": "workflow",
                    "severity": "medium",
                    "rule": rule,
                    "path": location(path),
                    "line": node.start_mark.line + 1,
                    "title": title,
                }
        except (ValueError, yaml.YAMLError, RecursionError):
            yield {
                "kind": "workflow",
                "severity": "unknown",
                "rule": "CI-COVERAGE",
                "path": location(path),
                "line": None,
                "title": "Inspect this workflow manually. Its YAML could not be fully checked.",
            }
