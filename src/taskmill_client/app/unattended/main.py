import argparse
import json
import sys
from collections.abc import Sequence
from dataclasses import asdict
from pathlib import Path

from taskmill_client.app.fa.api import CliError
from taskmill_client.app.fa.credentials import FrontAgentCredentials
from taskmill_client.app.unattended.config import (
    UnattendedConfig,
    UnattendedConfigError,
    load_unattended_config,
)
from taskmill_client.core.domain.fleet import AgentProvider
from taskmill_client.core.port.unattended import UnattendedApiError
from taskmill_client.core.service.unattended_dispatcher_service import (
    UnattendedDispatcherService,
    UnattendedTickResult,
)
from taskmill_client.infra.unattended.antigravity_desktop_runtime import AntigravityDesktopRuntime
from taskmill_client.infra.unattended.github_issue_provider import GitHubIssueProvider
from taskmill_client.infra.unattended.http_unattended_runs_client import HttpUnattendedRunsClient
from taskmill_client.pkg.fa_github_app import mint_fa_github_token
from taskmill_client.pkg.github_app import GithubAppError

EXIT_OK: int = 0
EXIT_ERROR: int = 1


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="taskmill-unattended",
        description="0-token unattended run dispatcher for Taskmill (ADR 0044).",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="Path to unattended config YAML (default: ~/.taskmill/unattended/config.yaml)",
    )
    parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Print tick result as JSON",
    )
    return parser


def _format_tick_result(result: UnattendedTickResult, *, as_json: bool) -> str:
    if as_json:
        payload = asdict(result)
        payload["action"] = result.action.value
        payload["crashed_run_ids"] = list(result.crashed_run_ids)
        return json.dumps(payload)

    parts: list[str] = [f"action={result.action.value}"]
    if result.crashed_run_ids:
        parts.append(f"crashed={','.join(str(i) for i in result.crashed_run_ids)}")
    if result.started_run_id is not None:
        parts.append(f"run_id={result.started_run_id}")
    if result.source_ref:
        parts.append(f"source_ref={result.source_ref}")
    if result.session_id:
        parts.append(f"session_id={result.session_id}")
    if result.detail:
        parts.append(f"detail={result.detail}")
    return " ".join(parts)


def _build_runtime(config: UnattendedConfig) -> AntigravityDesktopRuntime:
    if config.provider is AgentProvider.ANTIGRAVITY:
        return AntigravityDesktopRuntime(
            project_id=config.project_id,
            model=config.antigravity_model_id(),
        )
    raise UnattendedConfigError(f"provider {config.provider.value!r} is not supported")


def run_tick(
    config: UnattendedConfig,
    *,
    server_url: str,
    token: str,
) -> UnattendedTickResult:
    """Wire adapters for one stateless tick and execute `UnattendedDispatcherService.tick()`."""
    gh_token: str | None = mint_fa_github_token()
    issue_provider = GitHubIssueProvider(config.repos, gh_token=gh_token)
    with (
        _build_runtime(config) as runtime,
        HttpUnattendedRunsClient(server_url, token) as runs_client,
    ):
        service = UnattendedDispatcherService(
            runs_client=runs_client,
            issue_provider=issue_provider,
            runtime=runtime,
            max_run_age_minutes=config.max_run_age_minutes,
            prompt_template=config.load_prompt_template(),
        )
        return service.tick()


def run(
    argv: Sequence[str] | None = None, *, credentials: FrontAgentCredentials | None = None
) -> int:
    """CLI entrypoint returning an exit code without calling `sys.exit`."""
    parser = _build_parser()
    args = parser.parse_args(argv)
    creds: FrontAgentCredentials = (
        credentials if credentials is not None else FrontAgentCredentials()
    )

    try:
        config: UnattendedConfig = load_unattended_config(args.config)
        server_url: str = creds.server_url(None)
        token: str = creds.token()
        result: UnattendedTickResult = run_tick(config, server_url=server_url, token=token)
    except (
        UnattendedConfigError,
        CliError,
        UnattendedApiError,
        GithubAppError,
        RuntimeError,
    ) as error:
        print(f"error: {error}", file=sys.stderr)
        return EXIT_ERROR

    print(_format_tick_result(result, as_json=args.as_json))
    return EXIT_OK


def main() -> None:
    sys.exit(run())
