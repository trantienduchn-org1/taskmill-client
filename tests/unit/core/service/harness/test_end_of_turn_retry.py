import asyncio
import logging
from collections.abc import AsyncIterator, Sequence
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from taskmill_client.core.domain.actor import Actor, ActorKind, Role
from taskmill_client.core.domain.errors import (
    ConflictError,
    InvalidInputError,
    NotFoundError,
    RuleViolationError,
    TransientControlPlaneError,
    UnauthorizedError,
)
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
    StartTurnOutcome,
    StartTurnResult,
    TurnBundle,
    TurnFailure,
)
from taskmill_client.core.domain.ticket import TicketStatus
from taskmill_client.core.port.agent_runtime import AgentRuntime
from taskmill_client.core.port.pull_request_gateway import MergeOptions
from taskmill_client.core.service.harness.agent_worker import (
    DEFAULT_CANCEL_FAIL_TURN_TIMEOUT_SECONDS,
    AgentWorker,
)
from taskmill_client.core.service.harness.control_plane_retry import (
    DEFAULT_END_OF_TURN_RETRY_DELAYS,
)
from taskmill_client.core.service.harness.post_turn_merge import PostTurnGateRunner
from taskmill_client.core.service.harness.turn_executor import TurnExecutor
from taskmill_client.core.service.harness.turn_failure_policy import (
    RECHECK_SECONDS,
    FailureAction,
)
from taskmill_client.core.service.harness.usage_pause import UsagePause
from taskmill_client.pkg.activity_redactor import ActivityLevel
from taskmill_client.pkg.client_protocol import UpgradeRequiredError

ZERO_DELAYS: tuple[float, ...] = (0.0, 0.0, 0.0, 0.0)


class _CompletedRuntime:
    async def query(self, _query: AgentQuery) -> AsyncIterator[AgentActivity | AgentOutput]:
        yield AgentOutput(
            session_id="sess-1",
            total_cost=0.1,
            status=AgentQueryStatus.COMPLETED,
            summary="done",
            activities=[],
        )


class _FailingRuntime:
    def __init__(self, error: AgentRunError) -> None:
        self._error = error

    async def query(self, _query: AgentQuery) -> AsyncIterator[AgentActivity | AgentOutput]:
        raise self._error
        yield AgentActivity("text", "")  # pragma: no cover


def _agent(tmp_path: Path) -> Agent:
    return Agent(
        actor=Actor(id=1, username="dev", display_name="Dev", kind=ActorKind.AGENT, role="dev"),
        role=Role.DEV,
        cwd=tmp_path,
        provider=AgentProvider.CLAUDE,
        model="claude-sonnet-4-6",
    )


def _environment(agent: Agent) -> MagicMock:
    env = MagicMock()
    env.personal_mode = False
    env.for_turn = AsyncMock(return_value=agent)
    env.board_token = AsyncMock(return_value="tok")
    env.require_skills = MagicMock()
    return env


def _request() -> DaemonWorkRequest:
    return DaemonWorkRequest(id=10, ticket_id=42)


def _turn() -> TurnBundle:
    return TurnBundle(
        request_id=10,
        ticket_id=42,
        ticket_key="TH-122",
        ticket_status=TicketStatus.IN_PROGRESS,
        prompt="implement retry",
        allowed_outputs=[AgentQueryStatus.COMPLETED],
        session_id="sess-1",
        turn_time_limit_min=5,
    )


def _make_executor(
    tmp_path: Path,
    control_plane: AsyncMock,
    *,
    retry_delays: Sequence[float] | None = None,
) -> TurnExecutor:
    agent = _agent(tmp_path)
    env = _environment(agent)
    gates = PostTurnGateRunner(control_plane, None, env, MergeOptions(), tmp_path)
    if retry_delays is None:
        return TurnExecutor(
            agent=agent,
            control_plane=control_plane,
            runtime=_CompletedRuntime(),
            environment=env,
            post_turn_gates=gates,
            activity_level=ActivityLevel.FULL,
        )
    return TurnExecutor(
        agent=agent,
        control_plane=control_plane,
        runtime=_CompletedRuntime(),
        environment=env,
        post_turn_gates=gates,
        activity_level=ActivityLevel.FULL,
        complete_turn_retry_delays=retry_delays,
    )


def _make_worker(
    tmp_path: Path,
    control_plane: AsyncMock,
    *,
    runtime: AgentRuntime | None = None,
    retry_delays: Sequence[float] = DEFAULT_END_OF_TURN_RETRY_DELAYS,
    cancel_timeout: float = DEFAULT_CANCEL_FAIL_TURN_TIMEOUT_SECONDS,
) -> AgentWorker:
    agent = _agent(tmp_path)
    return AgentWorker(
        agent=agent,
        control_plane=control_plane,
        runtime=runtime or _CompletedRuntime(),
        environment=_environment(agent),
        usage_pause=UsagePause(),
        opening_prompt="hello",
        end_of_turn_retry_delays=retry_delays,
        cancel_fail_turn_timeout_seconds=cancel_timeout,
    )


async def _execute_turn(executor: TurnExecutor) -> CompleteTurnResult:
    return await executor.execute(
        _request(),
        _turn(),
        opening_prompt="hi",
        nudge=None,
        give_up_if_refused=False,
        turn_steps=[],
    )


async def test_complete_turn_should_use_default_15s_schedule_and_recover_on_attempt_5(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Setup
    recorded_sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        recorded_sleeps.append(delay)

    monkeypatch.setattr(
        "taskmill_client.core.service.harness.control_plane_retry.asyncio.sleep", fake_sleep
    )
    cp = AsyncMock()
    cp.complete_turn = AsyncMock(
        side_effect=[
            TransientControlPlaneError("HTTP 503"),
            TimeoutError("read timed out"),
            ConnectionError("connection reset"),
            TransientControlPlaneError("HTTP 502"),
            CompleteTurnResult(outcome=CompleteTurnOutcome.APPLIED),
        ]
    )
    executor = _make_executor(tmp_path, cp)

    # Execute
    result = await _execute_turn(executor)

    # Assert
    assert DEFAULT_END_OF_TURN_RETRY_DELAYS == (1.0, 2.0, 4.0, 8.0)
    assert executor._complete_turn_retry_delays == (1.0, 2.0, 4.0, 8.0)
    assert result.outcome is CompleteTurnOutcome.APPLIED
    assert cp.complete_turn.await_count == 5
    assert recorded_sleeps == [1.0, 2.0, 4.0, 8.0]


async def test_complete_turn_should_raise_final_transient_error_when_all_5_attempts_fail(
    tmp_path: Path,
) -> None:
    # Setup
    final_error = ConnectionError("still down")
    cp = AsyncMock()
    cp.complete_turn = AsyncMock(
        side_effect=[
            TransientControlPlaneError("HTTP 503"),
            TimeoutError("timeout"),
            ConnectionError("reset"),
            TransientControlPlaneError("HTTP 502"),
            final_error,
        ]
    )
    executor = _make_executor(tmp_path, cp, retry_delays=ZERO_DELAYS)

    # Execute & Assert
    with pytest.raises(ConnectionError, match="still down") as exc_info:
        await _execute_turn(executor)

    assert exc_info.value is final_error
    assert cp.complete_turn.await_count == 5


@pytest.mark.parametrize(
    "non_transient_error",
    [
        NotFoundError("missing"),
        ConflictError("stale"),
        InvalidInputError("bad payload"),
        RuleViolationError("forbidden"),
        UnauthorizedError("bad token"),
        UpgradeRequiredError("upgrade"),
        TypeError("bug"),
        RuntimeError("boom"),
    ],
)
async def test_complete_turn_should_not_retry_when_non_transient_error_occurs(
    tmp_path: Path,
    non_transient_error: Exception,
) -> None:
    # Setup
    cp = AsyncMock()
    cp.complete_turn = AsyncMock(side_effect=non_transient_error)
    executor = _make_executor(tmp_path, cp, retry_delays=ZERO_DELAYS)

    # Execute & Assert
    with pytest.raises(type(non_transient_error)):
        await _execute_turn(executor)

    assert cp.complete_turn.await_count == 1


def test_agent_worker_should_default_to_15s_schedule_and_forward_injected_delays(
    tmp_path: Path,
) -> None:
    # Setup & Execute
    cp = AsyncMock()
    agent = _agent(tmp_path)
    default_worker = AgentWorker(
        agent=agent,
        control_plane=cp,
        runtime=_CompletedRuntime(),
        environment=_environment(agent),
        usage_pause=UsagePause(),
        opening_prompt="hello",
    )
    custom_worker = _make_worker(tmp_path, cp, retry_delays=(0.0, 0.25))

    # Assert
    assert default_worker._end_of_turn_retry_delays == (1.0, 2.0, 4.0, 8.0)
    assert default_worker._executor._complete_turn_retry_delays == (1.0, 2.0, 4.0, 8.0)
    assert default_worker._cancel_fail_turn_timeout_seconds == 20.0
    assert custom_worker._end_of_turn_retry_delays == (0.0, 0.25)
    assert custom_worker._executor._complete_turn_retry_delays == (0.0, 0.25)


async def test_report_failure_should_retry_fail_turn_and_recover_on_attempt_5(
    tmp_path: Path,
) -> None:
    # Setup
    cp = AsyncMock()
    cp.fail_turn = AsyncMock(
        side_effect=[
            TransientControlPlaneError("HTTP 503"),
            TimeoutError("timeout"),
            ConnectionError("reset"),
            TransientControlPlaneError("HTTP 502"),
            None,
        ]
    )
    worker = _make_worker(tmp_path, cp, retry_delays=ZERO_DELAYS)

    # Execute
    await worker._report_failure(
        _request(),
        AgentRunError("api failed", kind=TurnFailure.API_ERROR),
        FailureAction(retry_delay=10.0),
    )

    # Assert
    assert cp.fail_turn.await_count == 5


async def test_report_failure_should_raise_final_transient_error_when_retries_exhausted(
    tmp_path: Path,
) -> None:
    # Setup
    final_error = TransientControlPlaneError("still 503")
    cp = AsyncMock()
    cp.fail_turn = AsyncMock(
        side_effect=[
            TransientControlPlaneError("503"),
            TimeoutError("timeout"),
            ConnectionError("reset"),
            TransientControlPlaneError("502"),
            final_error,
        ]
    )
    worker = _make_worker(tmp_path, cp, retry_delays=ZERO_DELAYS)

    # Execute & Assert
    with pytest.raises(TransientControlPlaneError, match="still 503") as exc_info:
        await worker._report_failure(
            _request(),
            AgentRunError("api failed", kind=TurnFailure.API_ERROR),
            FailureAction(retry_delay=10.0),
        )

    assert exc_info.value is final_error
    assert cp.fail_turn.await_count == 5


async def test_listen_should_log_and_recheck_without_double_strike_when_fail_turn_exhausted(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Setup
    monkeypatch.setattr(
        "taskmill_client.core.service.harness.agent_worker.BACKOFF_SECONDS", (300.0,)
    )
    request = _request()
    second_poll = asyncio.Event()
    poll_count = 0

    async def list_requests() -> list[DaemonWorkRequest]:
        nonlocal poll_count
        poll_count += 1
        if poll_count >= 2:
            second_poll.set()
        return [request]

    cp = AsyncMock()
    cp.list_requests = AsyncMock(side_effect=list_requests)
    cp.start_turn = AsyncMock(
        return_value=StartTurnResult(outcome=StartTurnOutcome.STARTED, turn=_turn())
    )
    cp.fail_turn = AsyncMock(side_effect=TransientControlPlaneError("server restarting"))
    worker = _make_worker(
        tmp_path,
        cp,
        runtime=_FailingRuntime(AgentRunError("boom", kind=TurnFailure.API_ERROR)),
        retry_delays=ZERO_DELAYS,
    )

    # Execute
    with caplog.at_level(logging.ERROR):
        await worker.start()
        try:
            await asyncio.wait_for(second_poll.wait(), timeout=2.0)
        finally:
            await worker.stop()

    # Assert
    assert cp.fail_turn.await_count == 5
    assert worker._tracker.strikes_for(request.id) == 1
    retry_at = worker._tracker.state_of(request.id).retry_at
    assert retry_at is not None
    assert 0.0 < retry_at - asyncio.get_running_loop().time() <= RECHECK_SECONDS
    assert [call.args[1].kind for call in cp.fail_turn.await_args_list] == [
        TurnFailure.API_ERROR
    ] * 5
    assert any("couldn't report the failure" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize(
    "non_transient_error",
    [
        NotFoundError("missing"),
        ConflictError("stale"),
        InvalidInputError("bad payload"),
        RuleViolationError("forbidden"),
        UnauthorizedError("bad token"),
    ],
)
async def test_report_failure_should_not_retry_when_non_transient_4xx_error_occurs(
    tmp_path: Path,
    non_transient_error: Exception,
) -> None:
    # Setup
    cp = AsyncMock()
    cp.fail_turn = AsyncMock(side_effect=non_transient_error)
    worker = _make_worker(tmp_path, cp, retry_delays=ZERO_DELAYS)

    # Execute & Assert
    with pytest.raises(type(non_transient_error)):
        await worker._report_failure(
            _request(),
            AgentRunError("api failed", kind=TurnFailure.API_ERROR),
            FailureAction(retry_delay=10.0),
        )

    assert cp.fail_turn.await_count == 1
