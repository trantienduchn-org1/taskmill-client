import argparse
from pathlib import Path

from taskmill_client.app.client.client_process import (
    FORCEFUL_STOP_TIMEOUT_SECONDS,
    GRACEFUL_STOP_TIMEOUT_SECONDS,
    StopMode,
)
from taskmill_client.pkg.activity_redactor import ActivityLevel
from taskmill_client.pkg.github_app_manifest import SUPPORTED_APP_ROLES

CONFIG_FLAGS: tuple[str, ...] = (
    "server",
    "sandbox_root",
    "agent_keys_dir",
    "skill_path",
    "activity_level",
)


def build_client_parser() -> argparse.ArgumentParser:
    """Build the top-level `taskmill` CLI parser."""
    parser = argparse.ArgumentParser(
        prog="taskmill",
        description="Run and manage the local taskmill client.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    init_p = subparsers.add_parser(
        "init", help="Guided setup: login, check tools, and write ~/.taskmill/client/config.yaml"
    )
    init_p.add_argument("--config", type=Path, default=None, help="Config file path to write")
    init_p.add_argument("--server", default=None, help="Taskmill server URL")
    init_p.add_argument(
        "--skill-path", type=Path, default=None, help="Skills folder path (optional)"
    )
    init_p.add_argument(
        "--force", action="store_true", help="Overwrite an existing config without prompting"
    )
    init_p.add_argument(
        "--open-browser",
        action="store_true",
        help="Open the approval URL in the default browser automatically",
    )

    login_p = subparsers.add_parser(
        "login", help="Log in by approving a code in the browser and keep a manager token"
    )
    _add_common_flags(login_p, "server", "sandbox_root")
    login_p.add_argument(
        "--open-browser",
        action="store_true",
        help="Open the approval URL in the default browser automatically",
    )

    up_p = subparsers.add_parser("up", help="Start the local client (detached by default)")
    up_p.add_argument(
        "--foreground",
        action="store_true",
        help="Run the agent-manager fleet reconciler in the foreground",
    )
    _add_common_flags(up_p, *CONFIG_FLAGS)

    down_p = subparsers.add_parser(
        "down",
        help="Stop the running client (gracefully drains in-flight turns by default)",
    )
    _add_common_flags(down_p, "sandbox_root")
    down_p.add_argument(
        "--mode",
        type=StopMode,
        choices=list(StopMode),
        default=StopMode.GRACEFULLY,
        help=(
            "Shutdown mode: 'gracefully' waits for in-flight turns to finish "
            f"(default, {GRACEFUL_STOP_TIMEOUT_SECONDS:g} s timeout); "
            "'forcefully' cancels in-flight turns immediately "
            f"({FORCEFUL_STOP_TIMEOUT_SECONDS:g} s timeout)"
        ),
    )
    down_p.add_argument(
        "--timeout",
        type=float,
        default=None,
        help=(
            "Seconds to wait for the client to stop "
            f"(default: {GRACEFUL_STOP_TIMEOUT_SECONDS:g} gracefully, "
            f"{FORCEFUL_STOP_TIMEOUT_SECONDS:g} forcefully)"
        ),
    )

    status_p = subparsers.add_parser(
        "status", help="Show local client status and server-configured fleet"
    )
    _add_common_flags(status_p, "server", "sandbox_root")

    logs_p = subparsers.add_parser("logs", help="View local client logs")
    _add_common_flags(logs_p)
    logs_p.add_argument(
        "-f", "--follow", action="store_true", help="Stream new log lines as they are written"
    )
    logs_p.add_argument(
        "-n", "--lines", type=int, default=100, help="Number of trailing lines to show"
    )

    _add_admin_commands(subparsers)
    return parser


def _add_admin_commands(
    subparsers: "argparse._SubParsersAction[argparse.ArgumentParser]",
) -> None:
    admin_p = subparsers.add_parser("admin", help="Advanced operations and debugging commands")
    admin_sub = admin_p.add_subparsers(dest="admin_command", required=True)

    key_p = admin_sub.add_parser("key", help="Key operations")
    key_sub = key_p.add_subparsers(dest="key_command", required=True)
    rotate_p = key_sub.add_parser(
        "rotate", help="Rotate agent private/public key with the token `taskmill login` saved"
    )
    rotate_p.add_argument("agent", help="Agent username")
    _add_common_flags(rotate_p, "server", "sandbox_root", "agent_keys_dir")

    daemon_p = admin_sub.add_parser("daemon", help="Run one agent's worker alone (debugging)")
    daemon_p.add_argument("--agent", required=True, help="Agent username")
    _add_common_flags(
        daemon_p, "server", "sandbox_root", "agent_keys_dir", "skill_path", "activity_level"
    )

    gh_app_p = admin_sub.add_parser("github-app", help="Manage per-role GitHub Apps")
    gh_app_sub = gh_app_p.add_subparsers(dest="github_app_command", required=True)
    gh_add_p = gh_app_sub.add_parser(
        "add", help="Create and configure a GitHub App via Manifest Flow"
    )
    gh_add_p.add_argument(
        "--role",
        required=True,
        choices=SUPPORTED_APP_ROLES,
        help="Taskmill role this GitHub App will act as",
    )
    gh_add_p.add_argument("--org", help="GitHub organization slug (omit for personal account)")
    gh_add_p.add_argument("--name", help="Custom GitHub App name")
    gh_add_p.add_argument(
        "--config",
        type=Path,
        default=None,
        help=(
            "Config YAML to write (default: dedicated ~/.taskmill/front-agent/github-app.yaml "
            "for front_agent; updates ~/.taskmill/client/config.yaml for worker roles)"
        ),
    )
    gh_add_p.add_argument(
        "--open-browser",
        action="store_true",
        help="Open URLs in the default browser automatically",
    )
    gh_add_p.add_argument(
        "--no-browser",
        action="store_true",
        help="Print URLs instead of opening the browser (default behavior)",
    )


def _add_common_flags(parser: argparse.ArgumentParser, *names: str) -> None:
    parser.add_argument("--config", type=Path, help="Client config file (YAML)")
    flags: dict[str, dict[str, object]] = {
        "server": {"help": "Taskmill server URL"},
        "sandbox_root": {"type": Path, "help": "Sandbox root directory"},
        "agent_keys_dir": {"type": Path, "help": "Agent keys directory"},
        "skill_path": {"type": Path, "help": "Skills path"},
        "activity_level": {
            "type": ActivityLevel,
            "choices": list(ActivityLevel),
            "help": "Activity redaction level",
        },
    }
    for name in names:
        parser.add_argument(f"--{name.replace('_', '-')}", dest=name, default=None, **flags[name])  # type: ignore[arg-type]
