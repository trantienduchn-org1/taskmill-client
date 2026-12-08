import asyncio
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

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
    CompleteTurnOutcome,
    CompleteTurnResult,
    DaemonWorkRequest,
    TurnBundle,
    TurnFailure,
    TurnResult,
)
from taskmill_client.core.domain.ticket import TicketStatus
from taskmill_client.core.port.pull_request_gateway import MergeOptions
from taskmill_client.core.service.harness.post_turn_merge import PostTurnGateRunner
from taskmill_client.core.service.harness.turn_executor import TurnExecutor
from taskmill_client.pkg.activity_redactor import (
    SENSITIVE_PLACEHOLDER,
    UNCORRELATED_RESULT_PLACEHOLDER,
    ActivityLevel,
)


class _ScriptedRuntime:
    def __init__(
        self,
        handler: Callable[[AgentQuery], AsyncIterator[AgentActivity | AgentOutput]],
    ) -> None:
        self._handler = handler
        self.seen_queries: list[AgentQuery] = []

    async def query(self, query: AgentQuery) -> AsyncIterator[AgentActivity | AgentOutput]:
        self.seen_queries.append(query)
        async for item in self._handler(query):
            yield item


def _agent(tmp_path: Path) -> Agent:
    return Agent(
        actor=Actor(id=1, username="dev", display_name="Dev", kind=ActorKind.AGENT, role="dev"),
        role=Role.DEV,
        cwd=tmp_path,
        provider=AgentProvider.CLAUDE,
        model="claude-sonnet-4-6",
    )


def _turn(session_id: str | None = "sess-1", minutes: int = 5) -> TurnBundle:
    return TurnBundle(
        request_id=10,
        ticket_id=42,
        ticket_key="TM-42",
        ticket_status=TicketStatus.IN_PROGRESS,
        prompt="do work",
        allowed_outputs=[AgentQueryStatus.COMPLETED],
        session_id=session_id,
        turn_time_limit_min=minutes,
    )


def _make_executor(
    tmp_path: Path,
    runtime: _ScriptedRuntime,
    control_plane: AsyncMock,
    *,
    post_turn_gates: PostTurnGateRunner | None = None,
    personal_mode: bool = False,
) -> TurnExecutor:
    agent = _agent(tmp_path)
    env = MagicMock()
    env.for_turn = AsyncMock(return_value=agent)
    env.board_token = AsyncMock(return_value="tok")
    env.require_skills = MagicMock()
    env.personal_mode = personal_mode
    gates = post_turn_gates or PostTurnGateRunner(
        control_plane, None, env, MergeOptions(), tmp_path
    )
    return TurnExecutor(
        agent=agent,
        control_plane=control_plane,
        runtime=runtime,
        environment=env,
        post_turn_gates=gates,
        activity_level=ActivityLevel.FULL,
    )


async def test_session_lost_retries_fresh_and_accumulates_cost_and_activities(
    tmp_path: Path,
) -> None:
    step1 = AgentActivity("thought", "attempt 1")
    step2 = AgentActivity("thought", "attempt 2")

    async def handler(query: AgentQuery) -> AsyncIterator[AgentActivity | AgentOutput]:
        if query.session_id == "sess-old":
            yield step1
            raise AgentRunError(
                "expired", kind=TurnFailure.SESSION_LOST, cost=0.25, activities=[step1]
            )
        yield step2
        yield AgentOutput(
            session_id="sess-new",
            total_cost=0.5,
            status=AgentQueryStatus.COMPLETED,
            summary="done",
            activities=[step2],
        )

    completed: list[TurnResult] = []

    async def complete_turn(_request_id: int, result: TurnResult) -> CompleteTurnResult:
        completed.append(result)
        return CompleteTurnResult(outcome=CompleteTurnOutcome.APPLIED)

    cp = AsyncMock()
    cp.complete_turn = AsyncMock(side_effect=complete_turn)
    cp.list_requests = AsyncMock(return_value=[DaemonWorkRequest(id=10, ticket_id=42)])
    cp.record_activity = AsyncMock()

    runtime = _ScriptedRuntime(handler)
    executor = _make_executor(tmp_path, runtime, cp)
    turn_steps: list[AgentActivity] = []

    res = await executor.execute(
        DaemonWorkRequest(id=10, ticket_id=42),
        _turn(session_id="sess-old"),
        opening_prompt="hi",
        nudge="nudge text",
        give_up_if_refused=False,
        turn_steps=turn_steps,
    )

    assert res.outcome is CompleteTurnOutcome.APPLIED
    assert [q.session_id for q in runtime.seen_queries] == ["sess-old", None]
    assert "nudge text" in runtime.seen_queries[0].prompt
    assert len(completed) == 1
    assert completed[0].total_cost_usd == pytest.approx(0.75)
    assert len(completed[0].activities) == 2
    assert turn_steps == [step1, step2]


async def test_session_lost_retry_failure_returns_immutable_error_with_clear_session(
    tmp_path: Path,
) -> None:
    step1 = AgentActivity("thought", "attempt 1")
    step2 = AgentActivity("thought", "attempt 2")

    async def handler(query: AgentQuery) -> AsyncIterator[AgentActivity | AgentOutput]:
        if query.session_id == "sess-old":
            raise AgentRunError(
                "expired", kind=TurnFailure.SESSION_LOST, cost=0.2, activities=[step1]
            )
        raise AgentRunError(
            "still broken", kind=TurnFailure.API_ERROR, cost=0.3, activities=[step2]
        )
        yield  # pragma: no cover

    cp = AsyncMock()
    cp.list_requests = AsyncMock(return_value=[DaemonWorkRequest(id=10, ticket_id=42)])
    executor = _make_executor(tmp_path, _ScriptedRuntime(handler), cp)

    with pytest.raises(AgentRunError, match="still broken") as exc_info:
        await executor.execute(
            DaemonWorkRequest(id=10, ticket_id=42),
            _turn(session_id="sess-old"),
            opening_prompt="hi",
            nudge=None,
            give_up_if_refused=False,
            turn_steps=[],
        )

    err = exc_info.value
    assert err.kind is TurnFailure.API_ERROR
    assert err.cost == pytest.approx(0.5)
    assert err.activities == (step1, step2)
    assert err.clear_session is True
    with pytest.raises(AttributeError):
        err.cost = 99.0  # type: ignore[misc]


async def test_notify_stop_check_stops_turn_mid_flight(tmp_path: Path) -> None:
    started = asyncio.Event()
    step = AgentActivity("thought", "working")

    async def handler(_query: AgentQuery) -> AsyncIterator[AgentActivity | AgentOutput]:
        yield step
        started.set()
        await asyncio.Future()

    cp = AsyncMock()
    cp.list_requests = AsyncMock(
        return_value=[DaemonWorkRequest(id=10, ticket_id=42, stop_requested_by="owner")]
    )
    cp.record_activity = AsyncMock()

    executor = _make_executor(tmp_path, _ScriptedRuntime(handler), cp)
    task = asyncio.create_task(
        executor.execute(
            DaemonWorkRequest(id=10, ticket_id=42),
            _turn(),
            opening_prompt="hi",
            nudge=None,
            give_up_if_refused=False,
            turn_steps=[],
        )
    )
    await started.wait()
    executor.notify_stop_check()

    with pytest.raises(AgentRunError, match="Turn stopped") as exc_info:
        await task

    assert exc_info.value.kind is TurnFailure.STOPPED
    assert exc_info.value.activities == (step,)


async def test_notify_stop_check_before_attempt_is_not_swallowed(tmp_path: Path) -> None:
    async def handler(_query: AgentQuery) -> AsyncIterator[AgentActivity | AgentOutput]:
        if False:
            yield AgentActivity("thought", "never")
        await asyncio.Future()

    cp = AsyncMock()
    cp.list_requests = AsyncMock(
        return_value=[DaemonWorkRequest(id=10, ticket_id=42, stop_requested_by="owner")]
    )
    cp.record_activity = AsyncMock()

    executor = _make_executor(tmp_path, _ScriptedRuntime(handler), cp)
    executor.notify_stop_check()

    with pytest.raises(AgentRunError, match="Turn stopped") as exc_info:
        await asyncio.wait_for(
            executor.execute(
                DaemonWorkRequest(id=10, ticket_id=42),
                _turn(),
                opening_prompt="hi",
                nudge=None,
                give_up_if_refused=False,
                turn_steps=[],
            ),
            timeout=2.0,
        )

    assert exc_info.value.kind is TurnFailure.STOPPED


async def test_execute_should_pass_tool_call_id_in_live_stream_and_outgoing_redaction(
    tmp_path: Path,
) -> None:
    # Setup
    steps = [
        AgentActivity("tool_use", 'Bash {"command": "true"}', tool_call_id="c1"),
        AgentActivity("tool_use", 'Read {"file_path": ".env"}', tool_call_id="c2"),
        AgentActivity("tool_result", "ENV_SECRET=synthetic_val", tool_call_id="c2"),
        AgentActivity("tool_use", 'Read {"file_path": "src/ok.py"}', tool_call_id="c3"),
        AgentActivity("tool_result", "safe content", tool_call_id="c3"),
        AgentActivity("tool_result", "no id content", tool_call_id=None),
    ]

    async def handler(_query: AgentQuery) -> AsyncIterator[AgentActivity | AgentOutput]:
        for step in steps:
            yield step
        yield AgentOutput(
            session_id="sess-1",
            total_cost=0.1,
            status=AgentQueryStatus.COMPLETED,
            summary="done",
            activities=steps,
        )

    live_recorded: list[AgentActivity] = []
    completed: list[TurnResult] = []

    async def record_activity(_request_id: int, _step_idx: int, activity: AgentActivity) -> None:
        live_recorded.append(activity)

    async def complete_turn(_request_id: int, result: TurnResult) -> CompleteTurnResult:
        completed.append(result)
        return CompleteTurnResult(outcome=CompleteTurnOutcome.APPLIED)

    cp = AsyncMock()
    cp.record_activity = AsyncMock(side_effect=record_activity)
    cp.complete_turn = AsyncMock(side_effect=complete_turn)
    cp.list_requests = AsyncMock(return_value=[DaemonWorkRequest(id=10, ticket_id=42)])
    executor = _make_executor(tmp_path, _ScriptedRuntime(handler), cp)

    # Execute
    await executor.execute(
        DaemonWorkRequest(id=10, ticket_id=42),
        _turn(),
        opening_prompt="hi",
        nudge=None,
        give_up_if_refused=False,
        turn_steps=[],
    )

    # Assert
    expected_results = [SENSITIVE_PLACEHOLDER, "safe content", UNCORRELATED_RESULT_PLACEHOLDER]
    live_results = [a.content for a in live_recorded if a.type == "tool_result"]
    final_results = [a.content for a in completed[0].activities if a.type == "tool_result"]
    assert live_results == expected_results
    assert final_results == expected_results


@pytest.mark.parametrize("personal_mode", [False, True])
async def test_turn_executor_should_propagate_personal_mode_from_environment(
    tmp_path: Path, personal_mode: bool
) -> None:
    async def handler(_query: AgentQuery) -> AsyncIterator[AgentActivity | AgentOutput]:
        yield AgentOutput(
            session_id="sess-1",
            total_cost=0.1,
            status=AgentQueryStatus.COMPLETED,
            summary="done",
            activities=[],
        )

    runtime = _ScriptedRuntime(handler)
    cp = AsyncMock()
    cp.complete_turn = AsyncMock(
        return_value=CompleteTurnResult(outcome=CompleteTurnOutcome.APPLIED)
    )
    cp.list_requests = AsyncMock(return_value=[DaemonWorkRequest(id=10, ticket_id=42)])
    executor = _make_executor(tmp_path, runtime, cp, personal_mode=personal_mode)

    await executor.execute(
        DaemonWorkRequest(id=10, ticket_id=42),
        _turn(),
        opening_prompt="hi",
        nudge=None,
        give_up_if_refused=False,
        turn_steps=[],
    )

    assert len(runtime.seen_queries) == 1
    assert runtime.seen_queries[0].personal_mode is personal_mode
