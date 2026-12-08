from collections.abc import AsyncIterator
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

from taskmill_client.core.domain.actor import Actor, ActorKind, Role
from taskmill_client.core.domain.fleet import AgentProvider
from taskmill_client.core.domain.harness import (
    Agent,
    AgentActivity,
    AgentOutput,
    AgentQuery,
    AgentQueryStatus,
    CompleteTurnOutcome,
    CompleteTurnResult,
    DaemonWorkRequest,
    TurnBundle,
    TurnResult,
)
from taskmill_client.core.domain.ticket import TicketStatus
from taskmill_client.core.service.harness.agent_worker import AgentWorker
from taskmill_client.core.service.harness.usage_pause import UsagePause


class _StubRuntime:
    async def query(self, query: AgentQuery) -> AsyncIterator[AgentActivity | AgentOutput]:
        yield AgentOutput(
            session_id="sess-1",
            total_cost=0.1,
            status=AgentQueryStatus.ASK,
            summary="asking ghost",
            activities=[],
            ask_to="ghost",
            question="hello?",
        )


def _make_worker(
    tmp_path: Path, control_plane: AsyncMock
) -> tuple[AgentWorker, DaemonWorkRequest, TurnBundle]:
    agent = Agent(
        actor=Actor(id=1, username="dev", display_name="Dev", kind=ActorKind.AGENT, role="dev"),
        role=Role.DEV,
        cwd=tmp_path,
        provider=AgentProvider.CLAUDE,
        model="claude-sonnet-4-6",
    )
    runtime = _StubRuntime()
    environment = MagicMock()
    environment.for_turn = AsyncMock(return_value=agent)
    environment.board_token = AsyncMock(return_value="tok")
    environment.require_skills = MagicMock()
    worker = AgentWorker(
        agent=agent,
        control_plane=control_plane,
        runtime=runtime,
        environment=environment,
        usage_pause=UsagePause(),
        opening_prompt="hello",
    )
    request = DaemonWorkRequest(id=10, ticket_id=42)
    turn = TurnBundle(
        request_id=10,
        ticket_id=42,
        ticket_key="TM-42",
        ticket_status=TicketStatus.IN_PROGRESS,
        prompt="do work",
        allowed_outputs=[AgentQueryStatus.COMPLETED, AgentQueryStatus.ASK],
        session_id="sess-1",
        turn_time_limit_min=30,
    )
    return worker, request, turn


async def test_ask_refused_sets_give_up_if_refused_on_second_strike(
    tmp_path: Path,
) -> None:
    completed_results: list[TurnResult] = []

    async def complete_turn(request_id: int, result: TurnResult) -> CompleteTurnResult:
        completed_results.append(result)
        return CompleteTurnResult(
            outcome=CompleteTurnOutcome.ASK_REFUSED, refused_reason="unknown teammate"
        )

    control_plane = AsyncMock()
    control_plane.complete_turn = AsyncMock(side_effect=complete_turn)
    control_plane.list_requests = AsyncMock(return_value=[DaemonWorkRequest(id=10, ticket_id=42)])
    control_plane.fail_turn = AsyncMock()

    worker, request, turn = _make_worker(tmp_path, control_plane)

    await worker._serve(request, turn)
    assert len(completed_results) == 1
    assert completed_results[0].give_up_if_refused is False
    control_plane.fail_turn.assert_not_awaited()

    await worker._serve(request, turn)
    assert len(completed_results) == 2
    assert completed_results[1].give_up_if_refused is True
    control_plane.fail_turn.assert_not_awaited()
