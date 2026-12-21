from __future__ import annotations

import html
import os
import re
import time
from datetime import datetime
from urllib.parse import quote, urlencode, urlsplit
from zoneinfo import ZoneInfo

from .config import Config
from .health import applicable, monitor_status, periodic, recent_sample
from .notifications import quiet_resolution
from .redact import redact_text


def stamp(timestamp: float, timezone: str) -> str:
    return datetime.fromtimestamp(timestamp, ZoneInfo(timezone)).strftime("%d %b %H:%M:%S %Z")


def short(value, limit: int = 200) -> str:
    text = redact_text(str(value), max(limit * 2, 1200))
    data = text.encode("utf-16-le")
    return text if len(data) <= limit * 2 else data[: limit * 2].decode("utf-16-le", errors="ignore") + "…"


def evidence_text(evidence: dict) -> str:
    lines = []
    status = evidence.get("http_status", evidence.get("status"))
    if isinstance(status, (int, float)) and status:
        latency = evidence.get("latency_ms")
        lines.append(f"HTTP {status}" + (f" · {latency:g} ms" if isinstance(latency, (int, float)) else ""))
    elif status:
        lines.append("Deployment: " + short(status))
    if evidence.get("state"):
        lines.append("Deployment: " + short(evidence["state"]))
    if evidence.get("mitigation") == "challenge":
        lines.append("Security challenge · application health unknown")
    latency = evidence.get("latency_ms")
    if not isinstance(status, (int, float)) and isinstance(latency, (int, float)):
        lines.append(f"Latency: {latency:g} ms")
    for key, label, limit in [
        ("path", "Path", 180),
        ("level", "Level", 40),
        ("message", "Error", 700),
        ("error", "Error", 700),
        ("culprit", "Location", 180),
        ("shortId", "Sentry", 80),
        ("count", "Reported events", 40),
        ("lastSeen", "Last seen", 80),
        ("interval_mean_ms", "Query average (ms)", 40),
        ("interval_calls", "Calls in interval", 40),
        ("threshold_ms", "Threshold (ms)", 40),
        ("query", "Query", 360),
        ("client_ip", "Client", 140),
        ("requests", "Probe requests", 40),
    ]:
        if evidence.get(key) is not None and evidence.get(key) != "":
            lines.append(label + ": " + short(evidence[key], limit))
    if evidence.get("distinct_probe_paths"):
        lines.append("Probe paths: " + short(", ".join(evidence["distinct_probe_paths"]), 200))
    if not lines:
        lines = [
            f"{key.replace('_', ' ').capitalize()}: {short(value, 200)}"
            for key, value in list(evidence.items())[:6]
        ]
    return short("\n".join(lines) or "See the incident record for details.", 1500)


def dashboard_link(config: Config, path: str) -> str | None:
    base = config.telegram.dashboard_url or os.environ.get("OPSWATCH_RELAY_URL", "")
    try:
        parsed = urlsplit(base)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
            or any(char.isspace() for char in base)
        ):
            return None
        return base.rstrip("/") + path
    except ValueError:
        return None


def next_step_text(value: str | None) -> str:
    nouns = {"diagnose": "an agent investigation", "fix": "a code repair", "incident": "incident evidence"}
    actions = {
        "diagnose": "Start an agent investigation",
        "fix": "Start a code repair",
        "incident": "Review incident evidence",
    }

    def translate(match):
        opening, verb, first, rest, closing = match.groups()
        label = (actions if verb else nouns)[first.lower()]
        trailing = re.sub(
            r"/([a-z]+)(?:\s+OW-[0-9]+)?", lambda item: nouns[item[1].lower()], rest, flags=re.I
        )
        return opening + label + trailing + closing

    return re.sub(
        r"""(?<!\S)([(\["'\x60“‘]*+)(?:(Use|Run|Send)\s++)?/(diagnose|fix|incident)"""
        r"""(?:\s++OW-[0-9]++)?+((?:[)\]"'\x60”’]*+[,;][(\["'\x60“‘]*+"""
        r"""/(?:diagnose|fix|incident)(?:\s++OW-[0-9]++)?+)*+)"""
        r"""([.,;:!?)\]"'\x60”’]*+)(?!\S)""",
        translate,
        value or "Review the recorded evidence.",
        flags=re.I,
    ).strip()


def incident_markup(item: dict, config: Config) -> dict | None:
    target = next((t for t in config.targets if t.id == item["target"]), None)
    buttons = []
    if target and target.url:
        parsed = urlsplit(target.url)
        if parsed.scheme == "https" and not parsed.username and not parsed.password:
            buttons.append(
                {"text": "Open app", "url": parsed._replace(path="", query="", fragment="").geturl()}
            )
    issue = item["evidence"].get("permalink")
    if issue:
        parsed = urlsplit(str(issue))
        if (
            parsed.scheme == "https"
            and (parsed.hostname or "").endswith(".sentry.io")
            and not parsed.username
            and not parsed.password
        ):
            buttons.append({"text": "Open issue", "url": str(issue)})
    if target and target.kind == "railway":
        url = (
            f"https://railway.com/project/{quote(target.project, safe='')}"
            f"/service/{quote(target.service, safe='')}"
        )
        buttons.append(
            {"text": "Open service", "url": url + "?" + urlencode({"environmentId": target.environment})}
        )
    elif target and target.kind == "vercel":
        scope = config.account_for(target).scope
        if scope:
            buttons.append(
                {
                    "text": "Open project",
                    "url": f"https://vercel.com/{quote(scope, safe='')}/{quote(target.project, safe='')}",
                }
            )
    rows = [buttons[:3]] if buttons else []
    url = dashboard_link(config, "/incidents?" + urlencode({"ref": item["ref"]}))
    if url:
        rows.insert(0, [{"text": "Open incident", "url": url}])
    actions = []
    if config.telegram.interactive_controls:
        actions = [
            {"text": "Evidence", "callback_data": f"ow:incident:{item['ref']}"},
            {"text": "Diagnose", "callback_data": f"ow:diagnose:{item['ref']}"},
        ]
        if (
            config.repair.enabled
            and target
            and target.enabled
            and target.repair_repo
            and item["kind"] not in {"monitoring", "security"}
            and item.get("status") != "resolved"
            and item.get("event") != "resolved"
        ):
            actions.append({"text": "Start fix", "callback_data": f"ow:fix:{item['ref']}"})
    if actions:
        rows.append(actions)
    return {"inline_keyboard": rows} if rows else None


def _revision_summary(revision: dict | None) -> str:
    if not isinstance(revision, dict):
        return ""
    dep_id = revision.get("deployment_id")
    sha = str(revision.get("commit_sha") or "")[:8]
    if dep_id and sha:
        return f"{dep_id} ({sha})"
    return str(dep_id or sha)


def _item_recurrence(item: dict) -> dict | None:
    recurrence = item.get("recurrence")
    if isinstance(recurrence, dict):
        return recurrence
    timeline = item.get("timeline")
    if isinstance(timeline, dict) and isinstance(timeline.get("recurrence"), dict):
        return timeline["recurrence"]
    return None


def _recurrence_block(item: dict) -> str:
    recurrence = _item_recurrence(item)
    if not isinstance(recurrence, dict):
        return ""
    lines = []
    prior_repair = recurrence.get("prior_repair_ref")
    prior_incident = recurrence.get("prior_incident_ref")
    if prior_repair or prior_incident:
        linked = " · ".join(p for p in (prior_repair, prior_incident) if p)
        if recurrence.get("after_verified_recovery"):
            lines.append(f"Returned after verified recovery ({linked})")
        else:
            lines.append(f"Linked earlier attempt: {linked}")
    if failing := _revision_summary(recurrence.get("failing_revision")):
        lines.append(f"Current revision: {failing}")
    if working := _revision_summary(recurrence.get("last_known_working_revision")):
        lines.append(f"Last known working revision: {working}")
    if recurrence.get("auto_repair_paused"):
        lines.append("Automatic repairs paused while you review.")
    if not lines:
        return ""
    return f"<b>Recurrence</b>\n{html.escape(short(chr(10).join(lines), 450))}\n\n"


def _timeline_block(item: dict) -> str:
    timeline = item.get("timeline")
    if not isinstance(timeline, dict) or not timeline.get("steps"):
        return ""
    lines = [f"Status: {timeline.get('label') or timeline.get('status', 'Unverified')}"]
    for step in timeline.get("steps", []):
        if isinstance(step, dict) and step.get("title") and step.get("label"):
            lines.append(f"- {step['title']}: {step['label']}")
    if working := _revision_summary(timeline.get("last_known_working_revision")):
        lines.append(f"Last known working revision: {working}")
    return f"<b>Timeline</b>\n{html.escape(short(chr(10).join(lines), 500))}\n\n"


def incident_message(item: dict, config: Config) -> str:
    resolved = item.get("event") == "resolved" or item["status"] == "resolved"
    recurred = item.get("event") == "recurred" or _item_recurrence(item) is not None
    quiet = resolved and quiet_resolution(item)
    quiet_query = quiet and item["kind"] == "query performance"
    badge = (
        "RECURRED"
        if recurred and not resolved
        else "QUIET"
        if quiet
        else "RECOVERED"
        if resolved
        else item["severity"].upper()
    )
    icon = "⚪" if quiet else "🟢" if resolved else "🔴" if item["severity"] == "critical" else "🟡"
    names = {t.id: t.name for t in config.targets}
    name = names.get(item["target"], item["target"])
    title = (
        "No recent sample for this query"
        if quiet_query
        else "No matching events in the quiet period"
        if quiet
        else "Check passed again"
        if resolved
        else item["title"]
    )
    evidence = evidence_text(item["evidence"])
    action = (
        "The sample contains no qualifying interval. Query speed is unverified."
        if quiet_query
        else "Observation stopped. This does not confirm a code fix."
        if quiet
        else "Recovery confirmed by repeated checks"
        if resolved
        else item["action"]
    )
    if quiet_query:
        measured_at = item["evidence"]["recovery"].get("last_slow_at")
        if isinstance(measured_at, (int, float)):
            evidence = f"Last slow sample · {stamp(measured_at, config.timezone)}\n{evidence}"
    target = next((t for t in config.targets if t.id == item["target"]), None)
    environment = (target.environment_name or target.environment) if target else ""
    if len(environment) > 30:
        environment = ""
    context = (environment.capitalize() + " · ") if environment else ""
    context += f"{target.kind.capitalize()} · " if target else ""
    repeat = f" · {item['occurrences']} observations" if item.get("occurrences", 1) > 1 else ""
    action_text = (
        "" if action == "No action taken" else f"<b>Action</b>\n{html.escape(short(action, 220))}\n\n"
    )
    recurrence_text = _recurrence_block(item)
    timeline_text = _timeline_block(item)
    return (
        f"{icon} <b>{badge} · {html.escape(short(name, 100))}</b>\n"
        f"<b>{html.escape(short(title, 180))}</b>\n"
        f"{html.escape(context)}{html.escape(stamp(item['updated'], config.timezone))}\n\n"
        f"<b>Evidence</b>\n<pre>{html.escape(evidence)}</pre>\n"
        f"{recurrence_text}"
        f"{timeline_text}"
        f"{action_text}"
        f"<b>Next</b>\n{html.escape(short(next_step_text(item['next_step']), 450))}\n\n"
        f"<code>{item['ref']}</code>{html.escape(repeat)}"
    )


def _target_status(rows: list[dict], now: float, interval: int, live: bool) -> str:
    if not rows:
        return "WAITING"
    fresh = [r for r in rows if recent_sample(r["checked"], now, interval)]
    if not live or not fresh:
        return "STALE"
    if any(r["healthy"] == 0 for r in fresh) or any(
        r["healthy"] == 0 and r["kind"] in {"application error", "security"} for r in rows
    ):
        return "ATTENTION"
    if any(r["kind"] == "query performance" and r.get("evidence", {}).get("quiet") is False for r in rows):
        return "ATTENTION"
    scheduled = [r for r in rows if periodic(r)]
    if not scheduled or any(not recent_sample(r["checked"], now, interval) for r in scheduled):
        return "STALE"
    if any(r["healthy"] is None for r in scheduled):
        return "UNKNOWN"
    return "OK"


def status_message(
    checks: list[dict], config: Config, heartbeat: float | None = None, *, one_shot: bool = False
) -> str:
    groups: dict[str, list] = {}
    for check in checks:
        groups.setdefault(check["target"], []).append(check)
    now = time.time()
    monitor = monitor_status(heartbeat, now)
    lines = ["<b>OpsWatch status</b>", html.escape(stamp(now, config.timezone))]
    lines.append("One-time check" if one_shot else f"Monitor · {monitor.replace('_', ' ')}")
    enabled = [t for t in config.targets if t.enabled]
    for target in enabled:
        rows = [r for r in groups.get(target.id, []) if applicable(target, r["key"])]
        state = _target_status(rows, now, target.interval_seconds, one_shot or monitor == "running")
        lines.append(f"<b>{state}</b> · {html.escape(target.name)}")
    if not enabled:
        lines.append("No enabled targets. Run opswatch discover.")
    if heartbeat:
        lines.append(f"\nLast monitor cycle {html.escape(stamp(heartbeat, config.timezone))}")
    lines.append(
        "\nAsk Hermes for OpsWatch status, incident evidence, or slow queries."
        if config.telegram.mode == "hermes"
        else "\n/incident OW-0001 · /incidents · /queries · /model"
    )
    return "\n".join(lines)


def text_message(text: str) -> str:
    return html.escape(redact_text(text, 3000))


def repair_markup(job: dict, config: Config | None = None) -> dict | None:
    rows = []
    if config is None or config.telegram.interactive_controls:
        actions = [{"text": "Refresh progress", "callback_data": f"ow:repair:{job['id']}"}]
        if job["status"] in {"queued", "preparing", "coding", "validating", "reviewing"}:
            actions.append({"text": "Cancel fix", "callback_data": f"ow:cancelfix:{job['id']}"})
        rows = [actions, [{"text": "Incident evidence", "callback_data": f"ow:incident:{job['incident']}"}]]
    if config and (dashboard := dashboard_link(config, "/agents")):
        rows.insert(0, [{"text": "Open agent work", "url": dashboard}])
    url = str(job.get("pr_url", ""))
    parsed = urlsplit(url)
    if parsed.scheme == "https" and parsed.netloc == "github.com" and "/pull/" in parsed.path:
        rows.insert(0, [{"text": "Review draft PR", "url": url}])
    return {"inline_keyboard": rows} if rows else None
