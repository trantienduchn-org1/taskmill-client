import asyncio
import contextlib
import logging
import os
import signal
from collections.abc import Awaitable, Callable, Coroutine, Mapping
from pathlib import Path

import httpx

from taskmill_client.app.client.client_process import (
    TOOL_BINARIES,
    ClientCommandError,
    missing_binaries,
)
from taskmill_client.app.client.config import ClientSettings
from taskmill_client.app.client.github_app_cli import validate_impersonation_apps
from taskmill_client.core.domain.actor import Actor, ActorKind, Role
from taskmill_client.core.domain.fleet import (
    PROTOCOL_SKILL_NAME,
    AgentProvider,
    AgentStatus,
    role_skill,
)
from taskmill_client.core.domain.harness import Agent, AgentManifest, GithubApp
from taskmill_client.core.port.agent_runtime import AgentRuntime
from taskmill_client.core.port.daemon_control_plane import DaemonControlPlane
from taskmill_client.core.port.manager_control_plane import ManagerControlPlane
from taskmill_client.core.port.pull_request_gateway import MergeOptions, PullRequestGateway
from taskmill_client.core.service.harness.agent_environment import AgentEnvironment
from taskmill_client.core.service.harness.agent_manager import AgentManager
from taskmill_client.core.service.harness.agent_worker import AgentWorker
from taskmill_client.core.service.harness.local_key import key_is_usable
from taskmill_client.core.service.harness.usage_pause import UsagePause
from taskmill_client.pkg.agent_tokens import AgentTokens
from taskmill_client.pkg.daemon_lock import DaemonLockError
from taskmill_client.pkg.github_app import GithubAppTokens
from taskmill_client.pkg.runtime_args import (
    AGY_MISSING_PERMISSION_MODE_ERROR,
    agy_has_permission_mode,
)
from taskmill_client.pkg.skills import SkillFolder

logger = logging.getLogger("taskmill.client")

MANAGER_TOKEN_FILE = ".manager-token"

WorkerFactory = Callable[[AgentManifest, Path], AgentWorker]
DaemonControlPlaneFactory = Callable[[str, Callable[[], Awaitable[str]]], DaemonControlPlane]


def saved_manager_token(sandbox_root: Path) -> str:
    token_file = sandbox_root / MANAGER_TOKEN_FILE
    if not token_file.exists():
        raise ClientCommandError(
            f"Error: No manager token found at {token_file}.\nPlease run 'taskmill login' first."
        )
    return token_file.read_text().strip()


def stop_signal() -> asyncio.Event:
    return _signal_event(signal.SIGINT, signal.SIGTERM)


def drain_signal() -> asyncio.Event:
    return _signal_event(signal.SIGUSR1)


def _signal_event(*signals: signal.Signals) -> asyncio.Event:
    event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in signals:
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, event.set)
    return event


def make_worker_factory(
    settings: ClientSettings,
    *,
    runtimes: Mapping[AgentProvider, AgentRuntime],
    skills: SkillFolder,
    merge_gate: PullRequestGateway,
    daemon_control_plane_factory: DaemonControlPlaneFactory,
) -> WorkerFactory:
    """How to make the worker of one agent from its manifest and key file: the one place the
    client's config becomes a worker, shared by `run` and `daemon`."""
    agent_tokens = AgentTokens(settings.server)
    github_apps = (
        {
            role: GithubApp(app.app_id, str(app.key_path))
            for role, app in settings.github_apps.items()
        }
        if settings.vsc_impersonate_mode
        else {}
    )
    environment = AgentEnvironment(
        settings.read_dirs,
        github_apps,
        GithubAppTokens(),
        agent_tokens,
        settings.agent_keys_dir,
        skills,
        impersonate_mode=settings.vsc_impersonate_mode,
    )
    skills_roots = [settings.skill_path] if settings.skill_path else []
    pauses: dict[AgentProvider, UsagePause] = {}

    def worker_factory(manifest: AgentManifest, key_file: Path) -> AgentWorker:
        provider = manifest.provider
        actor = Actor(
            id=manifest.actor_id,
            username=manifest.username,
            display_name=manifest.username,
            kind=ActorKind.AGENT,
            role=manifest.role.value,
        )
        agent_domain = Agent(
            actor=actor,
            role=manifest.role,
            cwd=settings.sandbox_root / manifest.username,
            provider=provider,
            model=manifest.model,
            permission_mode=manifest.permission_mode,
            effort=manifest.effort,
            skills_roots=skills_roots,
            read_dirs=[],
            core_skills=list(
                dict.fromkeys(
                    [
                        *([PROTOCOL_SKILL_NAME] if manifest.protocol_skill.strip() else []),
                        role_skill(manifest.role.value),
                        *manifest.core_skills,
                    ]
                )
            ),
            allowed_tools=list(manifest.allowed_tools),
            disallowed_tools=list(manifest.disallowed_tools),
        )

        async def get_token() -> str:
            tok = await agent_tokens.token(manifest.username, str(key_file))
            return str(tok.token)

        return AgentWorker(
            agent=agent_domain,
            control_plane=daemon_control_plane_factory(settings.server, get_token),
            runtime=runtimes[provider],
            environment=environment,
            usage_pause=pauses.setdefault(provider, UsagePause()),
            opening_prompt=manifest.opening_prompt,
            activity_level=settings.activity_level,
            merge_gate=merge_gate,
            merge_options=MergeOptions(
                method=settings.merge_method,
                delete_branch=settings.delete_branch,
            ),
        )

    return worker_factory


async def run_manager(
    settings: ClientSettings,
    *,
    control_plane: ManagerControlPlane,
    worker_factory: WorkerFactory,
    skills: SkillFolder,
) -> None:
    allowed_roles: set[Role] | None = (
        {Role(role) for role in settings.github_apps if role in Role._value2member_map_}
        if settings.vsc_impersonate_mode
        else None
    )
    manager = AgentManager(
        control_plane=control_plane,
        worker_factory=worker_factory,
        sandbox_root=settings.sandbox_root,
        agent_keys_dir=settings.agent_keys_dir,
        skills=skills,
        validate_roles=lambda roles: validate_impersonation_apps(
            {role.value for role in roles}, settings
        ),
        allowed_roles=allowed_roles,
    )
    stop_event = stop_signal()
    drain_event = drain_signal()
    logger.info("Starting taskmill client agent-manager connected to %s", settings.server)
    await manager.start()
    try:
        await until_stopped_or_halted(manager, stop_event, drain_event)
    finally:
        logger.info("Shutting down agent-manager...")
        await manager.stop()
    if manager.halted.is_set():
        raise ClientCommandError("")


async def until_stopped_or_halted(
    manager: AgentManager,
    stop_event: asyncio.Event,
    drain_event: asyncio.Event | None = None,
) -> None:
    """Wait for a stop/drain signal or a manager halt.

    - `stop_event` (SIGINT/SIGTERM): return immediately so `manager.stop()` cancels turns in flight.
    - `drain_event` (SIGUSR1): drain active workers cleanly, unless `stop_event` arrives mid-drain.
    - `manager.halted` (401/426): wait for retiring workers to finish, unless `stop_event` arrives.
    """
    stopped = asyncio.create_task(stop_event.wait(), name="manager-stop-signal")
    halted = asyncio.create_task(manager.halted.wait(), name="manager-halted")
    waiters: set[asyncio.Task[bool]] = {halted, stopped}
    if drain_event is not None:
        waiters.add(asyncio.create_task(drain_event.wait(), name="manager-drain-signal"))
    try:
        await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
        if stop_event.is_set():
            return
        if drain_event is not None and drain_event.is_set():
            logger.info(
                "Draining agent-manager (waiting for turns in flight to finish); "
                "send SIGTERM/SIGINT or `taskmill down --mode forcefully` to cancel immediately"
            )
            await _await_or_stop(manager.drain(), stopped, name="manager-drain")
        elif manager.halted.is_set():
            logger.info("Waiting for turns in flight to finish; signal again to stop them")
            await _await_or_stop(manager.wait_retired(), stopped, name="manager-drained")
    finally:
        for task in waiters:
            task.cancel()
        await asyncio.gather(*waiters, return_exceptions=True)


async def _await_or_stop(
    coro: Coroutine[object, object, None],
    stopped: asyncio.Task[bool],
    *,
    name: str,
) -> None:
    task: asyncio.Task[None] = asyncio.create_task(coro, name=name)
    try:
        await asyncio.wait({task, stopped}, return_when=asyncio.FIRST_COMPLETED)
        if task.done() and not task.cancelled():
            task.result()
    finally:
        if not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task


async def run_daemon(
    settings: ClientSettings,
    username: str,
    *,
    control_plane: ManagerControlPlane,
    worker_factory_fn: Callable[[ClientSettings], WorkerFactory],
) -> None:
    """One agent's worker alone, for debugging: its config comes from M2 once, and it refuses
    to start when the agent is missing, archived, off, or its local key is not an active one."""
    manifests = await control_plane.get_agents()
    manifest = next((m for m in manifests if m.username == username), None)
    key_file = settings.agent_keys_dir / f"{username}.pem"
    refusal = await daemon_refusal(manifest, key_file)
    if refusal is not None or manifest is None:
        raise ClientCommandError(f"Error: not starting a daemon for '{username}': {refusal}")
    validate_impersonation_apps({manifest.role}, settings)
    validate_antigravity_runtime_args({manifest.provider}, settings)
    worker = worker_factory_fn(settings)(manifest, key_file)
    try:
        await worker.start()
    except DaemonLockError as error:
        raise ClientCommandError(f"Error: {error}") from error
    logger.info("Daemon for %s running; SIGINT/SIGTERM stops it", username)
    try:
        await until_signalled_or_halted(worker.halted)
    finally:
        await worker.stop()
    if worker.halted.is_set():
        raise ClientCommandError("")


async def until_signalled_or_halted(halted: asyncio.Event) -> None:
    """Wait for a signal or for the worker to halt on a refusal; the halted worker has no turn in
    flight, so there is nothing to drain."""
    stopped = asyncio.create_task(stop_signal().wait(), name="daemon-stop-signal")
    ended = asyncio.create_task(halted.wait(), name="daemon-halted")
    try:
        await asyncio.wait({stopped, ended}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        stopped.cancel()
        ended.cancel()


async def daemon_refusal(manifest: AgentManifest | None, key_file: Path) -> str | None:
    if manifest is None:
        return "no such agent on the server"
    if manifest.archived_at is not None:
        return "the agent is archived"
    if manifest.status is AgentStatus.DEACTIVATED:
        return "the agent is deactivated"
    if not await key_is_usable(manifest, key_file):
        return f"the key at {key_file} is missing or not an active key of the agent"
    return None


def required_binaries(
    manifests: list[AgentManifest], provider_commands: Mapping[AgentProvider, str]
) -> list[str]:
    """What the client's agents launch: the CLI of each provider of a live agent (an agent that
    is off still counts, an archived one does not), and the tools every agent uses. A provider
    with no command in `provider_commands` launches none (the scripted runtime)."""
    providers: set[AgentProvider] = {m.provider for m in manifests if m.archived_at is None}
    return [
        *(provider_commands[p] for p in sorted(providers) if p in provider_commands),
        *TOOL_BINARIES,
    ]


def validate_antigravity_runtime_args(
    providers: set[AgentProvider], settings: ClientSettings
) -> None:
    """Fail fast when the fleet has a live Antigravity agent but `runtime_args.agy` sets no
    permission/execution mode."""
    if AgentProvider.ANTIGRAVITY in providers and not agy_has_permission_mode(
        settings.runtime_args.agy
    ):
        raise ClientCommandError(AGY_MISSING_PERMISSION_MODE_ERROR)


async def refuse_when_binaries_missing(
    settings: ClientSettings,
    control_plane: ManagerControlPlane,
    provider_commands: Mapping[AgentProvider, str],
) -> None:
    """The detached client takes the caller's PATH, so what is missing here is missing there."""
    try:
        manifests: list[AgentManifest] = await control_plane.get_agents()
    except httpx.HTTPError as error:
        raise ClientCommandError(f"cannot list the agents at {settings.server}: {error}") from error
    live_manifests = [m for m in manifests if m.archived_at is None]
    validate_impersonation_apps({m.role for m in live_manifests}, settings)
    validate_antigravity_runtime_args({m.provider for m in live_manifests}, settings)
    missing: list[str] = missing_binaries(
        required_binaries(manifests, provider_commands), os.environ.get("PATH")
    )
    if missing:
        raise ClientCommandError(f"not found on PATH: {', '.join(missing)}")
