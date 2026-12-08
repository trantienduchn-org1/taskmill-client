import asyncio
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from taskmill_client.core.domain.actor import Actor, ActorKind, Role
from taskmill_client.core.domain.errors import (
    ConflictError,
    NotFoundError,
    TransientControlPlaneError,
)
from taskmill_client.core.domain.fleet import AgentProvider
from taskmill_client.core.domain.harness import (
    Agent,
    AgentActivity,
    AgentOutput,
    AgentQuery,
    AgentQueryStatus,
    AgentRunError,
    ClientAction,
    ClientGate,
    CompleteTurnOutcome,
    CompleteTurnResult,
    DaemonWorkRequest,
    StartTurnOutcome,
    StartTurnResult,
    TicketPrState,
    TurnBundle,
    TurnContract,
    TurnFailure,
)
from taskmill_client.core.domain.ticket import TicketStatus
from taskmill_client.core.port.pull_request_gateway import (
    MergeOptions,
    PrCheck,
    PullRequestRef,
    PullRequestSnapshot,
)
from taskmill_client.core.service.harness.agent_worker import AgentWorker
from taskmill_client.core.service.harness.post_turn_merge import PostTurnGateRunner
from taskmill_client.core.service.harness.turn_executor import TurnExecutor
from taskmill_client.core.service.harness.turn_heartbeat import TurnLeaseLostError
from taskmill_client.core.service.harness.usage_pause import UsagePause
from taskmill_client.pkg.activity_redactor import ActivityLevel

PR_URL = "https://github.com/org/repo/pull/7"
PR_REF = PullRequestRef(owner="org", repo="repo", number=7, url=PR_URL)


class _ScriptedRuntime:
    def __init__(
        self,
        handler: Callable[[AgentQuery], AsyncIterator[AgentActivity | AgentOutput]],
    ) -> None:
        self._handler = handler

    def query(self, query: AgentQuery) -> AsyncIterator[AgentActivity | AgentOutput]:
        return self._handler(query)


def _agent(tmp_path: Path, role: Role = Role.DEV) -> Agent:
    return Agent(
        actor=Actor(
            id=1, username="dev", display_name="Dev", kind=ActorKind.AGENT, role=role.value
        ),
        role=role,
        cwd=tmp_path,
        provider=AgentProvider.CLAUDE,
        model="claude-sonnet-4-6",
    )


def _turn(
    *, contract: TurnContract | None = None, request_id: int = 10, ticket_id: int = 42
) -> TurnBundle:
    return TurnBundle(
        request_id=request_id,
        ticket_id=ticket_id,
        ticket_key="TH-189",
        ticket_status=TicketStatus.IN_PROGRESS,
        prompt="do work",
        allowed_outputs=[AgentQueryStatus.COMPLETED],
        session_id="sess-1",
        turn_time_limit_min=5,
        contract=contract or TurnContract(),
    )


def _output() -> AgentOutput:
    return AgentOutput(
        session_id="sess-1",
        total_cost=0.1,
        status=AgentQueryStatus.COMPLETED,
        summary="done",
        activities=[],
    )


def _environment(agent: Agent) -> MagicMock:
    env = MagicMock()
    env.personal_mode = False
    env.for_turn = AsyncMock(return_value=agent)
    env.board_token = AsyncMock(return_value="tok")
    env.env_for_role = AsyncMock(return_value={"GH_TOKEN": "tok"})
    env.logins = AsyncMock(return_value=[])
    env.require_skills = MagicMock()
    return env


def _control_plane(request_id: int = 10) -> AsyncMock:
    cp = AsyncMock()
    cp.list_requests = AsyncMock(return_value=[DaemonWorkRequest(id=request_id, ticket_id=42)])
    cp.complete_turn = AsyncMock(
        return_value=CompleteTurnResult(outcome=CompleteTurnOutcome.APPLIED)
    )
    cp.fail_turn = AsyncMock()
    cp.record_activity = AsyncMock()
    cp.heartbeat_turn = AsyncMock()
    cp.get_ticket_pr_state = AsyncMock(
        return_value=TicketPrState(pr_url=PR_URL, auto_merge_permitted=True)
    )
    return cp


def _make_executor(
    tmp_path: Path,
    runtime: _ScriptedRuntime,
    control_plane: AsyncMock,
    *,
    role: Role = Role.DEV,
    gateway: AsyncMock | None = None,
    heartbeat_interval_seconds: float = 0.02,
) -> TurnExecutor:
    agent = _agent(tmp_path, role=role)
    env = _environment(agent)
    gates = PostTurnGateRunner(control_plane, gateway, env, MergeOptions(), tmp_path)
    return TurnExecutor(
        agent=agent,
        control_plane=control_plane,
        runtime=runtime,
        environment=env,
        post_turn_gates=gates,
        activity_level=ActivityLevel.OFF,
        complete_turn_retry_delays=(0.0,),
        heartbeat_interval_seconds=heartbeat_interval_seconds,
    )


async def _run_execute(
    executor: TurnExecutor,
    request_id: int,
    *,
    turn: TurnBundle | None = None,
) -> CompleteTurnResult:
    return await executor.execute(
        DaemonWorkRequest(id=request_id, ticket_id=42),
        turn or _turn(request_id=request_id),
        opening_prompt="hi",
        nudge=None,
        give_up_if_refused=False,
        turn_steps=[],
    )


async def test_execute_should_send_periodic_heartbeats_and_stop_after_completion(
    tmp_path: Path,
) -> None:
    # Setup
    heartbeats: list[int] = []

    async def record_hb(request_id: int) -> None:
        heartbeats.append(request_id)

    async def slow_runtime(_query: AgentQuery) -> AsyncIterator[AgentActivity | AgentOutput]:
        await asyncio.sleep(0.07)
        yield _output()

    cp = _control_plane(request_id=10)
    cp.heartbeat_turn = AsyncMock(side_effect=record_hb)
    executor = _make_executor(
        tmp_path, _ScriptedRuntime(slow_runtime), cp, heartbeat_interval_seconds=0.02
    )

    # Execute
    result = await _run_execute(executor, 10)
    count_at_exit = len(heartbeats)
    await asyncio.sleep(0.05)

    # Assert
    assert result.outcome is CompleteTurnOutcome.APPLIED
    assert count_at_exit >= 2
    assert all(req_id == 10 for req_id in heartbeats)
    assert len(heartbeats) == count_at_exit


async def test_execute_should_stop_heartbeat_cleanly_when_runtime_raises_agent_run_error(
    tmp_path: Path,
) -> None:
    # Setup
    heartbeats: list[int] = []

    async def record_hb(request_id: int) -> None:
        heartbeats.append(request_id)

    async def failing_runtime(_query: AgentQuery) -> AsyncIterator[AgentActivity | AgentOutput]:
        await asyncio.sleep(0.03)
        raise AgentRunError("boom", kind=TurnFailure.AGENT_ERROR)
        yield _output()  # pragma: no cover

    cp = _control_plane(request_id=11)
    cp.heartbeat_turn = AsyncMock(side_effect=record_hb)
    executor = _make_executor(
        tmp_path, _ScriptedRuntime(failing_runtime), cp, heartbeat_interval_seconds=0.015
    )

    # Execute & Assert
    with pytest.raises(AgentRunError, match="boom"):
        await _run_execute(executor, 11)
    count_at_exit = len(heartbeats)
    await asyncio.sleep(0.05)

    assert count_at_exit >= 1
    assert len(heartbeats) == count_at_exit


async def test_execute_should_stop_heartbeat_and_propagate_cancelled_error(
    tmp_path: Path,
) -> None:
    # Setup
    heartbeats: list[int] = []
    started = asyncio.Event()

    async def record_hb(request_id: int) -> None:
        heartbeats.append(request_id)

    async def blocking_runtime(_query: AgentQuery) -> AsyncIterator[AgentActivity | AgentOutput]:
        started.set()
        await asyncio.Future()
        yield _output()  # pragma: no cover

    cp = _control_plane(request_id=12)
    cp.heartbeat_turn = AsyncMock(side_effect=record_hb)
    executor = _make_executor(
        tmp_path, _ScriptedRuntime(blocking_runtime), cp, heartbeat_interval_seconds=0.015
    )

    # Execute
    task = asyncio.create_task(_run_execute(executor, 12))
    await asyncio.wait_for(started.wait(), timeout=2.0)
    await asyncio.sleep(0.03)
    task.cancel()

    # Assert
    with pytest.raises(asyncio.CancelledError):
        await task
    count_at_exit = len(heartbeats)
    await asyncio.sleep(0.05)

    assert count_at_exit >= 1
    assert len(heartbeats) == count_at_exit


async def test_execute_should_cancel_runtime_and_raise_lease_lost_on_mid_turn_409(
    tmp_path: Path,
) -> None:
    # Setup
    runtime_cancelled = False
    hb_calls = 0

    async def fencing_hb(_request_id: int) -> None:
        nonlocal hb_calls
        hb_calls += 1
        if hb_calls == 2:
            raise ConflictError("not held")

    async def blocking_runtime(_query: AgentQuery) -> AsyncIterator[AgentActivity | AgentOutput]:
        nonlocal runtime_cancelled
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            runtime_cancelled = True
            raise
        yield _output()  # pragma: no cover

    cp = _control_plane(request_id=13)
    cp.heartbeat_turn = AsyncMock(side_effect=fencing_hb)
    executor = _make_executor(
        tmp_path, _ScriptedRuntime(blocking_runtime), cp, heartbeat_interval_seconds=0.015
    )

    # Execute & Assert
    with pytest.raises(TurnLeaseLostError):
        await asyncio.wait_for(_run_execute(executor, 13), timeout=2.0)
    assert runtime_cancelled is True
    assert hb_calls == 2
    cp.complete_turn.assert_not_awaited()


async def test_execute_should_block_merge_and_complete_turn_when_409_arrives_during_post_turn_gate(
    tmp_path: Path,
) -> None:
    # Setup
    gate_entered = asyncio.Event()
    fenced = asyncio.Event()
    hb_calls = 0

    async def fencing_hb(_request_id: int) -> None:
        nonlocal hb_calls
        hb_calls += 1
        if hb_calls == 1:
            return
        await gate_entered.wait()
        fenced.set()
        raise ConflictError("lease expired")

    async def quick_runtime(_query: AgentQuery) -> AsyncIterator[AgentActivity | AgentOutput]:
        yield _output()

    async def slow_fetch_pr(*_args: object, **_kwargs: object) -> PullRequestSnapshot:
        gate_entered.set()
        await asyncio.wait_for(fenced.wait(), timeout=2.0)
        # Let heartbeat task propagate ConflictError and set lease_lost.
        await asyncio.sleep(0.01)
        return PullRequestSnapshot(
            ref=PR_REF,
            state="OPEN",
            title="feat: heartbeat",
            mergeable="MERGEABLE",
            head_oid="deadbeef",
            reviews=(),
            checks=(PrCheck(name="ci", status="COMPLETED", conclusion="SUCCESS"),),
        )

    cp = _control_plane(request_id=14)
    cp.heartbeat_turn = AsyncMock(side_effect=fencing_hb)
    gw = AsyncMock()
    gw.fetch_pr = AsyncMock(side_effect=slow_fetch_pr)
    gw.merge = AsyncMock()

    executor = _make_executor(
        tmp_path,
        _ScriptedRuntime(quick_runtime),
        cp,
        role=Role.SQUAD_LEAD,
        gateway=gw,
        heartbeat_interval_seconds=0.01,
    )
    merge_turn = _turn(
        request_id=14,
        contract=TurnContract(
            client_gates=(ClientGate.PR_GREEN,),
            client_actions=(ClientAction.MERGE_PR,),
        ),
    )

    # Execute & Assert
    with pytest.raises(TurnLeaseLostError):
        await asyncio.wait_for(_run_execute(executor, 14, turn=merge_turn), timeout=2.0)
    gw.merge.assert_not_awaited()
    cp.complete_turn.assert_not_awaited()


async def test_agent_worker_should_abort_cleanly_on_409_and_stay_healthy_for_next_request(
    tmp_path: Path,
) -> None:
    # Setup
    req1 = DaemonWorkRequest(id=20, ticket_id=42)
    req2 = DaemonWorkRequest(id=21, ticket_id=43)
    turn1 = _turn(request_id=20, ticket_id=42)
    turn2 = _turn(request_id=21, ticket_id=43)

    async def runtime_handler(query: AgentQuery) -> AsyncIterator[AgentActivity | AgentOutput]:
        if query.ticket_id == 42:
            await asyncio.Future()
        yield _output()

    async def heartbeat_side_effect(request_id: int) -> None:
        if request_id == 20:
            raise ConflictError("fenced")

    cp = _control_plane(request_id=20)
    cp.start_turn = AsyncMock(
        side_effect=[
            StartTurnResult(outcome=StartTurnOutcome.STARTED, turn=turn1),
            StartTurnResult(outcome=StartTurnOutcome.STARTED, turn=turn2),
        ]
    )
    cp.heartbeat_turn = AsyncMock(side_effect=heartbeat_side_effect)

    agent = _agent(tmp_path)
    worker = AgentWorker(
        agent=agent,
        control_plane=cp,
        runtime=_ScriptedRuntime(runtime_handler),
        environment=_environment(agent),
        usage_pause=UsagePause(),
        opening_prompt="hi",
        heartbeat_interval_seconds=0.01,
    )

    # Execute
    await asyncio.wait_for(worker._run_locked(req1, []), timeout=2.0)

    # Assert: first request aborted cleanly without fail_turn, complete_turn, or strikes
    cp.fail_turn.assert_not_awaited()
    cp.complete_turn.assert_not_awaited()
    assert worker._tracker.strikes_for(req1.id) == 0

    # Execute: subsequent request succeeds cleanly
    await asyncio.wait_for(worker._run_locked(req2, []), timeout=2.0)

    # Assert
    cp.fail_turn.assert_not_awaited()
    cp.complete_turn.assert_awaited_once()
    assert cp.complete_turn.await_args is not None
    assert cp.complete_turn.await_args.args[0] == req2.id


@pytest.mark.parametrize(
    "first_error",
    [TransientControlPlaneError("503"), RuntimeError("unexpected glitch")],
)
async def test_execute_should_retry_heartbeat_after_transient_error_without_aborting(
    tmp_path: Path,
    first_error: Exception,
) -> None:
    # Setup
    hb_calls = 0

    async def flaky_hb(_request_id: int) -> None:
        nonlocal hb_calls
        hb_calls += 1
        if hb_calls == 1:
            raise first_error

    async def slow_runtime(_query: AgentQuery) -> AsyncIterator[AgentActivity | AgentOutput]:
        await asyncio.sleep(0.06)
        yield _output()

    cp = _control_plane(request_id=15)
    cp.heartbeat_turn = AsyncMock(side_effect=flaky_hb)
    executor = _make_executor(
        tmp_path, _ScriptedRuntime(slow_runtime), cp, heartbeat_interval_seconds=0.015
    )

    # Execute
    result = await _run_execute(executor, 15)

    # Assert
    assert result.outcome is CompleteTurnOutcome.APPLIED
    assert hb_calls >= 2
    cp.complete_turn.assert_awaited_once()


async def test_execute_should_stop_heartbeat_gracefully_on_404_without_aborting_turn(
    tmp_path: Path,
) -> None:
    # Setup
    hb_calls = 0

    async def missing_endpoint(_request_id: int) -> None:
        nonlocal hb_calls
        hb_calls += 1
        raise NotFoundError("404")

    async def slow_runtime(_query: AgentQuery) -> AsyncIterator[AgentActivity | AgentOutput]:
        await asyncio.sleep(0.07)
        yield _output()

    cp = _control_plane(request_id=16)
    cp.heartbeat_turn = AsyncMock(side_effect=missing_endpoint)
    executor = _make_executor(
        tmp_path, _ScriptedRuntime(slow_runtime), cp, heartbeat_interval_seconds=0.015
    )

    # Execute
    result = await _run_execute(executor, 16)

    # Assert
    assert result.outcome is CompleteTurnOutcome.APPLIED
    assert hb_calls == 1
    cp.complete_turn.assert_awaited_once()
