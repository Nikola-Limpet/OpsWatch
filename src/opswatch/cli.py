from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

import httpx
import yaml

from .agent import Agent
from .config import Config, load_config
from .connectors import discover
from .formatting import incident_message, status_message
from .redact import redact_text
from .service import Service
from .storage import Store
from .telegram import PlainText
from .types import Observation


def plain(message: str) -> str:
    parser = PlainText()
    parser.feed(message)
    return "".join(parser.parts)


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(
        description="Monitor your development stack and ask Hermes for incident fixes."
    )
    root.add_argument("--config", default="config.local.yaml", help="Path to the local YAML configuration")
    commands = root.add_subparsers(dest="command", required=True)
    commands.add_parser("init", help="Create a local configuration without credentials")
    find = commands.add_parser("discover", help="Read project inventories through signed-in CLIs")
    find.add_argument(
        "--providers",
        nargs="+",
        choices=["railway", "vercel", "sentry", "neon"],
        default=["railway", "vercel", "sentry", "neon"],
    )
    commands.add_parser("check", help="Collect once without sending messages or changing firewalls")
    commands.add_parser("run", help="Run continuous monitoring and the configured Telegram mode")
    commands.add_parser("repair-worker", help="Process queued repairs under the configured policy")
    commands.add_parser("review-worker", help="Process independent pull request reviews")
    commands.add_parser("studio-worker", help="Process persistent agent chats, reports, and improvement jobs")
    commands.add_parser("cloud-bridge", help="Synchronize the private cloud dashboard from this computer")
    commands.add_parser(
        "install-cloud-service", help="Install the separate outbound dashboard bridge service"
    )
    repair = commands.add_parser("fix", help="Fix an incident in a draft PR, or push fixes to a reviewed PR")
    repair.add_argument("id", metavar="OW-0001|PR-0001", help="Incident or pull request review reference")
    repair.add_argument("--repo", help="Explicit configured repository ID for an unmapped target")
    commands.add_parser("repairs", help="List repair jobs")
    review = commands.add_parser("review-pr", help="Queue two read-only reviews for a mapped GitHub PR")
    review.add_argument("number", type=int, help="Pull request number")
    review.add_argument("--repo", required=True, help="Configured repository ID")
    commands.add_parser("reviews", help="List recent PR reviews and findings")
    outcomes = commands.add_parser("outcomes", help="Compare local review, repair and scan outcomes")
    outcomes.add_argument("--days", type=int, choices=(7, 30), default=7)
    outcomes.add_argument("--json", action="store_true", help="Print aggregate measurements as JSON")
    scan = commands.add_parser("scan-repo", help="Scan committed files and dependencies for security issues")
    source = scan.add_mutually_exclusive_group()
    source.add_argument(
        "path", nargs="?", type=Path, help="Local Git repository (default: current directory)"
    )
    source.add_argument("--repo", help="Queue a configured repository on the review worker")
    scan.add_argument("--commit", metavar="SHA", help="Scan a full commit ID already in the local repository")
    scan.add_argument("--json", action="store_true", help="Print a machine-readable report")
    scan.add_argument(
        "--refresh-db", action="store_true", help="Refresh missing or stale public advisories before scanning"
    )
    commands.add_parser("install-scan-db-timer", help="Install a daily advisory refresh timer")
    commands.add_parser("scan-db", help="Download or refresh the local Trivy advisory database")
    scans = commands.add_parser("scans", help="Read recent repository scans from the local worker")
    scans.add_argument("id", nargs="?", help="Show one recent scan such as SC-0001")
    automatic = commands.add_parser("auto-reviews", help="Control local discovery of new GitHub PRs")
    automatic.add_argument("action", choices=["on", "off", "status"], nargs="?", default="status")
    automatic.add_argument("--account", help="Include repositories owned by this signed-in GitHub account")
    automatic.add_argument("--post-comments", action="store_true", help="Publish automatic reviews on GitHub")
    retry = commands.add_parser(
        "retry-repair", help="Retry an eligible interrupted, blocked, cancelled or closed unmerged repair"
    )
    retry.add_argument("id", metavar="RF-0001")
    retry.add_argument(
        "--reviewed",
        action="store_true",
        required=True,
        help="Confirm you inspected the worktree and verified there is no open or merged PR",
    )
    cancel_repair = commands.add_parser("cancel-repair", help="Request cancellation before publication")
    cancel_repair.add_argument(
        "id", metavar="RF-0001|FX-0001", help="Repair or PR fix reference from opswatch repairs"
    )
    commands.add_parser("install-repair-service", help="Install the separate repair worker service")
    commands.add_parser("install-review-service", help="Install the dedicated PR review worker")
    commands.add_parser("status", help="Show the most recent recorded status")
    health = commands.add_parser("health", help="Check monitor coverage and delivery without collecting")
    health.add_argument("--json", action="store_true", help="Print a machine-readable health report")
    dashboard = commands.add_parser("dashboard", help="Open the local monitoring and repair dashboard")
    dashboard.add_argument("--port", type=int, default=8767, help="Local dashboard port, default 8767")
    commands.add_parser("incidents", help="List open incidents")
    incident = commands.add_parser("incident", help="Show an incident and its evidence")
    incident.add_argument("id")
    diagnose = commands.add_parser("diagnose", help="Get an agent diagnosis for a recorded incident")
    diagnose.add_argument("id")
    model = commands.add_parser("model", help="Show or change the model used for future diagnoses")
    model.add_argument("id", nargs="?")
    commands.add_parser(
        "doctor", help="Check local tools and required secret presence without showing values"
    )
    safety = commands.add_parser("safety", help="Review local permissions and unattended controls")
    safety.add_argument("--json", action="store_true", help="Print a machine-readable safety report")
    safety.add_argument(
        "--check-relay", action="store_true", help="Check that the configured relay denies anonymous reads"
    )
    commands.add_parser("demo", help="Print sample alerts without contacting services or Telegram")
    commands.add_parser("mcp", help="Expose redacted monitor state over read-only stdio MCP")
    commands.add_parser("install-service", help="Install a Linux systemd user service without starting it")
    commands.add_parser("hermes-config", help="Write an isolated Hermes gateway configuration example")
    return root


def write_private(path: Path, content: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    path.chmod(0o600)


_SERVICES = {
    "install-scan-db-timer": ("opswatch-scan-db", "advisory database refresh", "scan-db"),
    "install-service": ("opswatch", "development operations monitor", "run"),
    "install-repair-service": ("opswatch-repairs", "repair worker", "repair-worker"),
    "install-review-service": ("opswatch-reviews", "review worker", "review-worker"),
    "install-cloud-service": ("opswatch-cloud-bridge", "outbound cloud dashboard bridge", "cloud-bridge"),
}


def _write_daily_timer(unit: Path):
    timer = unit.with_suffix(".timer")
    try:
        with open(timer, "x", opener=lambda path, flags: os.open(path, flags, 0o600)) as stream:
            stream.write(
                "[Unit]\nDescription=Daily OpsWatch advisory refresh\n\n"
                "[Timer]\nOnCalendar=daily\nPersistent=true\nRandomizedDelaySec=30m\n\n"
                "[Install]\nWantedBy=timers.target\n"
            )
    except OSError as exc:
        unit.unlink()
        if isinstance(exc, FileExistsError):
            raise ValueError(f"timer already exists: {timer}") from None
        raise
    print(f"Installed {timer}")


def _install_service(args):
    name, description, command = _SERVICES[args.command]
    unit = Path.home() / f".config/systemd/user/{name}.service"
    cfg = Path(args.config).resolve()
    binary = Path(sys.executable).parent / "opswatch"
    command_path = f"{binary.parent}:{os.environ.get('PATH', '/usr/bin:/bin')}"

    def literal(value):
        text = str(value)
        if not text.isprintable():
            raise ValueError("Service paths cannot contain control characters.")
        return text.replace("%", "%%")

    def quote(value):
        return '"' + literal(value).replace("\\", "\\\\").replace('"', '\\"') + '"'

    # WorkingDirectory consumes a whole path. ExecStart and Environment parse words.
    # Only ExecStart also expands dollar references.
    start = f"{quote(binary)} --config {quote(cfg)} {command}".replace("$", "$$")
    options = [
        "[Unit]",
        f"Description=OpsWatch {description}",
        "After=network-online.target",
        "",
        "[Service]",
        "Type=oneshot" if command == "scan-db" else "Type=simple",
        f"WorkingDirectory={literal(cfg.parent)}",
        f"ExecStart={start}",
        f"Environment={quote('PATH=' + command_path)}",
        "UMask=0077",
    ]
    if command != "scan-db":
        options.extend(["Restart=on-failure", "RestartSec=15" if command == "run" else "RestartSec=10"])
    if command != "run":
        options.extend(
            [
                "KillMode=control-group",
                "TimeoutStopSec=30" if command == "cloud-bridge" else "TimeoutStopSec=20",
            ]
        )
    if command in {"run", "cloud-bridge"}:
        options.append("NoNewPrivileges=true")
    if command != "scan-db":
        options.extend(["", "[Install]", "WantedBy=default.target", ""])
    unit.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(unit, "x", opener=lambda path, flags: os.open(path, flags, 0o600)) as stream:
            stream.write("\n".join(options))
    except FileExistsError:
        raise ValueError(f"service already exists: {unit}") from None
    if command == "scan-db":
        _write_daily_timer(unit)
    print(f"Installed {unit}")
    if command == "run":
        print("Start with: systemctl --user daemon-reload\nsystemctl --user enable --now opswatch")


async def execute(args, config: Config, store: Store):
    if args.command == "review-worker":
        from .review_worker import serve

        await serve(config, store)
        return
    if args.command == "studio-worker":
        import signal

        from .studio import StudioWorker

        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for signum in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(signum, stop.set)
        try:
            await StudioWorker(config).serve(stop)
        finally:
            for signum in (signal.SIGTERM, signal.SIGINT):
                loop.remove_signal_handler(signum)
        return
    if args.command == "cloud-bridge":
        from .cloud_bridge import CloudBridge

        await CloudBridge(config, store).serve()
        return
    if args.command in _SERVICES:
        _install_service(args)
        return
    if args.command in {"scan-repo", "scans"}:
        from .repository_scans import RepositoryScans
        from .reviews import PullRequests, review_snapshot

        if args.command == "scan-repo":
            if args.refresh_db:
                from .security_scan import refresh_if_needed

                await refresh_if_needed()
            result = RepositoryScans(PullRequests(config, store)).enqueue(args.repo)
        else:
            result = review_snapshot(config, store.db)["repository_scans"]
            if args.id:
                result = next((job for job in result if job["id"] == args.id.upper()), None)
                if not result:
                    raise ValueError("Scan is outside the recent history or current review scope.")
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return
    if args.command in {"review-pr", "reviews", "auto-reviews"}:
        from .reviews import PullRequests, review_snapshot

        if args.command == "review-pr":
            result = PullRequests(config, store).enqueue(args.repo, args.number)
        elif args.command == "auto-reviews":
            if args.post_comments and not args.account:
                raise ValueError("Choose the signed-in GitHub account before enabling comments")
            if args.account:
                from .account_reviews import enable_account

                if args.action != "on":
                    raise ValueError("Use auto-reviews on with --account")
                await enable_account(PullRequests(config, store), args.account, args.post_comments)
            result = PullRequests(config, store).configure_automatic(args.action)
        else:
            result = review_snapshot(config, store.db)["pr_reviews"]
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return
    agent = Agent(config, store)
    if args.command in {"repair-worker", "fix", "repairs", "retry-repair", "cancel-repair"}:
        from .repairs import Repairs, RepairWorker, repair_message
        from .review_fixes import ReviewFixes

        if args.command == "repair-worker":
            await RepairWorker(config, store).serve()
        elif args.command == "fix" and args.id.upper().startswith("PR-"):
            if args.repo:
                raise ValueError("A PR fix uses the repository of its review. Remove --repo.")
            print(repair_message(ReviewFixes(config, store).enqueue(args.id.upper(), "local-cli")))
        elif args.command == "fix":
            print(repair_message(Repairs(config, store).enqueue(args.id, "local-cli", args.repo)))
        elif args.command == "retry-repair":
            print(repair_message(await RepairWorker(config, store).retry_reviewed(args.id.upper())))
        elif args.command == "cancel-repair":
            queue = ReviewFixes if args.id.upper().startswith("FX-") else Repairs
            print(repair_message(queue(config, store).cancel(args.id.upper())))
        else:
            import time

            from .verification import load_read_only_timelines

            jobs = Repairs(config, store).list()
            _, verifications = load_read_only_timelines(
                store.db,
                config,
                [],
                time.time(),
                repair_ids=[job["id"] for job in jobs],
            )
            for job in jobs:
                if verification := verifications.get(job["id"]):
                    job["verification"] = verification
            jobs = jobs + ReviewFixes(config, store).list()
            print("\n\n".join(repair_message(j) for j in jobs) or "No repair jobs.")
    elif args.command == "discover":
        targets, inventory = await discover(config, args.providers)
        existing = {t.id: t for t in config.targets}
        added = 0
        for target in targets:
            if target.id not in existing:
                existing[target.id] = target
                added += 1
        config.targets = list(existing.values())
        document = config.model_dump(exclude_defaults=True)
        # Store portable paths relative to the config directory.
        document["data_dir"] = os.path.relpath(config.data_dir, Path(args.config).resolve().parent)
        write_private(Path(args.config), yaml.safe_dump(document, sort_keys=False, allow_unicode=True))
        write_private(
            Path(args.config).resolve().parent / "inventory.local.json", json.dumps(inventory, indent=2)
        )
        print(f"Added {added} targets. Existing target settings preserved.")
        for provider, rows in inventory["providers"].items():
            print(f"{provider}: {len(rows)} projects")
        for provider, error in inventory["errors"].items():
            print(f"{provider}: {error}", file=sys.stderr)
        print("Neon targets start disabled until monitoring DSNs are set. Platform log checks are enabled.")
    elif args.command in {"run", "check"}:
        if args.command == "check":
            config = config.model_copy(deep=True)
            config.telegram.enabled = False
            config.policy.dry_run = True
            config.agent.auto_diagnose = False
        async with httpx.AsyncClient(limits=httpx.Limits(max_connections=20)) as client:
            service = Service(config, store, client)
            if args.command == "run":
                await service.run()
            else:
                await service.cycle(all_targets=True)
                print(plain(status_message(store.checks(), config, one_shot=True)))
    elif args.command == "status":
        print(plain(status_message(store.checks(), config, store.get("heartbeat"))))
    elif args.command == "incidents":
        rows = store.incidents()
        for row in rows:
            print(f"{row['ref']}  {row['severity']:8}  {row['target']}  {row['title']}")
        if not rows:
            print("No open incidents.")
    elif args.command in {"incident", "diagnose"}:
        item = store.incident(args.id)
        if not item:
            raise ValueError("incident not found")
        if args.command == "diagnose":
            print(await agent.diagnose("Suggest a fix for this incident.", item))
        else:
            import time

            from .verification import load_read_only_timelines

            timelines, _ = load_read_only_timelines(
                store.db, config, [item], time.time(), include_summaries=False
            )
            if timeline := timelines.get(item["ref"]):
                item = {**item, "timeline": timeline}
            print(plain(incident_message(item, config)))
    elif args.command == "model":
        print(agent.set_model(args.id) if args.id else agent.model())
    elif args.command == "doctor":
        from .codex_runtime import check_codex_access, codex_environment, codex_model
        from .nightly import cli_path
        from .security_scan import scan_requirements

        for name in ("hermes", "codex", "railway", "vercel", "sentry", "neon", "ssh", "git", "gh"):
            print(f"{name:10} {'installed' if shutil.which(name) else 'missing'}")
        for name, status in scan_requirements().items():
            print(f"{name:10} {status}")
        names = set()
        if config.heartbeat_url_env:
            names.add(config.heartbeat_url_env)
        if config.telegram.enabled:
            names.update(
                (config.telegram.token_env, config.telegram.chat_id_env, config.telegram.allowed_user_ids_env)
            )
        for account in [*config.railway_accounts, *config.vercel_accounts]:
            if account.token_env:
                names.add(account.token_env)
        for target in config.targets:
            if target.enabled and target.dsn_env:
                names.add(target.dsn_env)
        for name in sorted(names):
            print(f"{name}: {'set' if os.environ.get(name) else 'missing'}")
        print(f"Model: {agent.model()} via {config.agent.backend}")
        coding = os.environ.get("OPSWATCH_CODING_BACKEND", "codex")
        reviews = "t3-nightly" if os.environ.get("OPSWATCH_NIGHTLY_REVIEW_PROJECT") else "codex"
        print(f"Coding backend: {coding if coding in ('codex', 't3-nightly') else 'unknown'}")
        print(f"Review backend: {reviews}")
        trust = (
            "author and verified personal signatures"
            if config.repair.require_signed_commits
            else "author only"
        )
        print(f"Nightly PRs and PR fixes: {trust}")
        if "t3-nightly" in (coding, reviews):
            available = cli_path().is_file() and os.access(cli_path(), os.X_OK)
            print(f"~/.t3/bin/t3: {'installed' if available else 'missing'} (desktop full-access)")
        try:
            model = codex_model(config, store)
            print(f"Reviews and repairs model: {model}")
            if "codex" in (coding, reviews):
                mode = await check_codex_access(codex_environment(config))
                print(f"Codex CLI: {mode}, provider access checked on use")
        except ValueError as error:
            print(f"Reviews and repairs: {error}")
        print(f"Telegram: {'enabled' if config.telegram.enabled else 'disabled'} / {config.telegram.mode}")
        print(f"Automatic blocking: {config.policy.auto_block}; dry run: {config.policy.dry_run}")
    elif args.command == "hermes-config":
        home = Path(config.data_dir) / "hermes-gateway"
        profile = {
            "model": {"default": agent.model(), "provider": config.agent.provider},
            "agent": {"reasoning_effort": config.agent.reasoning, "max_turns": 8},
            "platform_toolsets": {"cli": ["opswatch"], "telegram": ["opswatch"]},
            "known_builtin_toolsets": {"cli": ["bfl"], "telegram": ["bfl"]},
            "mcp_servers": {
                "opswatch": {
                    "command": str(Path(sys.executable).parent / "opswatch"),
                    "args": ["--config", str(Path(args.config).resolve()), "mcp"],
                }
            },
            "memory": {"memory_enabled": False, "user_profile_enabled": False},
        }
        destination = home / "config.yaml"
        if destination.exists():
            raise ValueError("Hermes gateway config already exists; edit it to preserve your changes")
        write_private(destination, yaml.safe_dump(profile, sort_keys=False))
        print(
            f"Wrote {destination}\nSet telegram.mode: hermes before starting this gateway.\n"
            f"HERMES_HOME={home} hermes gateway run"
        )


def demo():
    with tempfile.TemporaryDirectory() as directory:
        config = Config(data_dir=directory, failures_before_alert=1)
        store = Store(directory)
        items = [
            Observation(
                "sms",
                "http",
                "availability",
                False,
                "Application health check failed",
                {"http_status": 503, "latency_ms": 2300, "consecutive_failures": 3},
                "critical",
                True,
            ),
            Observation(
                "sms",
                "scan",
                "security",
                False,
                "Repeated vulnerability probes detected",
                {
                    "client_ip": "203.0.113.42",
                    "requests": 18,
                    "paths": ["/.env", "/.git/config", "/wp-login.php"],
                },
                "critical",
                True,
                "Demo only. Would block at the configured firewall for 15 minutes.",
            ),
            Observation(
                "neon",
                "query",
                "query performance",
                False,
                "Query exceeds interval average threshold",
                {
                    "query": "SELECT * FROM orders WHERE customer_id = $1",
                    "interval_mean_ms": 850,
                    "interval_calls": 92,
                    "threshold_ms": 200,
                },
                "warning",
                True,
            ),
        ]
        for item in items:
            incident = store.observe(item, config)
            print(plain(incident_message(incident, config)) + "\n")
        store.close()


def health_command(args) -> int:
    from .health import health_report, health_text

    try:
        report = health_report(load_config(args.config))
    except (OSError, ValueError, KeyError, sqlite3.Error, yaml.YAMLError):
        # These errors may contain configuration values or database paths.
        message = "Could not read the configuration or monitor database."
        print(json.dumps({"status": "unavailable", "error": message}) if args.json else message)
        return 2
    print(json.dumps(report) if args.json else health_text(report))
    return 0 if report["status"] == "ok" else 1


def main():
    args = parser().parse_args()
    os.umask(0o077)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    if args.command == "demo":
        demo()
        return
    if args.command == "health":
        raise SystemExit(health_command(args))
    if args.command == "init":
        path = Path(args.config)
        if path.exists():
            raise SystemExit("Configuration already exists. Existing settings were preserved.")
        write_private(path, yaml.safe_dump(Config().model_dump(), sort_keys=False))
        print(f"Created {path}. Run opswatch --config {path} discover.")
        return
    if args.command == "safety":
        from .safety import safety_command

        raise SystemExit(safety_command(args.config, args.json, check_relay=args.check_relay))
    if args.command == "install-scan-db-timer":
        try:
            _install_service(args)
        except (ValueError, OSError) as exc:
            raise SystemExit(str(exc)) from None
        return
    if args.command == "scan-repo" and args.repo is not None and not args.repo.strip():
        raise SystemExit("Supply a nonempty repository ID for --repo.")
    if args.command == "scan-repo" and args.repo is not None and args.commit is not None:
        raise SystemExit("--commit requires a local checkout. Omit --repo and supply its path.")
    if args.command == "scan-db" or (args.command == "scan-repo" and args.repo is None):
        from .security_scan import scan_command

        raise SystemExit(asyncio.run(scan_command(args)))
    store = None
    try:
        config = load_config(args.config)
        if args.command == "outcomes":
            from .outcomes import outcomes, outcomes_text

            report = outcomes(config, args.days)
            print(json.dumps(report, indent=2) if args.json else outcomes_text(report))
            return
        if args.command == "dashboard":
            import uvicorn

            from .dashboard import application

            if not 1024 <= args.port <= 65535:
                raise ValueError("dashboard port must be between 1024 and 65535")
            print(f"OpsWatch dashboard: http://127.0.0.1:{args.port}", flush=True)
            uvicorn.run(application(config), host="127.0.0.1", port=args.port, access_log=False)
            return
        if args.command == "mcp":
            from .mcp_server import serve

            serve(config)
            return
        store = Store(config.data_dir)
        asyncio.run(execute(args, config, store))
    except (Exception, KeyboardInterrupt) as error:
        raise SystemExit(redact_text(str(error), 1000) or "Stopped") from None
    finally:
        if store:
            store.close()
