import json
import sys
from pathlib import Path

import pytest
import yaml

from opswatch.agent import Agent, investigation_environment
from opswatch.codex_runtime import check_codex_access, codex_environment, codex_model
from opswatch.config import Config, Target
from opswatch.process import run
from opswatch.storage import Store


@pytest.mark.parametrize("model", ["", " ", "bad\nmodel", "--flag", "provider/model", "gemini-3", "x" * 121])
def test_codex_model_rejects_non_codex_and_malformed_selection(model):
    with pytest.raises(ValueError, match="repair.model"):
        codex_model(Config(repair={"model": model}))


async def test_codex_check_is_local_and_does_not_receive_a_secret_alias(tmp_path, monkeypatch):
    script = tmp_path / "codex"
    script.write_text(
        f"#!{sys.executable}\n"
        "import os, sys\n"
        "assert sys.argv[1:] == ['login', 'status']\n"
        "assert 'CODEX_API_KEY' not in os.environ\n"
        "assert os.getcwd() == os.environ['HOME']\n"
        "assert os.environ['CODEX_HOME'].endswith('/codex-home')\n"
    )
    script.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-home"))
    monkeypatch.setenv("CODEX_API_KEY", "monitor-only")
    env = codex_environment(Config(telegram={"token_env": "CODEX_API_KEY"}))
    assert "CODEX_API_KEY" not in env
    assert await check_codex_access(env) == "saved login present"
    with pytest.raises(ValueError, match="whitespace"):
        await check_codex_access({**env, "CODEX_API_KEY": "invalid key"})
    script.unlink()
    with pytest.raises(ValueError, match="installation"):
        await check_codex_access(env)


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
        "from pathlib import Path\n"
        "prompt = sys.stdin.read()\n"
        "cmdline = Path('/proc/self/cmdline')\n"
        "process = cmdline.read_bytes().decode() if cmdline.exists() else str(sys.argv)\n"
        "print(json.dumps({'env': sorted(os.environ), 'cwd': os.getcwd(), 'argv': sys.argv[1:], "
        "'stdin': prompt, 'process': process}))\n"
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
    prompt = "synthetic investigation\n" + "調査" * 15000
    try:
        child = json.loads(await Agent(config, store).invoke(prompt))
    finally:
        store.close()
    assert child["stdin"] == prompt
    assert "synthetic investigation" not in child["process"]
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
        assert child["argv"][-4:] == ["chat", "--quiet", "--query-file", "-"]
        assert "--ignore-rules" in child["argv"]
        profile = yaml.safe_load((directory / "config.yaml").read_text())
        assert profile["agent"]["disabled_toolsets"] == ["all"]
        assert profile["mcp_servers"] == {}


@pytest.mark.parametrize("exit_code", [0, 2])
async def test_hermes_provider_error_fails_report_without_disclosing_details(
    tmp_path, monkeypatch, exit_code
):
    from uuid import uuid4

    from opswatch.studio import Studio, StudioWorker

    script = tmp_path / "hermes"
    script.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "sys.stdin.read()\n"
        "print('API call failed after 3 retries: HTTP 429 private-provider-details')\n"
        f"sys.exit({exit_code})\n"
    )
    script.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes-home"))
    config = Config(data_dir=str(tmp_path / "runtime"), agent={"backend": "hermes"})
    store = Store(config.data_dir)
    try:
        studio = Studio(config, store)
        request = studio.dispatch("report_create", {}, str(uuid4()))
        assert await StudioWorker(config).run_once()
        result = studio.dispatch("report_read", {"report_id": request["report"]["id"]}, str(uuid4()))
        report = result["report"]
        assert report["status"] == "failed"
        assert report["content"] is None
        assert "Hermes" in report["error"]
        assert "private-provider-details" not in report["error"]
        assert (
            "private-provider-details"
            not in store.db.execute("SELECT response FROM agent_runs").fetchone()[0]
        )
    finally:
        store.close()


@pytest.mark.parametrize(
    "answer",
    [
        "Finding: API call failed after 3 retries: HTTP 429",
        "API call failed after 3 retries: HTTP 429\n\nVerify account quota and retry.",
        "The upstream provider returned HTTP 500.",
        '{"summary":"API call failed after 3 retries: HTTP 429","problems":[]}',
    ],
)
async def test_hermes_preserves_reports_discussing_errors(tmp_path, monkeypatch, answer):
    async def run(*args, **kwargs):
        return answer

    monkeypatch.setattr("opswatch.agent.run", run)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes-home"))
    config = Config(data_dir=str(tmp_path / "runtime"), agent={"backend": "hermes"})
    store = Store(config.data_dir)
    try:
        assert await Agent(config, store).invoke("Review the evidence") == answer
    finally:
        store.close()
