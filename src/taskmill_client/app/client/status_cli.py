from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TextIO

import httpx

from taskmill_client.app.client.client_pidfile import PIDFILE_NAME, ClientPidfile
from taskmill_client.app.client.config import ClientSettings
from taskmill_client.core.domain.errors import RuleViolationError, UnauthorizedError
from taskmill_client.core.domain.harness import AgentManifest
from taskmill_client.pkg.client_protocol import UpgradeRequiredError

FetchAgents = Callable[[], Awaitable[list[AgentManifest]]]


async def status_command(
    settings: ClientSettings,
    fetch_agents: FetchAgents | None,
    out: TextIO,
) -> None:
    """Print local client process state and the server's configured fleet."""
    pidfile: ClientPidfile = ClientPidfile(settings.sandbox_root / PIDFILE_NAME)
    if pidfile.is_held():
        pid: int | None = pidfile.holder_pid()
        pid_text: str = f"pid {pid}" if pid is not None else "pid unknown"
        out.write(f"Client: running ({pid_text})\n")
    else:
        out.write("Client: stopped\n")
    out.write(f"Server: {settings.server}\n")
    out.write(f"Sandbox: {settings.sandbox_root}\n")
    if settings.log_file is not None:
        out.write(f"Log: {settings.log_file}\n")

    if fetch_agents is None:
        out.write("Fleet: unavailable (not logged in; run `taskmill login`)\n")
        return

    try:
        manifests: list[AgentManifest] = await fetch_agents()
    except (
        httpx.HTTPError,
        UnauthorizedError,
        RuleViolationError,
        UpgradeRequiredError,
    ) as error:
        out.write(f"Fleet: unreachable ({error})\n")
        return

    active: list[AgentManifest] = [m for m in manifests if m.archived_at is None]
    if not active:
        out.write("Fleet: no active agents configured\n")
        return
    out.write(f"Fleet ({len(active)} configured):\n")
    for agent in sorted(active, key=lambda m: m.username):
        out.write(
            f"  - {agent.username} ({agent.role}, {agent.provider}/{agent.model}, {agent.status})\n"
        )


def has_manager_token(sandbox_root: Path, token_filename: str) -> bool:
    return (sandbox_root / token_filename).is_file()
