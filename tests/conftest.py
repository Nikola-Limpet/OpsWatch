from unittest.mock import AsyncMock

import pytest


@pytest.fixture
def codex_login(monkeypatch):
    """Keep scripted worker tests independent of the operator's login and installed CLI."""
    monkeypatch.delenv("CODEX_API_KEY", raising=False)
    check = AsyncMock(return_value="")
    monkeypatch.setattr("opswatch.codex_runtime.run", check)
    return check
