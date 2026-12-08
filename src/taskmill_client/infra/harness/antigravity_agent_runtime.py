import asyncio
import hashlib
import json
import os
import re
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from taskmill_client.core.domain.harness import (
    Agent,
    AgentActivity,
    AgentOutput,
    AgentQuery,
    AgentRunError,
    TurnFailure,
)
from taskmill_client.core.port.agent_runtime import AgentRuntime
from taskmill_client.infra.harness.antigravity_turn import AntigravityTurn
from taskmill_client.infra.harness.session_prompt import skill_paths_prompt
from taskmill_client.infra.harness.subprocess_runtime import (
    AGENTS_SKILLS_DIR,
    STDOUT_LINE_LIMIT,
    SubprocessTurnOutcome,
    decode_agent_output,
    stream_subprocess_turn,
)
from taskmill_client.pkg.runtime_args import (
    AGY_MISSING_PERMISSION_MODE_ERROR,
    agy_has_permission_mode,
)
from taskmill_client.pkg.skills import exclude_from_git

AGY_COMMAND: str = "agy"
# Not a single global name like "board" or "taskmill_board": agy loads the owner's own MCP servers
# too and persists discovered tool schemas on disk under `~/.gemini/antigravity-cli/mcp/<name>/`.
# Sharing one server name across concurrent Antigravity agents lets one role's tool list overwrite
# another's, so each agent gets its own server name prefixed with this value and its username.
MCP_SERVER_PREFIX: str = "taskmill_board"
MCP_SERVER_SAFE_USERNAME: re.Pattern[str] = re.compile(r"^[A-Za-z0-9_-]+$")
MCP_SERVER_UNSAFE_CHARS: re.Pattern[str] = re.compile(r"[^A-Za-z0-9_-]+")
SKILLS_DIR: str = AGENTS_SKILLS_DIR
MCP_CONFIG: str = ".agents/mcp_config.json"

# What agy prints for an account that has used up its quota, and for a credit balance too low to
# go on; the first says how long until the quota is back.
USAGE_LIMIT_TEXT: re.Pattern[str] = re.compile(
    r"quota reached|credits balance is too low", re.IGNORECASE
)
AUTH_ERROR_TEXT: re.Pattern[str] = re.compile(
    r"failed to authenticate|oauth.*expired|not logged in|invalid credentials",
    re.IGNORECASE,
)
RESETS_IN: re.Pattern[str] = re.compile(r"Resets in (?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?")
# On stderr, a failed run ends with this line and a JSON object.
AGY_ERROR: re.Pattern[str] = re.compile(r"^AGY_ERROR: (\{.*\})$", re.MULTILINE)
API_ERROR_STATUSES: set[str] = {
    "RESOURCE_EXHAUSTED",
    "UNAVAILABLE",
    "INTERNAL",
    "DEADLINE_EXCEEDED",
}


class AntigravityAgentRuntime(AgentRuntime):
    """Implements AgentRuntime on the `agy` CLI: one `agy --print --output-format stream-json`
    run per turn, its final answer held to the turn's schema by `--json-schema`, and the session
    resumed with `--conversation <id>`.

    The agent's tools are the board's, served over MCP at `mcp_url`. agy has no way to send a
    token from the environment, so the turn's `board_token` is written, for the run, into the
    agent folder's `.agents/mcp_config.json`, which agy reads as the workspace's MCP servers.
    `--dangerously-skip-permissions` is not hardcoded; callers opt in via `runtime_args.agy`
    (forwarded verbatim as `extra_args`). agy also loads the owner's account-wide MCP servers,
    and the agent's tool rules and permission mode are Claude's and do not apply. Its effort
    goes to agy as `--effort`, beside a model id that carries no effort suffix, which agy
    refuses to combine."""

    def __init__(self, mcp_url: str, extra_args: Sequence[str] = ()) -> None:
        self._mcp_url = mcp_url
        self._extra_args: tuple[str, ...] = tuple(extra_args)

    async def query(self, query: AgentQuery) -> AsyncIterator[AgentActivity | AgentOutput]:
        who: str = f"{query.agent.actor.username} on ticket {query.ticket_id}"
        if not agy_has_permission_mode(self._extra_args):
            raise AgentRunError(
                f"{who}: {AGY_MISSING_PERMISSION_MODE_ERROR}",
                TurnFailure.AUTH_ERROR,
            )
        try:
            await asyncio.to_thread(self._prepare_folder, query)
            turn: AntigravityTurn = AntigravityTurn()
            activities: list[AgentActivity] = []
            outcome = SubprocessTurnOutcome()
            async for activity in stream_subprocess_turn(
                who=who,
                command_name=AGY_COMMAND,
                schema_body=query.output_schema(),
                spawn=lambda schema: self._spawn(query, schema),
                stdin_payload=f"{self._message(query)}\n",
                read_line=turn.read,
                activities=activities,
                outcome=outcome,
                on_line=lambda: self._check_session(who, query, turn, activities),
            ):
                yield activity
            if outcome.returncode != 0 or turn.failure is not None:
                raise self._error(who, turn.failure, outcome.stderr, outcome.returncode, activities)
            yield self._output(who, query, turn, activities)
        finally:
            (query.agent.cwd / MCP_CONFIG).unlink(missing_ok=True)

    def _message(self, q: AgentQuery) -> str:
        """The turn's message, as the one user message agy reads on stdin. A new session opens
        by pointing to each skill's `SKILL.md` path in order; the work follows."""
        text: str = skill_paths_prompt(q, SKILLS_DIR, mcp_url=self._mcp_url)
        return json.dumps({"event": "user", "message": {"content": text}})

    async def _spawn(self, q: AgentQuery, schema: Path) -> asyncio.subprocess.Process:
        """agy in the agent's folder, in its own process group so a kill takes its commands with
        it. The prompt goes in on stdin as a stream-json message: argv is visible to every
        process on the machine, and `--print` needs an argument even then, so it is empty."""
        agent: Agent = q.agent
        resume: list[str] = ["--conversation", q.session_id] if q.session_id is not None else []
        argv: list[str] = [
            AGY_COMMAND,
            "--print", "",
            "--input-format", "stream-json",
            "--output-format", "stream-json",
            "--json-schema", str(schema),
            "--model", agent.model,
            "--effort", agent.effort,
            *resume,
            *self._extra_args,
        ]  # fmt: skip
        return await asyncio.create_subprocess_exec(
            *argv,
            cwd=agent.cwd,
            env={**os.environ, **agent.env},
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=STDOUT_LINE_LIMIT,
            start_new_session=True,
        )

    def _prepare_folder(self, q: AgentQuery) -> None:
        """Write the board's MCP server, with this turn's token, to `<cwd>/.agents/mcp_config.json`,
        for the owner only, and keep it out of the clone's `git status`."""
        agent: Agent = q.agent
        (agent.cwd / MCP_CONFIG).parent.mkdir(parents=True, exist_ok=True)
        server_name: str = self._mcp_server_name(agent.actor.username)
        config: dict[str, Any] = {
            "mcpServers": {
                server_name: {
                    "url": self._mcp_url,
                    "headers": {"Authorization": f"Bearer {q.board_token}"},
                }
            }
        }
        descriptor: int = os.open(
            agent.cwd / MCP_CONFIG, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600
        )
        with os.fdopen(descriptor, "w") as file:
            json.dump(config, file)
        exclude_from_git(agent.cwd, MCP_CONFIG)

    @staticmethod
    def _mcp_server_name(username: str) -> str:
        """Scope the board MCP server name per agent so concurrent Antigravity turns never share
        or overwrite each other's cached tool schemas under `~/.gemini/antigravity-cli/mcp/`."""
        if MCP_SERVER_SAFE_USERNAME.fullmatch(username):
            return f"{MCP_SERVER_PREFIX}_{username}"
        digest: str = hashlib.sha256(username.encode("utf-8")).hexdigest()[:8]
        slug: str = MCP_SERVER_UNSAFE_CHARS.sub("_", username).strip("_-")
        return f"{MCP_SERVER_PREFIX}_{slug}_{digest}" if slug else f"{MCP_SERVER_PREFIX}_{digest}"

    @staticmethod
    def _check_session(
        who: str, q: AgentQuery, turn: AntigravityTurn, activities: list[AgentActivity]
    ) -> None:
        """agy starts a fresh conversation, and says so only on stderr, when asked to resume one
        it has no record of: that shows as another conversation id. The turn stops there, as
        its work would lack the context of the session."""
        if q.session_id is None or turn.conversation_id in (None, q.session_id):
            return
        raise AgentRunError(
            f"{who}: agy has no conversation {q.session_id}",
            TurnFailure.SESSION_LOST,
            activities=activities,
        )

    @staticmethod
    def _error(
        who: str,
        failure: str | None,
        stderr: str,
        returncode: int,
        activities: list[AgentActivity],
    ) -> AgentRunError:
        """The failure of a run that exited non-zero or ended with an error `result`. agy gives
        the reason in the result and again on stderr, where its last line is `AGY_ERROR:` and
        a JSON object with the API status and code."""
        match: re.Match[str] | None = AGY_ERROR.search(stderr)
        details: dict[str, Any] = AntigravityAgentRuntime._details(match)
        said: str = (
            (failure or "").strip()
            or str(details.get("short_error") or "").strip()
            or stderr.strip()
            or f"agy exited with status {returncode}"
        )
        reason: str = said.splitlines()[0]
        code: Any = details.get("error_code")
        cli_error_text: str = (failure or "").strip() or str(
            details.get("short_error") or ""
        ).strip()
        if USAGE_LIMIT_TEXT.search(said):
            kind = TurnFailure.USAGE_LIMIT
        elif (
            details.get("status") == "UNAUTHENTICATED"
            or code == 401
            or AUTH_ERROR_TEXT.search(cli_error_text)
        ):
            kind = TurnFailure.AUTH_ERROR
        elif details.get("status") in API_ERROR_STATUSES or (
            isinstance(code, int) and (code == 429 or code >= 500)
        ):
            kind = TurnFailure.API_ERROR
        else:
            kind = TurnFailure.AGENT_ERROR
        resets_at: str | None = (
            AntigravityAgentRuntime._resets_at(said) if kind is TurnFailure.USAGE_LIMIT else None
        )
        return AgentRunError(f"{who}: {reason}", kind, resets_at, 0.0, activities)

    @staticmethod
    def _details(match: re.Match[str] | None) -> dict[str, Any]:
        """The JSON object of the `AGY_ERROR:` line; empty when there is none."""
        if match is None:
            return {}
        try:
            details: Any = json.loads(match.group(1))
        except ValueError:
            return {}
        return details if isinstance(details, dict) else {}

    @staticmethod
    def _resets_at(said: str) -> str | None:
        """When a quota is back, if agy says so as `Resets in 19h13m54s`."""
        found: re.Match[str] | None = RESETS_IN.search(said)
        if found is None or not any(found.groups()):
            return None
        hours, minutes, seconds = (int(part or 0) for part in found.groups())
        at: datetime = datetime.now(UTC) + timedelta(hours=hours, minutes=minutes, seconds=seconds)
        return at.isoformat(timespec="seconds")

    @staticmethod
    def _output(
        who: str, q: AgentQuery, turn: AntigravityTurn, activities: list[AgentActivity]
    ) -> AgentOutput:
        """The structured answer as the turn's output. Cost is 0: agy reports usage, not
        dollars (issue #548)."""
        answer: dict[str, Any] | None = turn.answer
        if turn.conversation_id is None or answer is None:
            raise AgentRunError(f"{who}: agy ended without an answer", activities=activities)
        return decode_agent_output(
            who, answer, q, turn.conversation_id, 0.0, activities, turn.usage
        )
