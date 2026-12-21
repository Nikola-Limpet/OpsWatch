"""Local launch checks for the Codex-only coding and review workers."""

from __future__ import annotations

import re
import tempfile
from pathlib import Path

from .agent import investigation_environment
from .config import Config
from .process import run
from .storage import Store


def codex_model(config: Config, store: Store | None = None) -> str:
    model = config.repair.model
    if model is None:
        agent = config.agent
        if agent.backend != "codex" and agent.provider.casefold() not in {"codex", "openai-codex"}:
            raise ValueError(
                "Set repair.model for reviews and repairs. The diagnosis provider does not use Codex."
            )
        model = agent.model if store is None else store.get("agent_model", agent.model)
    # Avoid routing a provider-qualified diagnosis model to Codex. Allow local aliases
    # without claiming that a particular account has access to them.
    if (
        not isinstance(model, str)
        or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,119}", model)
        or re.match(r"(?i)(claude|gemini|deepseek|llama|mistral|grok|qwen)(?:[.-]|$)", model)
    ):
        raise ValueError("Set repair.model to a valid Codex model ID without a provider prefix.")
    return model


def codex_environment(config: Config) -> dict[str, str]:
    """Use the investigation allowlist, including configured operational secret exclusions."""
    codex = config.agent.model_copy(update={"backend": "codex"})
    env = investigation_environment(config.model_copy(update={"agent": codex}))
    env["CODEX_HOME"] = str(Path(env.get("CODEX_HOME") or Path.home() / ".codex").absolute())
    if not env.get("CODEX_API_KEY", "").strip():
        env.pop("CODEX_API_KEY", None)
    return env


async def check_codex_access(env: dict[str, str]) -> str:
    """Check local prerequisites without calling the model or retaining CLI output."""
    local = env.copy()
    key = local.pop("CODEX_API_KEY", None)
    if key and (key.strip() != key or any(c.isspace() for c in key)):
        raise ValueError("Check CODEX_API_KEY. It must contain no whitespace.")
    # CODEX_API_KEY is an exec override, independent of the CLI's saved login.
    argv = ["codex", "--version"] if key else ["codex", "login", "status"]
    try:
        with tempfile.TemporaryDirectory(prefix="opswatch-codex-check-") as directory:
            await run(
                argv,
                env={**local, "HOME": directory},
                cwd=directory,
                timeout=10,
                failure_summary=lambda _: "",
            )
    except TimeoutError:
        raise ValueError("Codex access check timed out. Check the worker's CLI and login.") from None
    except OSError:
        raise ValueError("Could not start Codex. Check the worker's installation and PATH.") from None
    except RuntimeError:
        if key:
            raise ValueError("Codex could not start. Check the worker's installation.") from None
        raise ValueError(
            "No usable Codex login. Run codex login as the worker user or set CODEX_API_KEY."
        ) from None
    return "API key configured" if key else "saved login present"
