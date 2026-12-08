import pytest


@pytest.fixture(autouse=True)
def _no_taskmill_home_override(monkeypatch: pytest.MonkeyPatch) -> None:
    """A developer's own TASKMILL_HOME must not leak into tests that expect `~/.taskmill`."""
    monkeypatch.delenv("TASKMILL_HOME", raising=False)
