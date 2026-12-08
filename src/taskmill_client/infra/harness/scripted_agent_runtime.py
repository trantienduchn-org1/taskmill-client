import asyncio
import json
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from taskmill_client.core.domain.actor import Role
from taskmill_client.core.domain.harness import (
    AgentActivity,
    AgentOutput,
    AgentQuery,
    AgentRunError,
    TurnFailure,
)
from taskmill_client.core.port.agent_runtime import AgentRuntime

MCP_TIMEOUT_SECONDS: float = 30.0
MCP_PROTOCOL_VERSION: str = "2025-06-18"


@dataclass(frozen=True)
class Scenario:
    """What a scripted turn does; every key of the scenario file is optional. A set `error` fails
    the turn instead of answering. A set `pr_url` is reported with the board's `set_pr` tool, as a
    developer agent does before it completes a task."""

    status: str = "completed"
    summary: str = "scripted runtime: turn finished"
    delay_seconds: float = 0.0
    error: str | None = None
    pr_url: str | None = None

    @classmethod
    def load(cls, path: Path) -> "Scenario":
        """The scenario in `path`, or the default one when there is no such file."""
        if not path.is_file():
            return cls()
        data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
        return cls(
            status=str(data.get("status", cls.status)),
            summary=str(data.get("summary", cls.summary)),
            delay_seconds=float(data.get("delay_seconds", cls.delay_seconds)),
            error=data.get("error"),
            pr_url=data.get("pr_url"),
        )


class ScriptedAgentRuntime(AgentRuntime):
    """Implements AgentRuntime for QA with no AI behind it: each turn plays the scenario file, read
    anew every turn, and ends the way a real agent's does, calling the board's tools over MCP
    with the turn's `board_token`. One JSON line per turn, with the agent, ticket and model but
    never a token, goes to `log_file`."""

    def __init__(
        self,
        mcp_url: str,
        scenario_file: Path,
        log_file: Path,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._mcp_url = mcp_url
        self._transport = transport
        self._scenario_file = scenario_file
        self._log_file = log_file

    async def query(self, query: AgentQuery) -> AsyncIterator[AgentActivity | AgentOutput]:
        who: str = f"{query.agent.actor.username} on ticket {query.ticket_id}"
        scenario: Scenario = Scenario.load(self._scenario_file)
        self._log(query, scenario)
        await asyncio.sleep(scenario.delay_seconds)
        if scenario.error is not None:
            raise AgentRunError(f"{who}: {scenario.error}", TurnFailure.AGENT_ERROR)
        activities: list[AgentActivity] = []
        if scenario.pr_url is not None and query.agent.role is Role.DEV:
            await self._set_pr(who, query, scenario.pr_url)
            activities.append(AgentActivity("tool_use", f"set_pr {scenario.pr_url}"))
            yield activities[-1]
        activities.append(AgentActivity("text", scenario.summary))
        yield activities[-1]
        answer: dict[str, object] = {"status": scenario.status, "summary": scenario.summary}
        session_id: str = query.session_id or str(uuid.uuid4())
        try:
            yield AgentOutput.decode(answer, query, session_id, 0.0, activities)
        except ValueError as error:
            raise AgentRunError(f"{who}: {error}", activities=activities) from error

    def _log(self, query: AgentQuery, scenario: Scenario) -> None:
        line: dict[str, object] = {
            "runtime": "scripted",
            "provider": query.agent.provider.value,
            "agent": query.agent.actor.username,
            "role": query.agent.role.value,
            "model": query.agent.model,
            "ticket": query.ticket_key,
            "resume": query.session_id is not None,
            "status": scenario.status,
        }
        self._log_file.parent.mkdir(parents=True, exist_ok=True)
        with self._log_file.open("a", encoding="utf-8") as log:
            log.write(json.dumps(line) + "\n")

    async def _set_pr(self, who: str, query: AgentQuery, pr_url: str) -> None:
        headers: dict[str, str] = {
            "Authorization": f"Bearer {query.board_token}",
            "Accept": "application/json, text/event-stream",
        }
        client_info: dict[str, str] = {"name": "scripted-runtime", "version": "0"}
        async with httpx.AsyncClient(
            timeout=MCP_TIMEOUT_SECONDS, transport=self._transport
        ) as http:

            async def rpc(method: str, params: dict[str, Any], request_id: int | None) -> str:
                body: dict[str, Any] = {"jsonrpc": "2.0", "method": method, "params": params}
                if request_id is not None:
                    body["id"] = request_id
                response = await http.post(self._mcp_url, json=body, headers=headers)
                response.raise_for_status()
                session: str | None = response.headers.get("Mcp-Session-Id")
                if session:
                    headers["Mcp-Session-Id"] = session
                return response.text

            try:
                await rpc(
                    "initialize",
                    {
                        "protocolVersion": MCP_PROTOCOL_VERSION,
                        "capabilities": {},
                        "clientInfo": client_info,
                    },
                    1,
                )
                await rpc("notifications/initialized", {}, None)
                reply: str = await rpc(
                    "tools/call",
                    {
                        "name": "set_pr",
                        "arguments": {"key": query.ticket_key, "pr_url": pr_url},
                    },
                    2,
                )
            except httpx.HTTPError as error:
                raise AgentRunError(f"{who}: board unreachable: {error}") from error
        if _tool_failed(reply):
            raise AgentRunError(f"{who}: set_pr refused: {reply[:200]}")


def _tool_failed(reply: str) -> bool:
    """Whether an MCP reply, plain JSON or an event stream, is an error or a failed tool call."""
    data_lines: list[str] = [
        line.removeprefix("data:").strip()
        for line in reply.splitlines()
        if line.startswith("data:")
    ]
    try:
        message: Any = json.loads(data_lines[-1] if data_lines else reply)
    except ValueError:
        return True
    result: Any = message.get("result") if isinstance(message, dict) else None
    return not isinstance(result, dict) or bool(result.get("isError"))
