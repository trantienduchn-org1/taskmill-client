import argparse
import asyncio
from pathlib import Path
from typing import Any

import pytest

from taskmill_client.app.client import main as client_main
from taskmill_client.app.client import runner as client_runner
from taskmill_client.app.client.client_process import ClientCommandError
from taskmill_client.app.client.config import ClientSettings
from taskmill_client.core.domain.fleet import AgentProvider
from taskmill_client.pkg.client_protocol import UpgradeRequiredError


class _Manifest:
    username = "dev-1"
    role = "dev"
    provider = AgentProvider.CLAUDE


class _ControlPlane:
    def __init__(self, error: Exception | None) -> None:
        self._error = error

    async def get_agents(self) -> list[_Manifest]:
        if self._error is not None:
            raise self._error
        return [_Manifest()]


class _HaltedWorker:
    """A worker the board has already told to upgrade."""

    def __init__(self) -> None:
        self.halted = asyncio.Event()
        self.halted.set()
        self.stopped = False

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        self.stopped = True


def _no_refusal(*args: Any) -> Any:
    async def nothing() -> None:
        return None

    return nothing()


async def test_standalone_daemon_should_stop_and_exit_when_its_worker_is_told_to_upgrade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Setup
    worker = _HaltedWorker()
    monkeypatch.setattr(client_main, "_manager_control_plane", lambda s: _ControlPlane(None))
    monkeypatch.setattr(client_runner, "daemon_refusal", _no_refusal)
    monkeypatch.setattr(client_runner, "validate_impersonation_apps", lambda roles, s: None)
    monkeypatch.setattr(client_main, "build_worker_factory", lambda s: lambda m, key: worker)

    # Execute
    with pytest.raises(ClientCommandError):
        await asyncio.wait_for(
            client_main.daemon_command(ClientSettings(sandbox_root=tmp_path), "dev-1"), timeout=5
        )

    # Assert
    assert worker.stopped


def test_standalone_daemon_should_print_the_upgrade_message_when_the_board_refuses_the_fleet_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Setup
    settings = ClientSettings(sandbox_root=tmp_path)
    monkeypatch.setattr(client_main, "_settings_of", lambda args: settings)
    monkeypatch.setattr(
        client_main,
        "_manager_control_plane",
        lambda s: _ControlPlane(UpgradeRequiredError("Upgrade taskmill client.")),
    )

    # Execute
    with pytest.raises(SystemExit) as exited:
        client_main.run_client_command(
            argparse.Namespace(command="admin", admin_command="daemon", agent="dev-1")
        )

    # Assert
    assert exited.value.code == 1
    assert "Upgrade taskmill client." in capsys.readouterr().err
