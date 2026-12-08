import json
from pathlib import Path

import httpx
import pytest

from taskmill_client.core.domain.actor import Actor, ActorKind, Role
from taskmill_client.core.domain.fleet import AgentProvider
from taskmill_client.core.domain.harness import (
    Agent,
    AgentActivity,
    AgentOutput,
    AgentQuery,
    AgentQueryStatus,
    AgentRunError,
)
from taskmill_client.core.domain.ticket import TicketStatus
from taskmill_client.infra.harness.scripted_agent_runtime import ScriptedAgentRuntime

MCP_URL: str = "http://board.test/mcp"
PR_URL: str = "https://github.com/example/repo/pull/7"


def _query(role: Role = Role.DEV, provider: AgentProvider = AgentProvider.CLAUDE) -> AgentQuery:
    actor = Actor(id=1, username="dev-1", display_name="dev-1", kind=ActorKind.AGENT, role=role)
    return AgentQuery(
        agent=Agent(actor=actor, role=role, cwd=Path("/unused"), provider=provider, model="m"),
        ticket_id=5,
        ticket_key="TH-5",
        ticket_status=TicketStatus.IN_PROGRESS,
        prompt="work",
        allowed=[AgentQueryStatus.COMPLETED, AgentQueryStatus.REQUEST_CHANGE],
        board_token="synthetic-board-token",
        opening_prompt="go",
    )


def _runtime(
    tmp_path: Path, scenario: dict[str, object] | None, calls: list[httpx.Request] | None = None
) -> ScriptedAgentRuntime:
    scenario_file: Path = tmp_path / "scenario.json"
    if scenario is not None:
        scenario_file.write_text(json.dumps(scenario))

    def handle(request: httpx.Request) -> httpx.Response:
        if calls is not None:
            calls.append(request)
        method: str = json.loads(request.content)["method"]
        if method == "tools/call":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 2, "result": {"content": []}})
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {}})

    return ScriptedAgentRuntime(
        MCP_URL, scenario_file, tmp_path / "turns.log", httpx.MockTransport(handle)
    )


async def _run(
    runtime: ScriptedAgentRuntime, query: AgentQuery
) -> list[AgentActivity | AgentOutput]:
    return [item async for item in runtime.query(query)]


async def test_should_finish_a_turn_with_the_default_scenario_when_there_is_no_file(
    tmp_path: Path,
) -> None:
    items = await _run(_runtime(tmp_path, None), _query())

    output = items[-1]
    assert isinstance(output, AgentOutput)
    assert output.status is AgentQueryStatus.COMPLETED
    assert output.total_cost == 0.0


async def test_should_answer_with_the_scenario_status_and_summary(tmp_path: Path) -> None:
    scenario: dict[str, object] = {"status": "request_change", "summary": "needs work"}

    items = await _run(_runtime(tmp_path, scenario), _query(Role.REVIEWER))

    output = items[-1]
    assert isinstance(output, AgentOutput)
    assert (output.status, output.summary) == (AgentQueryStatus.REQUEST_CHANGE, "needs work")


async def test_should_report_the_pr_with_set_pr_over_mcp_signed_in_with_the_turn_token(
    tmp_path: Path,
) -> None:
    calls: list[httpx.Request] = []

    await _run(_runtime(tmp_path, {"pr_url": PR_URL}, calls), _query())

    bodies = [json.loads(call.content) for call in calls]
    assert [body["method"] for body in bodies] == [
        "initialize",
        "notifications/initialized",
        "tools/call",
    ]
    assert bodies[-1]["params"] == {
        "name": "set_pr",
        "arguments": {"key": "TH-5", "pr_url": PR_URL},
    }
    assert {call.headers["Authorization"] for call in calls} == {"Bearer synthetic-board-token"}


async def test_should_not_call_the_board_for_a_role_that_sets_no_pr(tmp_path: Path) -> None:
    calls: list[httpx.Request] = []

    await _run(_runtime(tmp_path, {"pr_url": PR_URL}, calls), _query(Role.QA))

    assert calls == []


async def test_should_fail_the_turn_when_the_scenario_has_an_error(tmp_path: Path) -> None:
    with pytest.raises(AgentRunError, match="boom"):
        await _run(_runtime(tmp_path, {"error": "boom"}), _query())


async def test_should_fail_the_turn_when_the_board_refuses_set_pr(tmp_path: Path) -> None:
    scenario_file = tmp_path / "scenario.json"
    scenario_file.write_text(json.dumps({"pr_url": PR_URL}))
    refusal = httpx.Response(
        200, json={"jsonrpc": "2.0", "id": 2, "result": {"isError": True, "content": []}}
    )
    runtime = ScriptedAgentRuntime(
        MCP_URL,
        scenario_file,
        tmp_path / "turns.log",
        httpx.MockTransport(lambda request: refusal),
    )

    with pytest.raises(AgentRunError, match="set_pr refused"):
        await _run(runtime, _query())


async def test_should_log_one_line_per_turn_without_the_token(tmp_path: Path) -> None:
    runtime = _runtime(tmp_path, None)

    await _run(runtime, _query(provider=AgentProvider.CODEX))

    text: str = (tmp_path / "turns.log").read_text()
    line = json.loads(text)
    assert (line["provider"], line["agent"], line["ticket"]) == ("codex", "dev-1", "TH-5")
    assert "synthetic-board-token" not in text
