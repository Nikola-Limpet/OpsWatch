"""Offline safety review with an explicit, credential-free relay access check."""

from __future__ import annotations

import json
import os
from collections import Counter
from ipaddress import ip_address
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import yaml

from .codex_runtime import codex_model
from .config import Config, Target, load_config, relay_origin

_REDIRECTS = {301, 302, 303, 307, 308}
_HTTPS = "https://"


def _loopback(host: str | None) -> bool:
    if not host:
        return False
    try:
        return ip_address(host).is_loopback
    except ValueError:
        return host.casefold().rstrip(".") == "localhost"


def _controls(config: Config) -> dict:
    controls = {"blocking_policy": "off", "repairs": "off", "ingest": "off"}
    controls["nightly_trust"] = config.repair.nightly_trust
    if config.policy.auto_block:
        controls["blocking_policy"] = "dry_run" if config.policy.dry_run else "live"
    if config.repair.enabled:
        controls["repairs"] = "automatic" if config.repair.auto_fix else "manual"
    if config.ingest.enabled:
        controls["ingest"] = "loopback" if _loopback(config.ingest.host) else "network"
    return controls


def _finding(check: str, action: str, target: str | None = None) -> dict:
    result = {"check": check, "action": action}
    if target is not None:
        result["target"] = target
    return result


def _permission_findings(config: Config):
    if os.name != "posix":
        return
    data = Path(config.data_dir)
    paths = {
        "data_directory": data,
        "database": data / "opswatch.sqlite3",
        "database_wal": data / "opswatch.sqlite3-wal",
        "database_shm": data / "opswatch.sqlite3-shm",
    }
    if config._source_path:
        paths["configuration"] = config._source_path
        paths["environment"] = config._source_path.parent / ".env"
    for name, path in paths.items():
        try:
            mode = path.stat().st_mode
        except FileNotFoundError:
            continue
        if mode & 0o077:
            yield _finding(name, "Review group and other access. Restrict permissions to the owner.")


def _ingest_findings(config: Config, targets: list[Target], network: bool):
    if not config.ingest.enabled:
        return
    if network:
        yield _finding("ingest_listener", "Bind to loopback or restrict access and protect traffic with TLS.")
    # Compare in memory only. Aliases can refer to the same secret.
    sources = {t.id: os.environ.get(t.ingest_secret_env, "").strip() for t in targets if t.ingest_secret_env}
    if not sources:
        yield _finding("ingest_sources", "Set an ingest secret for an enabled target or turn ingestion off.")
    counts = Counter(sources.values())
    for identity, value in sources.items():
        if not value:
            yield _finding("ingest_secret_missing", "Set the configured signing secret.", identity)
        elif counts[value] > 1:
            yield _finding("ingest_secret_shared", "Use a separate signing secret for each target.", identity)


def _probe_findings(target: Target):
    if target.url and target.kind in {"http", "vercel", "railway"}:
        url = urlsplit(target.url)
        if url.username is not None:
            yield _finding(
                "url_credentials", "Move URL credentials to a private headers variable.", target.id
            )
        if target.headers_env and url.scheme == "http" and not _loopback(url.hostname):
            yield _finding("probe_transport", "Use HTTPS for probes with private headers.", target.id)


def _target_findings(config: Config, targets: list[Target], live: bool):
    if live and not config.policy.allow_cidrs and any(t.blocker.kind != "none" for t in targets):
        yield _finding("block_allowlist", "Review trusted operator and proxy ranges before live blocking.")
    for target in targets:
        yield from _probe_findings(target)
        if not live:
            continue
        if target.blocker.permanent:
            yield _finding(
                "permanent_block", "Confirm how to remove a permanent ban or use dry run.", target.id
            )
        if target.blocker.kind == "webhook" and not os.environ.get(target.blocker.token_env, "").strip():
            yield _finding("block_token_missing", "Set the firewall webhook token or use dry run.", target.id)


def _login_redirect(location):
    try:
        url = urlsplit(location)
    except ValueError:
        return False
    if url.scheme and url.scheme != "https":
        return False
    return any(
        part.casefold() in {"login", "signin", "sign-in", "sso", "sso-api"} for part in url.path.split("/")
    )


def vercel_sso_challenge(requested: str, status: int | None, location: str) -> bool:
    """Only authorize a second anonymous GET to the original URL. Never accept a redirect as denial."""
    if status != 302 or not requested.startswith(_HTTPS) or len(location) > 4096:
        return False
    try:
        redirect = urlsplit(location)
        params = parse_qs(redirect.query, keep_blank_values=True, strict_parsing=True, max_num_fields=8)
    except ValueError:
        return False
    nonce = params.get("nonce", [])
    return (
        redirect.scheme == "https"
        and redirect.netloc == "vercel.com"
        and redirect.path == "/sso-api"
        and not redirect.fragment
        and params.get("url") == [requested]
        and len(nonce) == 1
        and bool(nonce[0].strip())
    )


def relay_sso_challenge(requested: str, status: int | None, location: str) -> bool:
    """A sign-in gateway may give JSON clients an explicit 401 or 403 on the same path."""
    if status not in _REDIRECTS or not requested.startswith(_HTTPS) or len(location) > 4096:
        return False
    if not location.isascii() or any(c.isspace() or c == "\\" or not c.isprintable() for c in location):
        return False
    if not location.startswith(_HTTPS) or not _login_redirect(location):
        return False
    redirect = urlsplit(location)
    if redirect.hostname == "vercel.com" or "sso-api" in redirect.path.casefold().split("/"):
        # Never fall through to generic login handling on a malformed Vercel challenge.
        return vercel_sso_challenge(requested, status, location)
    try:
        relay_origin(_HTTPS + redirect.netloc)
    except ValueError:
        return False
    return "%" not in redirect.netloc and not redirect.fragment


def relay_probe_headers(as_json: bool) -> dict[str, str]:
    return {"Cache-Control": "no-cache, no-store", "Accept": "application/json" if as_json else "*/*"}


RELAY_ACCESS_PROBLEMS = {
    "relay_access": "An anonymous request succeeded. Verify access protection on all dashboard deployments.",
    "relay_login_redirect": (
        "Possible sign-in redirect. Anonymous denial remains unverified. Check SSO protection."
    ),
    "relay_unverified": "Could not confirm an anonymous access denial. Check deployment protection.",
}


def relay_access_problem(status: int | None, location: str) -> str | None:
    if status in {401, 403}:
        return None
    if status and 200 <= status < 300:
        return "relay_access"
    if status in _REDIRECTS and _login_redirect(location):
        return "relay_login_redirect"
    return "relay_unverified"


def _anonymous_response(requested: str, *, as_json: bool) -> tuple[int | None, str]:
    try:
        with httpx.stream(
            "GET",
            requested,
            headers=relay_probe_headers(as_json),
            follow_redirects=False,
            trust_env=False,
            timeout=5,
        ) as response:
            return response.status_code, response.headers.get("location", "")
    except (httpx.HTTPError, httpx.InvalidURL, OSError):
        return None, ""


def _relay_checks(controls: dict):
    try:
        origin = relay_origin(os.environ.get("OPSWATCH_RELAY_URL", ""))
    except ValueError:
        yield _finding("relay_origin", "Configure the private dashboard origin in OPSWATCH_RELAY_URL.")
        return
    for label, path in (("dashboard", "/"), ("snapshot", "/api/snapshot")):
        # Never use bridge headers, prior cookies, environment proxies, or redirect destinations.
        # Inspect status and redirect shape only. Never retain the destination or read the body.
        requested = origin + path
        key = f"relay_{label}"
        status, location = _anonymous_response(requested, as_json=False)
        if relay_sso_challenge(requested, status, location):
            controls[key + "_challenge"] = f"HTTP {status}"
            status, location = _anonymous_response(requested, as_json=True)
        controls[key] = f"HTTP {status}" if status is not None else "unreachable"
        if problem := relay_access_problem(status, location):
            yield _finding(problem, RELAY_ACCESS_PROBLEMS[problem], label)


def safety_report(config: Config, *, check_relay: bool = False) -> dict:
    controls = _controls(config)
    targets = [t for t in config.targets if t.enabled]
    findings = [
        *_permission_findings(config),
        *_ingest_findings(config, targets, controls["ingest"] == "network"),
        *_target_findings(config, targets, controls["blocking_policy"] == "live"),
    ]
    for route, active in (
        ("nightly_coding", os.environ.get("OPSWATCH_CODING_BACKEND") == "t3-nightly"),
        ("nightly_reviews", os.environ.get("OPSWATCH_NIGHTLY_REVIEW_PROJECT")),
    ):
        if active:
            findings.append(
                _finding(
                    route,
                    "Nightly uses desktop full-access and prompt-only isolation. Use trusted inputs only.",
                )
            )
    if config.repair.enabled:
        try:
            codex_model(config)
        except ValueError as error:
            findings.append(_finding("repair_model", str(error)))
    if check_relay:
        relay = list(_relay_checks(controls))
        controls["relay"] = "review" if relay else "anonymous_requests_denied"
        findings.extend(relay)
    return {"status": "review" if findings else "ok", "controls": controls, "findings": findings}


def _safety_text(report: dict) -> str:
    lines = [f"OpsWatch local safety checks · {report['status'].upper()}"]
    for control, mode in report["controls"].items():
        lines.append(f"{control.replace('_', ' ')} · {mode.replace('_', ' ')}")
    for finding in report["findings"]:
        scope = " / ".join(filter(None, (finding.get("target"), finding["check"])))
        lines.append(f"- {scope} · {finding['action']}")
    return "\n".join(lines)


def safety_command(path: str, as_json: bool, *, check_relay: bool = False) -> int:
    try:
        report = safety_report(load_config(path), check_relay=check_relay)
    except (OSError, ValueError, KeyError, yaml.YAMLError):
        message = "Could not inspect local settings. Check configuration and file access."
        print(json.dumps({"status": "unavailable", "error": message}) if as_json else message)
        return 2
    print(json.dumps(report) if as_json else _safety_text(report))
    return 1 if report["findings"] else 0
