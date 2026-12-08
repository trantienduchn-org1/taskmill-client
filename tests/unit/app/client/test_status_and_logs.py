import argparse
import io
import os
from pathlib import Path

import httpx
import pytest

from taskmill_client.app.client import main as client_main
from taskmill_client.app.client.client_pidfile import ClientPidfile
from taskmill_client.app.client.client_process import ClientCommandError
from taskmill_client.app.client.command_line import build_client_parser
from taskmill_client.app.client.config import ClientConfigError, ClientSettings
from taskmill_client.app.client.logs_cli import logs_command
from taskmill_client.app.client.status_cli import status_command
from taskmill_client.core.domain.actor import Role
from taskmill_client.core.domain.fleet import AgentProvider, AgentStatus
from taskmill_client.core.domain.harness import AgentManifest
from taskmill_client.core.domain.opening_prompt import default_opening_prompt


def _manifest(
    username: str,
    role: str = "dev",
    provider: str = "claude",
    status: str = "idle",
    archived_at: str | None = None,
) -> AgentManifest:
    return AgentManifest(
        actor_id=1,
        username=username,
        role=Role(role),
        provider=AgentProvider(provider),
        model="sonnet",
        permission_mode="default",
        effort="medium",
        allowed_tools=[],
        disallowed_tools=[],
        status=AgentStatus(status),
        archived_at=archived_at,
        has_keys=True,
        active_key_fingerprints=[],
        opening_prompt=default_opening_prompt(AgentProvider.CLAUDE),
    )


def test_parser_accepts_status_and_logs_flags() -> None:
    parser = build_client_parser()

    status_args = parser.parse_args(["status", "--server", "https://board.example"])
    assert (status_args.command, status_args.server) == ("status", "https://board.example")

    logs_args = parser.parse_args(["logs", "--follow", "--lines", "25"])
    assert (logs_args.command, logs_args.follow, logs_args.lines) == ("logs", True, 25)


@pytest.mark.parametrize(
    "args",
    [
        argparse.Namespace(command="status", config=None, server=None, sandbox_root=None),
        argparse.Namespace(command="logs", config=None, follow=False, lines=100),
    ],
)
def test_status_and_logs_without_default_config_point_to_init(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, args: argparse.Namespace
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))

    with pytest.raises(ClientConfigError, match="taskmill init"):
        client_main._settings_of(args)


@pytest.mark.asyncio
async def test_status_reports_running_pid_and_active_fleet(tmp_path: Path) -> None:
    settings = ClientSettings(
        server="https://board.example",
        sandbox_root=tmp_path,
        log_file=tmp_path / "client.log",
    )
    ClientPidfile(tmp_path / ".client.pid").lock()

    async def fetch() -> list[AgentManifest]:
        return [
            _manifest("rev-1", role="reviewer", provider="codex"),
            _manifest("dev-1", role="dev", provider="claude"),
            _manifest("old-1", archived_at="2026-11-01"),
        ]

    out = io.StringIO()
    await status_command(settings, fetch, out)

    text = out.getvalue()
    assert f"Client: running (pid {os.getpid()})" in text
    assert "Server: https://board.example" in text
    assert "Fleet (2 configured):" in text
    assert "  - dev-1 (dev, claude/sonnet, idle)" in text
    assert "  - rev-1 (reviewer, codex/sonnet, idle)" in text
    assert "old-1" not in text


@pytest.mark.asyncio
async def test_status_falls_back_to_local_state_when_server_unreachable(tmp_path: Path) -> None:
    settings = ClientSettings(server="https://down.example", sandbox_root=tmp_path)

    async def fail() -> list[AgentManifest]:
        raise httpx.ConnectError("connection refused")

    out = io.StringIO()
    await status_command(settings, fail, out)

    text = out.getvalue()
    assert "Client: stopped" in text
    assert "Fleet: unreachable (connection refused)" in text


@pytest.mark.asyncio
async def test_status_reports_when_not_logged_in(tmp_path: Path) -> None:
    settings = ClientSettings(sandbox_root=tmp_path)
    out = io.StringIO()

    await status_command(settings, None, out)

    text = out.getvalue()
    assert "Client: stopped" in text
    assert "taskmill login" in text


def test_logs_prints_trailing_lines(tmp_path: Path) -> None:
    log_file = tmp_path / "client.log"
    log_file.write_text("line1\nline2\nline3\n")
    out = io.StringIO()

    logs_command(log_file, out, lines=2, follow=False)

    assert out.getvalue() == "line2\nline3\n"


def test_logs_raises_when_missing_or_unconfigured(tmp_path: Path) -> None:
    out = io.StringIO()
    with pytest.raises(ClientCommandError, match="log_file"):
        logs_command(None, out)

    with pytest.raises(ClientCommandError, match="Log file not found"):
        logs_command(tmp_path / "missing.log", out)


def test_logs_follow_streams_new_lines_until_interrupted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log_file = tmp_path / "client.log"
    log_file.write_text("first\n")
    out = io.StringIO()
    sleeps = 0

    def fake_sleep(_seconds: float) -> None:
        nonlocal sleeps
        sleeps += 1
        if sleeps == 1:
            with log_file.open("a", encoding="utf-8") as f:
                f.write("second\n")
        else:
            raise KeyboardInterrupt

    monkeypatch.setattr("taskmill_client.app.client.logs_cli.time.sleep", fake_sleep)

    logs_command(log_file, out, lines=10, follow=True, poll_interval=0.01)

    assert out.getvalue() == "first\nsecond\n"
