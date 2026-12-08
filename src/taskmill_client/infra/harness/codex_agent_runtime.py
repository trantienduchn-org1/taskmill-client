import asyncio
import json
import os
import re
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

from taskmill_client.core.domain.harness import (
    Agent,
    AgentActivity,
    AgentOutput,
    AgentQuery,
    AgentRunError,
    InvalidAgentOutput,
    TurnFailure,
)
from taskmill_client.core.port.agent_runtime import AgentRuntime
from taskmill_client.infra.harness.codex_turn import CodexTurn
from taskmill_client.infra.harness.session_prompt import skill_paths_prompt
from taskmill_client.infra.harness.subprocess_runtime import (
    AGENTS_SKILLS_DIR,
    STDOUT_LINE_LIMIT,
    SubprocessTurnOutcome,
    decode_agent_output,
    stream_subprocess_turn,
)
from taskmill_client.pkg.runtime_args import CODEX_ACCOUNT_FEATURES

CODEX_COMMAND: str = "codex"
MCP_SERVER: str = "board"
# The environment variable that carries the turn's board token to codex, which sends it as the
# bearer token to the board's MCP server. It is kept out of the agent's shell commands.
BOARD_TOKEN_ENV: str = "TASKMILL_BOARD_TOKEN"
SKILLS_DIR: str = AGENTS_SKILLS_DIR
ACCOUNT_FEATURES: tuple[str, ...] = CODEX_ACCOUNT_FEATURES

# The API error types and codes codex reports for a usage limit, and for a failure worth trying
# again.
USAGE_LIMIT_CODES: set[str] = {"usage_limit_reached", "quota_exceeded", "usage_not_included"}
AUTH_ERROR_CODES: set[str] = {
    "invalid_api_key",
    "authentication_error",
    "token_expired",
    "unauthorized",
}
API_ERROR_CODES: set[str] = {"server_overloaded", "internal_server_error", "rate_limit_exceeded"}
USAGE_LIMIT_TEXT: re.Pattern[str] = re.compile(r"hit your usage limit", re.IGNORECASE)
AUTH_ERROR_TEXT: re.Pattern[str] = re.compile(
    r"failed to authenticate|oauth.*expired|authentication_error|"
    r"authentication failed|invalid api key|not logged in|please login",
    re.IGNORECASE,
)
# What `codex exec resume` prints, on stderr, for a session it has no record of.
SESSION_GONE_TEXT: str = "no rollout found for thread id"


class CodexAgentRuntime(AgentRuntime):
    """Implements AgentRuntime on the `codex` CLI: one `codex exec --json` run per turn, its final
    answer held to the turn's schema by `--output-schema`, and the session resumed with
    `codex exec resume <id>`.

    The agent's tools are the board's, served over MCP at `mcp_url`, which codex signs in to with
    the turn's `board_token`. codex runs in its own sandbox (workspace-write, network on) and
    ignores the owner's config file; its effort goes to codex as `model_reasoning_effort`, and
    the agent's tool rules and permission mode are Claude's and do not apply."""

    def __init__(self, mcp_url: str, extra_args: Sequence[str] = ()) -> None:
        self._mcp_url = mcp_url
        self._extra_args: tuple[str, ...] = tuple(extra_args)

    async def query(self, query: AgentQuery) -> AsyncIterator[AgentActivity | AgentOutput]:
        who: str = f"{query.agent.actor.username} on ticket {query.ticket_id}"
        turn: CodexTurn = CodexTurn(MCP_SERVER)
        activities: list[AgentActivity] = []
        outcome = SubprocessTurnOutcome()
        async for activity in stream_subprocess_turn(
            who=who,
            command_name=CODEX_COMMAND,
            schema_body=self._strict(query.output_schema()),
            spawn=lambda schema: self._spawn(query, schema),
            stdin_payload=self._prompt(query),
            read_line=turn.read,
            activities=activities,
            outcome=outcome,
        ):
            yield activity
        if outcome.returncode != 0 or turn.failure is not None:
            raise self._error(
                who, query, turn.failure, outcome.stderr, outcome.returncode, activities
            )
        yield self._output(who, query, turn, activities)

    @staticmethod
    def _strict(schema: dict[str, object]) -> dict[str, object]:
        """The schema in the form the OpenAI API accepts: every property required and no others
        allowed, so a property the query makes optional may be null instead."""
        properties: dict[str, Any] = cast(dict[str, Any], schema["properties"])
        required: list[str] = cast(list[str], schema["required"])
        strict: dict[str, Any] = {
            name: prop if name in required else {**prop, "type": [prop["type"], "null"]}
            for name, prop in properties.items()
        }
        return {
            "type": "object",
            "properties": strict,
            "required": list(strict),
            "additionalProperties": False,
        }

    def _prompt(self, q: AgentQuery) -> str:
        """The turn's message. A new session opens by pointing to each skill's `SKILL.md` path in
        order; the work follows."""
        return skill_paths_prompt(q, SKILLS_DIR, mcp_url=self._mcp_url)

    async def _spawn(self, q: AgentQuery, schema: Path) -> asyncio.subprocess.Process:
        """codex in the agent's folder, in its own process group so a kill takes its commands
        with it. The prompt goes in on stdin: argv is visible to every process on the machine."""
        agent: Agent = q.agent
        # `resume` takes no --sandbox or -C: the sandbox is set by -c below, the folder is the cwd.
        resume: list[str] = ["resume", q.session_id] if q.session_id is not None else []
        argv: list[str] = [
            CODEX_COMMAND, "exec", *resume,
            "--json",
            "--ignore-user-config",
            "--skip-git-repo-check",
            "--output-schema", str(schema),
            "--model", agent.model,
            *self._config(agent),
            *self._extra_args,
            "-",
        ]  # fmt: skip
        return await asyncio.create_subprocess_exec(
            *argv,
            cwd=agent.cwd,
            env={
                **os.environ,
                **agent.env,
                BOARD_TOKEN_ENV: q.board_token,
            },
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=STDOUT_LINE_LIMIT,
            start_new_session=True,
        )

    def _config(self, agent: Agent) -> list[str]:
        """The `-c key=value` settings of every turn, values in TOML. Unattended, so nothing
        waits for an approval; the sandbox lets commands write in the agent's folder and reach
        the network, so `git` and `gh` work; the board token is kept from the agent's commands;
        and the board's MCP server must come up, or the turn fails, and its tools run without an
        approval, which nothing could give; the account's connectors, plugins and memories are
        off; and the agent's effort is the model's reasoning effort."""
        settings: list[str] = [
            f"model_reasoning_effort={json.dumps(agent.effort)}",
            'approval_policy="never"',
            'sandbox_mode="workspace-write"',
            "sandbox_workspace_write.network_access=true",
            f"shell_environment_policy.exclude={json.dumps([BOARD_TOKEN_ENV])}",
            f"mcp_servers.{MCP_SERVER}.url={json.dumps(self._mcp_url)}",
            f"mcp_servers.{MCP_SERVER}.bearer_token_env_var={json.dumps(BOARD_TOKEN_ENV)}",
            f"mcp_servers.{MCP_SERVER}.required=true",
            f'mcp_servers.{MCP_SERVER}.default_tools_approval_mode="approve"',
            *(f"features.{name}=false" for name in ACCOUNT_FEATURES),
        ]
        return [arg for setting in settings for arg in ("-c", setting)]

    @staticmethod
    def _error(
        who: str,
        q: AgentQuery,
        failure: str | None,
        stderr: str,
        returncode: int,
        activities: list[AgentActivity],
    ) -> AgentRunError:
        """The failure of a run that exited non-zero or reported `turn.failed`. codex gives an API
        error as a JSON string in the failure; a resume of a session it has no record of prints
        its error on stderr."""
        said: str = (
            (failure or "").strip() or stderr.strip() or f"codex exited with status {returncode}"
        )
        error: dict[str, Any] = CodexAgentRuntime._api_error(said)
        text: str = str(error.get("message") or "").strip() or said
        reason: str = text.splitlines()[0]
        code: str = str(error.get("code") or error.get("type") or "")
        status: Any = error.get("status")
        cli_error_text: str = str(error.get("message") or "").strip() or (failure or "").strip()
        if q.session_id is not None and SESSION_GONE_TEXT in f"{said} {stderr}":
            kind = TurnFailure.SESSION_LOST
        elif code in USAGE_LIMIT_CODES or USAGE_LIMIT_TEXT.search(said):
            kind = TurnFailure.USAGE_LIMIT
        elif code in AUTH_ERROR_CODES or status == 401 or AUTH_ERROR_TEXT.search(cli_error_text):
            kind = TurnFailure.AUTH_ERROR
        elif code in API_ERROR_CODES or (
            isinstance(status, int) and (status == 429 or status >= 500)
        ):
            kind = TurnFailure.API_ERROR
        else:
            kind = TurnFailure.AGENT_ERROR
        resets_at: str | None = (
            CodexAgentRuntime._resets_at(error) if kind is TurnFailure.USAGE_LIMIT else None
        )
        return AgentRunError(f"{who}: {reason}", kind, resets_at, 0.0, activities)

    @staticmethod
    def _api_error(said: str) -> dict[str, Any]:
        """The error object of a failure that is the API's JSON body, with its `status` beside
        it; empty when the failure is plain text."""
        try:
            body: Any = json.loads(said)
            error: Any = body["error"]
        except (ValueError, KeyError, TypeError):
            return {}
        return {**error, "status": body.get("status")} if isinstance(error, dict) else {}

    @staticmethod
    def _resets_at(error: dict[str, Any]) -> str | None:
        """When a usage limit lifts, if the API body says: `resets_at` (Unix seconds) or
        `resets_in_seconds`. codex's own message gives only a local time of day, which is no
        date, so then there is none."""
        at: datetime | None = None
        if isinstance(error.get("resets_at"), int | float):
            at = datetime.fromtimestamp(error["resets_at"], UTC)
        elif isinstance(error.get("resets_in_seconds"), int | float):
            at = datetime.now(UTC) + timedelta(seconds=error["resets_in_seconds"])
        return at.isoformat(timespec="seconds") if at else None

    @staticmethod
    def _output(
        who: str, q: AgentQuery, turn: CodexTurn, activities: list[AgentActivity]
    ) -> AgentOutput:
        """The last agent message as the turn's output. Cost is 0: codex reports usage, not
        dollars (issue #548)."""
        if turn.thread_id is None or turn.answer is None:
            raise AgentRunError(f"{who}: codex ended without an answer", activities=activities)
        try:
            data: Any = json.loads(turn.answer)
            if not isinstance(data, dict):
                raise InvalidAgentOutput(f"the answer is not a JSON object: {turn.answer[:200]}")
        except (ValueError, InvalidAgentOutput) as error:
            raise AgentRunError(f"{who}: {error}", activities=activities) from error
        return decode_agent_output(who, data, q, turn.thread_id, 0.0, activities, turn.usage)
