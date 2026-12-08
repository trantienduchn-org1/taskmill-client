import argparse
import asyncio
import json
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

from taskmill_client.app.fa.api import (
    CliError,
    ConflictCliError,
    JsonObject,
    TaskmillApi,
    TransientCliError,
)
from taskmill_client.app.fa.credentials import FrontAgentCredentials
from taskmill_client.app.fa.plan_text import (
    Plan,
    PlanChild,
    PlanHolder,
    format_ask,
    format_blocked,
    format_holder,
    format_summary,
    has_harness_support_blocker,
    is_settled,
    waiting_outside,
)
from taskmill_client.app.fa.skill_cli import install_front_agent_skill
from taskmill_client.pkg.device_login import DeviceLogin, DeviceLoginError, DeviceToken
from taskmill_client.pkg.fa_github_app import default_fa_github_app_path, mint_fa_github_token
from taskmill_client.pkg.github_app import GithubAppError

EXIT_OK: int = 0
EXIT_ERROR: int = 1
EXIT_NOT_CONFIGURED: int = 3
EXIT_WAIT_ASKS: int = 10
EXIT_RUN_CLOSED: int = 11
EXIT_INTERRUPTED: int = 130
HEARTBEAT_INTERVAL_SECONDS: float = 60.0
HEARTBEAT_LEASE_SECONDS: int = 600
MAX_RETRY_SECONDS: float = 300.0
MAX_RETRY_DOUBLINGS: int = 10
NO_HOLDER_NOTE: str = "no one holds the plan"

EPILOG: str = """exit codes:
  0   done
  1   the server, the input, or the configured Front Agent GitHub App failed
  3   `gh-token` found no Front Agent GitHub App configured locally
  10  `plan wait` found open items for you: questions (answer with `taskmill-fa ask answer`),
      handoffs such as draft review / merge approval (act on the board), or a released child
      blocked by a harness-support (`HS-*`) ticket
      (`plan wait` retries a lost connection or a 5xx, and runs until the plan needs you or
      settles; a released child blocked by another ticket outside the plan is only noted on
      stderr as `CHILD blocked by BLOCKER`, and the wait goes on)
  11  `plan wait --run-id` stopped because the unattended run was already closed (409)
  130 interrupted
"""


class FrontAgentCli:
    """The front agent's commands that hold logic beyond one HTTP call: `login`, `plan wait` and
    `ask answer`. `plan wait` is level-triggered: every pass reads the plan afresh."""

    def __init__(self, api: TaskmillApi, credentials: FrontAgentCredentials, as_json: bool) -> None:
        self._api = api
        self._credentials = credentials
        self._as_json = as_json

    def login(self, url: str, *, open_browser: bool = False) -> int:
        """Log in by approving a code in the browser; no password reaches this terminal."""
        granted: DeviceToken = asyncio.run(self._device_login(url, open_browser=open_browser))
        self._credentials.save(granted.token, granted.expires_at, server_url=url)
        print(f"logged in as {granted.username}; token expires {granted.expires_at}")
        return EXIT_OK

    @staticmethod
    async def _device_login(url: str, *, open_browser: bool = False) -> DeviceToken:
        async with httpx.AsyncClient(base_url=url.rstrip("/")) as http:
            try:
                return await DeviceLogin(http, "front_agent", open_browser=open_browser).run()
            except DeviceLoginError as error:
                raise CliError(str(error)) from error

    def plan_wait(
        self,
        key: str,
        interval: float,
        *,
        since_seq: int | None = None,
        run_id: int | None = None,
    ) -> int:
        failures: int = 0
        noted_blocked: list[str] = []
        noted_holder: str = NO_HOLDER_NOTE
        last_heartbeat: float | None = None
        while True:
            try:
                raw_plan: JsonObject = self._api.get(f"/api/plans/{key}")
            except TransientCliError as error:
                failures += 1
                self._retry_after(error, interval, failures)
                continue
            failures = 0
            plan: Plan = Plan.from_json(raw_plan)
            noted_holder = self._note_holder(plan.holder, noted_holder)
            blocked: list[PlanChild] = waiting_outside(plan)
            if plan.asks or has_harness_support_blocker(blocked):
                if run_id is not None and not self._confirm_run_open(run_id):
                    return EXIT_RUN_CLOSED
                lines: list[str] = [format_ask(ask) for ask in plan.asks]
                lines += [format_blocked(child) for child in blocked]
                self._print(raw_plan, "\n".join(lines))
                return EXIT_WAIT_ASKS
            noted_blocked = self._note_blocked(blocked, noted_blocked)
            if is_settled(plan):
                if run_id is not None and not self._confirm_run_open(run_id):
                    return EXIT_RUN_CLOSED
                self._print(raw_plan, format_summary(plan, since_seq=since_seq))
                return EXIT_OK
            if run_id is not None:
                try:
                    last_heartbeat = self._heartbeat_if_due(run_id, last_heartbeat)
                except ConflictCliError:
                    print(f"unattended run {run_id} is closed; stopping wait", file=sys.stderr)
                    return EXIT_RUN_CLOSED
            time.sleep(interval)

    def _send_heartbeat(self, run_id: int) -> bool:
        """Send one heartbeat POST; returns True on 200 and False on a transient error."""
        try:
            self._api.post(
                f"/api/unattended/runs/{run_id}/heartbeat",
                {"lease_seconds": HEARTBEAT_LEASE_SECONDS},
            )
        except TransientCliError as error:
            print(f"heartbeat warning: {error}", file=sys.stderr)
            return False
        return True

    def _confirm_run_open(self, run_id: int) -> bool:
        """Confirm an unattended run is still open before returning asks or settled state."""
        try:
            self._send_heartbeat(run_id)
        except ConflictCliError:
            print(f"unattended run {run_id} is closed; stopping wait", file=sys.stderr)
            return False
        return True

    def _heartbeat_if_due(self, run_id: int, last_heartbeat: float | None) -> float | None:
        """Refresh the unattended run lease every HEARTBEAT_INTERVAL_SECONDS while waiting."""
        now: float = time.monotonic()
        if last_heartbeat is not None and now - last_heartbeat < HEARTBEAT_INTERVAL_SECONDS:
            return last_heartbeat
        return now if self._send_heartbeat(run_id) else last_heartbeat

    @staticmethod
    def _note_holder(holder: PlanHolder | None, noted: str) -> str:
        """Tell stderr when the plan's holder differs from the last note; a plan nobody holds
        is not news at the first poll."""
        note: str = f"now with {format_holder(holder)}" if holder else NO_HOLDER_NOTE
        if note != noted:
            print(note, file=sys.stderr)
        return note

    @staticmethod
    def _note_blocked(blocked: list[PlanChild], noted: list[str]) -> list[str]:
        """Tell stderr when the children blocked outside the plan differ from the last note."""
        lines: list[str] = [format_blocked(child) for child in blocked]
        if lines == noted:
            return noted
        if lines:
            print("\n".join(["waiting; outside the plan:", *lines]), file=sys.stderr)
        else:
            print("no child is blocked outside the plan any more", file=sys.stderr)
        return lines

    @staticmethod
    def _retry_after(error: TransientCliError, interval: float, failures: int) -> None:
        delay: float = min(interval * 2 ** min(failures, MAX_RETRY_DOUBLINGS), MAX_RETRY_SECONDS)
        print(f"{error}; retrying in {delay:g}s", file=sys.stderr)
        time.sleep(delay)

    def ask_answer(self, ticket: str, request_id: int, text: str) -> int:
        ticket_id: int = self._api.get(f"/api/tickets/{ticket}")["id"]
        answer: Any = self._api.post(
            f"/api/tickets/{ticket_id}/work-requests/{request_id}/answer", {"result": text}
        )
        self._print(answer, f"answered request {request_id} on ticket {ticket}")
        return EXIT_OK

    def _print(self, server_json: Any, text: str) -> None:
        print(json.dumps(server_json, indent=2) if self._as_json else text)


def build_fa_parser() -> argparse.ArgumentParser:
    """Build the `taskmill-fa` CLI parser. `--url` and `--json` are accepted before or after the
    command."""
    common = argparse.ArgumentParser(add_help=False, argument_default=argparse.SUPPRESS)
    common.add_argument(
        "--url",
        help=(
            "server URL (default: $TASKMILL_URL, saved login URL, "
            "~/.taskmill/client/config.yaml, or localhost)"
        ),
    )
    common.add_argument("--json", action="store_true", help="print the server's JSON")
    parser = argparse.ArgumentParser(
        prog="taskmill-fa",
        description="Front agent client of the taskmill board.",
        epilog=EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        parents=[common],
    )
    commands = parser.add_subparsers(dest="command", required=True)
    login_p = commands.add_parser(
        "login", help="get a front-agent token, approved in the browser", parents=[common]
    )
    login_p.add_argument(
        "--open-browser",
        action="store_true",
        help="open the approval URL in the default browser automatically",
    )

    plan_sub = commands.add_parser("plan", help="work with a plan").add_subparsers(
        dest="plan_command", required=True
    )
    wait = plan_sub.add_parser(
        "wait",
        help="block until the plan needs you: a question, or all its work done",
        parents=[common],
    )
    wait.add_argument("key")
    wait.add_argument("--interval", type=float, default=10.0, help="seconds between reads")
    wait.add_argument(
        "--since",
        type=int,
        default=None,
        metavar="SEQ",
        help="only print comments with seq greater than SEQ",
    )
    wait.add_argument(
        "--run-id",
        type=int,
        default=None,
        metavar="ID",
        help="unattended run ID to heartbeat every 60s while waiting",
    )

    ask_sub = commands.add_parser("ask", help="answer a question").add_subparsers(
        dest="ask_command", required=True
    )
    answer = ask_sub.add_parser(
        "answer", help="answer an open question to the master", parents=[common]
    )
    answer.add_argument("ticket", metavar="TICKET_KEY")
    answer.add_argument("request_id", type=int)
    text_group = answer.add_mutually_exclusive_group(required=True)
    text_group.add_argument("--text", help="the text itself")
    text_group.add_argument("--file", type=Path, help="read the text from this file")

    gh_token_p = commands.add_parser(
        "gh-token",
        help=(
            "print a GitHub App token for the local Front Agent bot "
            "(exit 3 if no Front Agent GitHub App is configured)"
        ),
    )
    gh_token_p.add_argument(
        "--config",
        type=Path,
        default=None,
        help=(
            "Front Agent GitHub App config YAML (default: ~/.taskmill/front-agent/github-app.yaml)"
        ),
    )

    skill_sub = commands.add_parser(
        "skill", help="manage the bundled front-agent skill"
    ).add_subparsers(dest="skill_command", required=True)
    skill_install_p = skill_sub.add_parser(
        "install",
        help="install or update the bundled front-agent skill into a skills directory",
    )
    skill_install_p.add_argument(
        "--path",
        type=Path,
        required=True,
        help="target skills directory (installs <path>/front-agent/SKILL.md)",
    )
    skill_install_p.add_argument(
        "--force",
        action="store_true",
        help="overwrite an existing front-agent skill without prompting",
    )
    return parser


def _required_text(args: argparse.Namespace, inline: str, from_file: str) -> str:
    path: Path | None = getattr(args, from_file)
    if path is not None:
        try:
            return path.read_text()
        except OSError as error:
            raise CliError(f"cannot read {path}: {error}") from error
    text: str | None = getattr(args, inline)
    if text is None:
        raise CliError(f"--{inline} or --{from_file.replace('_', '-')} is needed")
    return text


def _command_for(args: argparse.Namespace, cli: FrontAgentCli, url: str) -> Callable[[], int]:
    if args.command == "login":
        return lambda: cli.login(url, open_browser=getattr(args, "open_browser", False))
    if args.command == "ask":
        return lambda: cli.ask_answer(
            args.ticket, args.request_id, _required_text(args, "text", "file")
        )
    return lambda: cli.plan_wait(args.key, args.interval, since_seq=args.since, run_id=args.run_id)


def _mint_gh_token(config_path: Path | None) -> int:
    target: Path = config_path if config_path is not None else default_fa_github_app_path()
    try:
        token: str | None = mint_fa_github_token(target)
    except GithubAppError as error:
        raise CliError(str(error)) from error
    if token is None:
        print(f"no Front Agent GitHub App configured at {target}", file=sys.stderr)
        return EXIT_NOT_CONFIGURED
    print(token)
    return EXIT_OK


def _run(args: argparse.Namespace) -> int:
    if args.command == "gh-token":
        return _mint_gh_token(args.config)
    if args.command == "skill":
        return install_front_agent_skill(args.path, force=args.force)
    credentials = FrontAgentCredentials()
    url: str = credentials.server_url(getattr(args, "url", None))
    token: str | None = None if args.command == "login" else credentials.token()
    with TaskmillApi(url, token) as api:
        cli = FrontAgentCli(api, credentials, getattr(args, "json", False))
        return _command_for(args, cli, url)()


def main() -> None:
    args: argparse.Namespace = build_fa_parser().parse_args()
    try:
        code: int = _run(args)
    except CliError as error:
        print(f"error: {error}", file=sys.stderr)
        code = EXIT_ERROR
    except KeyboardInterrupt:
        code = EXIT_INTERRUPTED
    sys.exit(code)
