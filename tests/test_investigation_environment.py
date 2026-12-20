import json
import sys
from pathlib import Path

import pytest
import yaml

from opswatch.agent import Agent, investigation_environment
from opswatch.config import Config, Target
from opswatch.process import run
from opswatch.storage import Store


async def test_explicitly_empty_environment_never_inherits_the_monitor(monkeypatch):
    monkeypatch.setenv("OPSWATCH_PRIVATE_MARKER", "synthetic-only")
    command = [sys.executable, "-c", "import os; print('OPSWATCH_PRIVATE_MARKER' in os.environ)"]
    assert (await run(command)).strip() == "True"
    assert (await run(command, env={})).strip() == "False"


@pytest.mark.parametrize(
    "backend, provider, expected",
    [
        ("codex", "openai-codex", {"CODEX_API_KEY", "CODEX_HOME"}),
        ("hermes", "openai-codex", {"CODEX_HOME"}),
        ("hermes", "openrouter", {"OPENROUTER_API_KEY"}),
        ("hermes", "custom", {"OPENAI_API_KEY", "OPENAI_BASE_URL"}),
        ("hermes", "other", set()),
    ],
)
def test_inference_only_gets_its_selected_provider(backend, provider, expected, monkeypatch):
    keys = {"CODEX_API_KEY", "CODEX_HOME", "OPENROUTER_API_KEY", "OPENAI_API_KEY", "OPENAI_BASE_URL"}
    for name in keys:
        monkeypatch.setenv(name, "synthetic-only")
    config = Config(agent={"backend": backend, "provider": provider})
    assert keys.intersection(investigation_environment(config)) == expected


def test_configured_monitoring_variable_takes_precedence_over_provider_allowlist(monkeypatch):
    monkeypatch.setenv("CODEX_API_KEY", "synthetic-only")
    target = Target(id="db", name="DB", kind="postgres", dsn_env="CODEX_API_KEY")
    config = Config(agent={"backend": "codex"}, targets=[target])
    assert "CODEX_API_KEY" not in investigation_environment(config)


@pytest.mark.parametrize("backend", ["codex", "hermes"])
async def test_real_child_environment_and_working_directory(tmp_path, monkeypatch, backend):
    # A local stand-in reports names only. No CLI authentication or provider access is needed.
    script = tmp_path / backend
    script.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "if sys.argv[-1] == '-': sys.stdin.read()\n"
        "print(json.dumps({'env': sorted(os.environ), 'cwd': os.getcwd(), 'argv': sys.argv[1:]}))\n"
    )
    script.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes-home"))
    private = {
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "SSH_AUTH_SOCK",
        "DATABASE_URL",
        "TELEGRAM_BOT_TOKEN",
        "OPSWATCH_RELAY_BRIDGE_TOKEN",
        "OPSWATCH_RELAY_DATABASE_URL",
        "VERCEL_TOKEN",
        "APPLICATION_HEADERS",
        "HERMES_KANBAN_TASK",
        "ARBITRARY_PRIVATE_VALUE",
    }
    for name in private:
        monkeypatch.setenv(name, "synthetic-only")
    config = Config(
        data_dir=str(tmp_path / "runtime"),
        agent={"backend": backend},
        targets=[
            Target(
                id="web",
                name="Web",
                kind="http",
                url="https://web.invalid",
                headers_env="APPLICATION_HEADERS",
            )
        ],
    )
    store = Store(config.data_dir)
    try:
        child = json.loads(await Agent(config, store).invoke("synthetic investigation"))
    finally:
        store.close()
    assert private.isdisjoint(child["env"])
    assert "PATH" in child["env"]
    directory = Path(child["cwd"])
    assert not directory.is_relative_to(config.data_dir)
    if backend == "codex":
        assert not directory.exists()
        assert "read-only" in child["argv"]
        assert 'shell_environment_policy.inherit="none"' in child["argv"]
        assert "synthetic investigation" not in child["argv"]
    else:
        assert directory.parent == tmp_path / "hermes-home" / "profiles"
        assert "HERMES_HOME" in child["env"]
        profile = yaml.safe_load((directory / "config.yaml").read_text())
        assert profile["agent"]["disabled_toolsets"] == ["all"]
        assert profile["mcp_servers"] == {}
