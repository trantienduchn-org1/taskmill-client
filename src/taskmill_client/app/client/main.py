import argparse
import asyncio
import sys
from pathlib import Path

import httpx

from taskmill_client.app.client import runner
from taskmill_client.app.client.client_pidfile import (
    PIDFILE_NAME,
    AlreadyRunningError,
    ClientPidfile,
)
from taskmill_client.app.client.client_process import (
    ClientCommandError,
    ClientLauncher,
    StopMode,
    stop_running_client,
)
from taskmill_client.app.client.command_line import CONFIG_FLAGS, build_client_parser
from taskmill_client.app.client.config import (
    ClientConfigError,
    ClientSettings,
    MergeGateKind,
    RuntimeKind,
    default_client_home,
    default_config_path,
    load_client_settings,
    resolve_config_path,
)
from taskmill_client.app.client.github_app_cli import FRONT_AGENT_ROLE, add_github_app_command
from taskmill_client.app.client.github_app_cli import (
    validate_impersonation_apps as validate_impersonation_apps,
)
from taskmill_client.app.client.init_cli import init_command
from taskmill_client.app.client.logs_cli import configure_logging as configure_logging
from taskmill_client.app.client.logs_cli import logs_command
from taskmill_client.app.client.runner import (
    MANAGER_TOKEN_FILE,
    WorkerFactory,
    saved_manager_token,
)
from taskmill_client.app.client.status_cli import has_manager_token, status_command
from taskmill_client.core.domain.errors import RuleViolationError, UnauthorizedError
from taskmill_client.core.domain.fleet import AgentProvider
from taskmill_client.core.domain.harness import AgentManifest
from taskmill_client.core.port.agent_runtime import AgentRuntime
from taskmill_client.core.port.pull_request_gateway import PullRequestGateway
from taskmill_client.core.service.harness.local_key import register_new_local_key
from taskmill_client.infra.harness.antigravity_agent_runtime import (
    AGY_COMMAND,
    AntigravityAgentRuntime,
)
from taskmill_client.infra.harness.claude_agent_runtime import ClaudeAgentRuntime
from taskmill_client.infra.harness.codex_agent_runtime import CODEX_COMMAND, CodexAgentRuntime
from taskmill_client.infra.harness.github_pr_gateway import GithubPullRequestGateway
from taskmill_client.infra.harness.http_daemon_control_plane import HttpDaemonControlPlane
from taskmill_client.infra.harness.http_manager_control_plane import HttpManagerControlPlane
from taskmill_client.infra.harness.scripted_agent_runtime import ScriptedAgentRuntime
from taskmill_client.infra.harness.scripted_pull_request_gateway import (
    ScriptedPullRequestGateway,
)
from taskmill_client.pkg.client_protocol import UpgradeRequiredError
from taskmill_client.pkg.device_login import DeviceLogin, DeviceLoginEffects, DeviceLoginError
from taskmill_client.pkg.fa_github_app import default_fa_github_app_path
from taskmill_client.pkg.github_app import GithubAppError
from taskmill_client.pkg.github_app_manifest import ManifestFlowError
from taskmill_client.pkg.key_pair import write_pem_atomic_0600
from taskmill_client.pkg.skills import SkillFolder

# Where the scripted runtime (`env: test`) reads its scenario and writes its turn log.
SCRIPTED_SCENARIO_FILE: str = "scripted-scenario.json"
SCRIPTED_LOG_FILE: str = "scripted-runtime.log"
# The command each provider's runtime launches, which `start` checks for on PATH.
PROVIDER_COMMANDS: dict[AgentProvider, str] = {
    AgentProvider.CLAUDE: "claude",
    AgentProvider.CODEX: CODEX_COMMAND,
    AgentProvider.ANTIGRAVITY: AGY_COMMAND,
}


async def login_command(
    server: str,
    sandbox_root: Path,
    client: httpx.AsyncClient | None = None,
    effects: DeviceLoginEffects | None = None,
    *,
    open_browser: bool = False,
) -> None:
    """Log in by approving a code in the browser, and keep the manager token."""
    if client is None:
        async with httpx.AsyncClient(base_url=server.rstrip("/")) as own:
            await login_command(server, sandbox_root, own, effects, open_browser=open_browser)
        return
    try:
        granted = await DeviceLogin(
            client, "agent_manager", effects, open_browser=open_browser
        ).run()
    except DeviceLoginError as error:
        raise ClientCommandError(f"Login failed: {error}") from error
    token_file = sandbox_root / MANAGER_TOKEN_FILE
    write_pem_atomic_0600(token_file, granted.token)
    print(f"Logged in successfully as {granted.username}. Manager token saved to {token_file}")


async def rotate_key_command(
    server: str,
    username: str,
    sandbox_root: Path,
    agent_keys_dir: Path,
    client: httpx.AsyncClient | None = None,
) -> None:
    """Replace an agent's key, with the manager token that `client login` saved."""
    server = server.rstrip("/")
    manager_cp = HttpManagerControlPlane(server, saved_manager_token(sandbox_root), client=client)
    try:
        agents = await manager_cp.get_agents()
    except (UnauthorizedError, RuleViolationError) as error:
        raise ClientCommandError(
            f"The saved manager token was refused ({error}).\nPlease run 'taskmill login' again."
        ) from error
    target = next((a for a in agents if a.username == username), None)
    if target is None:
        raise ClientCommandError(f"Agent '{username}' not found in tenant.")

    # Generate a key, register it with rotate=True, and only then replace the old private key
    key_file = agent_keys_dir / f"{username}.pem"
    res = await register_new_local_key(manager_cp, target.actor_id, key_file, rotate=True)
    print(f"Key rotated successfully for agent {username}. New key fingerprint: {res.fingerprint}")


def build_worker_factory(settings: ClientSettings) -> WorkerFactory:
    mcp_url = f"{settings.server.rstrip('/')}/mcp"
    runtimes: dict[AgentProvider, AgentRuntime] = {
        AgentProvider.CLAUDE: ClaudeAgentRuntime(mcp_url),
        AgentProvider.CODEX: CodexAgentRuntime(mcp_url, extra_args=settings.runtime_args.codex),
        AgentProvider.ANTIGRAVITY: AntigravityAgentRuntime(
            mcp_url, extra_args=settings.runtime_args.agy
        ),
    }
    home: Path = default_client_home()
    for provider, kind in settings.runtimes.items():
        if kind is RuntimeKind.SCRIPTED:
            runtimes[provider] = ScriptedAgentRuntime(
                mcp_url, home / SCRIPTED_SCENARIO_FILE, home / SCRIPTED_LOG_FILE
            )
    merge_gate: PullRequestGateway = (
        ScriptedPullRequestGateway()
        if settings.merge_gate is MergeGateKind.SCRIPTED
        else GithubPullRequestGateway()
    )
    return runner.make_worker_factory(
        settings,
        runtimes=runtimes,
        skills=SkillFolder(settings.skill_path),
        merge_gate=merge_gate,
        daemon_control_plane_factory=HttpDaemonControlPlane,
    )


def _manager_control_plane(
    settings: ClientSettings, client: httpx.AsyncClient | None = None
) -> HttpManagerControlPlane:
    return HttpManagerControlPlane(
        settings.server, saved_manager_token(settings.sandbox_root), client
    )


async def run_manager_command(settings: ClientSettings) -> None:
    """One HTTP client lives as long as the manager, so its polls reuse one connection."""
    async with httpx.AsyncClient() as client:
        await runner.run_manager(
            settings,
            control_plane=_manager_control_plane(settings, client),
            worker_factory=build_worker_factory(settings),
            skills=SkillFolder(settings.skill_path),
        )


async def daemon_command(settings: ClientSettings, username: str) -> None:
    await runner.run_daemon(
        settings,
        username,
        control_plane=_manager_control_plane(settings),
        worker_factory_fn=build_worker_factory,
    )


def required_binaries(manifests: list[AgentManifest]) -> list[str]:
    return runner.required_binaries(manifests, PROVIDER_COMMANDS)


async def refuse_when_binaries_missing(settings: ClientSettings) -> None:
    """A provider on the scripted runtime launches no CLI, so its CLI is not required."""
    commands: dict[AgentProvider, str] = {
        provider: command
        for provider, command in PROVIDER_COMMANDS.items()
        if settings.runtimes.get(provider) is not RuntimeKind.SCRIPTED
    }
    await runner.refuse_when_binaries_missing(settings, _manager_control_plane(settings), commands)


def run_args_of(args: argparse.Namespace) -> list[str]:
    """`up --foreground` with the flags `up` was given, unchanged."""
    flags: list[tuple[str, object]] = [("config", args.config)]
    flags += [(name, getattr(args, name)) for name in CONFIG_FLAGS]
    given: list[str] = []
    for name, value in flags:
        if value is not None:
            given += [f"--{name.replace('_', '-')}", str(value)]
    return ["up", "--foreground", *given]


def start_command(settings: ClientSettings, args: argparse.Namespace) -> None:
    pidfile: ClientPidfile = ClientPidfile(settings.sandbox_root / PIDFILE_NAME)
    if pidfile.is_held():
        raise AlreadyRunningError(pidfile.holder_pid())
    if settings.log_file is None:
        raise ClientCommandError("`taskmill up` needs `log_file` in the config")
    asyncio.run(refuse_when_binaries_missing(settings))
    launcher: ClientLauncher = ClientLauncher(
        pidfile, settings.sandbox_root, Path(sys.executable).parent / "taskmill"
    )
    print(launcher.launch(run_args_of(args)))


def stop_command(
    settings: ClientSettings,
    timeout_seconds: float | None = None,
    mode: StopMode = StopMode.GRACEFULLY,
) -> None:
    pidfile: ClientPidfile = ClientPidfile(settings.sandbox_root / PIDFILE_NAME)
    if not pidfile.is_held():
        print("not running")
        return
    stop_running_client(pidfile, timeout_seconds, mode=mode)


def _settings_of(args: argparse.Namespace) -> ClientSettings:
    overrides = {name: getattr(args, name, None) for name in CONFIG_FLAGS}
    allow_missing = args.command == "login" and bool(overrides.get("server"))
    config_file = resolve_config_path(
        getattr(args, "config", None), allow_missing_default=allow_missing
    )
    return load_client_settings(config_file, overrides)


_CLIENT_ERRORS = (
    AlreadyRunningError,
    ClientCommandError,
    ClientConfigError,
    UpgradeRequiredError,
    httpx.HTTPError,
)


def run_client_command(args: argparse.Namespace) -> None:
    """Run the `taskmill` command parsed into `args`."""
    try:
        _dispatch(args)
    except _CLIENT_ERRORS as error:
        message = str(error) or (
            "" if isinstance(error, ClientCommandError) else type(error).__name__
        )
        if message:
            sys.stderr.write(f"{message}\n")
        sys.exit(1)


def _add_github_app(args: argparse.Namespace) -> None:
    """Runs before any settings load: it creates the config file when it is missing."""
    if args.config is not None:
        config_path: Path = args.config
    elif args.role == FRONT_AGENT_ROLE:
        config_path = default_fa_github_app_path()
    else:
        config_path = default_config_path()
    try:
        add_github_app_command(
            role=args.role,
            config_path=config_path,
            org=args.org,
            app_name=args.name,
            open_browser=args.open_browser and not args.no_browser,
        )
    except (ManifestFlowError, GithubAppError) as error:
        raise ClientCommandError(str(error)) from error


def _dispatch(args: argparse.Namespace) -> None:
    if args.command == "init":
        open_browser: bool = getattr(args, "open_browser", False)
        asyncio.run(
            init_command(
                config_path=args.config,
                server=args.server,
                skill_path=args.skill_path,
                force=args.force,
                provider_commands=PROVIDER_COMMANDS,
                run_login=lambda s, r: login_command(s, r, open_browser=open_browser),
                out=sys.stdout,
            )
        )
        return
    if args.command == "admin" and args.admin_command == "github-app":
        _add_github_app(args)
        return
    settings = _settings_of(args)
    foreground_up = args.command == "up" and getattr(args, "foreground", False)
    if foreground_up:
        ClientPidfile(settings.sandbox_root / PIDFILE_NAME).lock()
    configure_logging(
        settings.log_file if foreground_up else None,
        mirror_stderr=foreground_up and sys.stderr.isatty(),
    )
    if args.command == "login":
        asyncio.run(
            login_command(
                settings.server,
                settings.sandbox_root,
                open_browser=getattr(args, "open_browser", False),
            )
        )
    elif foreground_up:
        asyncio.run(run_manager_command(settings))
    elif args.command == "up":
        start_command(settings, args)
    elif args.command == "down":
        stop_command(
            settings,
            args.timeout,
            mode=getattr(args, "mode", StopMode.GRACEFULLY),
        )
    elif args.command == "status":
        fetch = (
            _manager_control_plane(settings).get_agents
            if has_manager_token(settings.sandbox_root, MANAGER_TOKEN_FILE)
            else None
        )
        asyncio.run(status_command(settings, fetch, sys.stdout))
    elif args.command == "logs":
        logs_command(settings.log_file, sys.stdout, lines=args.lines, follow=args.follow)
    elif args.command == "admin":
        _dispatch_admin(args, settings)


def _dispatch_admin(args: argparse.Namespace, settings: ClientSettings) -> None:
    if args.admin_command == "key":
        s = settings
        asyncio.run(rotate_key_command(s.server, args.agent, s.sandbox_root, s.agent_keys_dir))
    elif args.admin_command == "daemon":
        asyncio.run(daemon_command(settings, args.agent))


def main(argv: list[str] | None = None) -> None:
    run_client_command(build_client_parser().parse_args(argv))
