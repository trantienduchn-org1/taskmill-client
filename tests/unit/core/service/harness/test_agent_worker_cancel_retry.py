import asyncio
import logging
from collections.abc import AsyncIterator, Sequence
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from taskmill_client.core.domain.actor import Actor, ActorKind, Role
from taskmill_client.core.domain.errors import (
    ConflictError,
    NotFoundError,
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
    DaemonWorkRequest,
    StartTurnOutcome,
    StartTurnResult,
    TurnBundle,
    TurnFailure,
    TurnFailureReport,
)
from taskmill_client.core.domain.ticket import TicketStatus
from taskmill_client.core.service.harness.agent_worker import (
    DEFAULT_CANCEL_FAIL_TURN_TIMEOUT_SECONDS,
    AgentWorker,
)
from taskmill_client.core.service.harness.usage_pause import UsagePause

ZERO_DELAYS: tuple[float, ...] = (0.0, 0.0, 0.0, 0.0)


class _BlockingRuntime:
    def __init__(self, started: asyncio.Event) -> None:
        self._started = started

    async def query(self, _query: AgentQuery) -> AsyncIterator[AgentActivity | AgentOutput]:
        self._started.set()
        await asyncio.Future()
        yield AgentActivity("text", "")  # pragma: no cover


def _make_worker(
    tmp_path: Path,
    control_plane: AsyncMock,
    turn_started: asyncio.Event,
    *,
    retry_delays: Sequence[float] = ZERO_DELAYS,
    cancel_timeout: float = DEFAULT_CANCEL_FAIL_TURN_TIMEOUT_SECONDS,
) -> AgentWorker:
    agent = Agent(
        actor=Actor(id=1, username="dev", display_name="Dev", kind=ActorKind.AGENT, role="dev"),
        role=Role.DEV,
        cwd=tmp_path,
        provider=AgentProvider.CLAUDE,
        model="claude-sonnet-4-6",
    )
    env = MagicMock()
    env.personal_mode = False
    env.for_turn = AsyncMock(return_value=agent)
    env.board_token = AsyncMock(return_value="tok")
    env.require_skills = MagicMock()
    return AgentWorker(
        agent=agent,
        control_plane=control_plane,
        runtime=_BlockingRuntime(turn_started),
        environment=env,
        usage_pause=UsagePause(),
        opening_prompt="hello",
        end_of_turn_retry_delays=retry_delays,
        cancel_fail_turn_timeout_seconds=cancel_timeout,
    )


def _control_plane(fail_turn: AsyncMock) -> AsyncMock:
    request = DaemonWorkRequest(id=10, ticket_id=42)
    turn = TurnBundle(
        request_id=10,
        ticket_id=42,
        ticket_key="TH-122",
        ticket_status=TicketStatus.IN_PROGRESS,
        prompt="implement retry",
        allowed_outputs=[AgentQueryStatus.COMPLETED],
        session_id="sess-1",
        turn_time_limit_min=5,
    )
    cp = AsyncMock()
    cp.list_requests = AsyncMock(return_value=[request])
    cp.start_turn = AsyncMock(
        return_value=StartTurnResult(outcome=StartTurnOutcome.STARTED, turn=turn)
    )
    cp.fail_turn = fail_turn
    return cp


async def test_stop_should_shield_cancel_fail_turn_retries_across_repeated_cancels(
    tmp_path: Path,
) -> None:
    # Guard under test: repeated-cancel-safe `while not inner.done()` shield loop in
    # `AgentWorker._shield_cancel_fail_turn`.
    # Setup
    turn_started = asyncio.Event()
    retry_in_flight = asyncio.Event()
    release_retry = asyncio.Event()
    retry_cancelled = False
    reports: list[TurnFailureReport] = []
    attempts = 0

    async def flaky_fail_turn(_request_id: int, report: TurnFailureReport) -> None:
        nonlocal attempts, retry_cancelled
        attempts += 1
        reports.append(report)
        if attempts == 1:
            raise TransientControlPlaneError("HTTP 503")
        if attempts == 2:
            raise TimeoutError("socket timeout")
        if attempts == 3:
            retry_in_flight.set()
            try:
                await release_retry.wait()
            except asyncio.CancelledError:
                retry_cancelled = True
                raise
            raise ConnectionError("connection reset")

    cp = _control_plane(AsyncMock(side_effect=flaky_fail_turn))
    worker = _make_worker(tmp_path, cp, turn_started)

    # Execute
    await worker.start()
    await asyncio.wait_for(turn_started.wait(), timeout=2.0)
    stop_task = asyncio.create_task(worker.stop())
    await asyncio.wait_for(retry_in_flight.wait(), timeout=2.0)
    assert worker._task is not None
    worker._task.cancel()
    await asyncio.sleep(0)
    assert not stop_task.done()
    assert retry_cancelled is False
    release_retry.set()
    await asyncio.wait_for(stop_task, timeout=2.0)

    # Assert
    assert cp.fail_turn.await_count == 4
    assert all(report.kind is TurnFailure.INTERRUPTED for report in reports)


@pytest.mark.parametrize(
    "non_transient_error",
    [NotFoundError("missing"), ConflictError("stale"), UnauthorizedError("bad token")],
)
async def test_stop_should_not_retry_cancel_fail_turn_when_non_transient_4xx_error_occurs(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    non_transient_error: Exception,
) -> None:
    # Setup
    turn_started = asyncio.Event()
    cp = _control_plane(AsyncMock(side_effect=non_transient_error))
    worker = _make_worker(tmp_path, cp, turn_started)

    # Execute
    with caplog.at_level(logging.ERROR):
        await worker.start()
        await asyncio.wait_for(turn_started.wait(), timeout=2.0)
        await asyncio.wait_for(worker.stop(), timeout=2.0)

    # Assert
    assert cp.fail_turn.await_count == 1
    assert any("cancel fail_turn failed" in r.getMessage() for r in caplog.records)


async def test_stop_should_bound_cancel_fail_turn_by_deadline_when_server_hangs(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Setup
    turn_started = asyncio.Event()

    async def hanging_fail_turn(_request_id: int, _report: TurnFailureReport) -> None:
        await asyncio.Future()

    cp = _control_plane(AsyncMock(side_effect=hanging_fail_turn))
    worker = _make_worker(tmp_path, cp, turn_started, cancel_timeout=0.05)

    # Execute
    with caplog.at_level(logging.ERROR):
        await worker.start()
        await asyncio.wait_for(turn_started.wait(), timeout=2.0)
        await asyncio.wait_for(worker.stop(), timeout=1.0)

    # Assert
    assert cp.fail_turn.await_count == 1
    assert any("cancel fail_turn failed" in r.getMessage() for r in caplog.records)
