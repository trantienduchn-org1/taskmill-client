import asyncio
import logging
from collections.abc import AsyncIterator
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from taskmill_client.core.domain.actor import Actor, ActorKind, Role
from taskmill_client.core.domain.errors import (
    ConflictError,
    InvalidInputError,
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
    ClientAction,
    ClientGate,
    CompleteTurnOutcome,
    CompleteTurnResult,
    DaemonWorkRequest,
    TicketPrState,
    TurnBundle,
    TurnContract,
    TurnFailure,
    TurnResult,
)
from taskmill_client.core.domain.ticket import TicketStatus
from taskmill_client.core.port.pull_request_gateway import (
    MergeOptions,
    PrCheck,
    PullRequestRef,
    PullRequestSnapshot,
)
from taskmill_client.core.service.harness.post_turn_merge import PostTurnGateRunner
from taskmill_client.core.service.harness.turn_executor import TurnExecutor
from taskmill_client.pkg.activity_redactor import ActivityLevel
from taskmill_client.pkg.client_protocol import UpgradeRequiredError

PR_URL = "https://github.com/org/repo/pull/7"
PR_REF = PullRequestRef(owner="org", repo="repo", number=7, url=PR_URL)


class _CompletedRuntime:
    async def query(self, _query: AgentQuery) -> AsyncIterator[AgentActivity | AgentOutput]:
        yield AgentOutput(
            session_id="sess-1",
            total_cost=0.25,
            status=AgentQueryStatus.COMPLETED,
            summary="ship it",
            activities=[],
        )


def _agent(tmp_path: Path) -> Agent:
    return Agent(
        actor=Actor(
            id=1, username="lead", display_name="Lead", kind=ActorKind.AGENT, role="squad_lead"
        ),
        role=Role.SQUAD_LEAD,
        cwd=tmp_path,
        provider=AgentProvider.CLAUDE,
        model="claude-sonnet-4-6",
    )


def _turn(*, with_merge: bool = True) -> TurnBundle:
    actions = (ClientAction.MERGE_PR,) if with_merge else ()
    gates = (ClientGate.PR_GREEN,) if with_merge else ()
    return TurnBundle(
        request_id=10,
        ticket_id=42,
        ticket_key="TH-69",
        ticket_status=TicketStatus.IN_REVIEW,
        prompt="verify and merge",
        allowed_outputs=[AgentQueryStatus.COMPLETED],
        session_id="sess-1",
        turn_time_limit_min=5,
        contract=TurnContract(client_gates=gates, client_actions=actions),
    )


def _gateway() -> AsyncMock:
    snapshot = PullRequestSnapshot(
        ref=PR_REF,
        state="OPEN",
        title="fix: guard merge",
        mergeable="MERGEABLE",
        head_oid="deadbeef",
        reviews=(),
        checks=(PrCheck(name="ci", status="COMPLETED", conclusion="SUCCESS"),),
    )
    gw = AsyncMock()
    gw.fetch_pr = AsyncMock(return_value=snapshot)
    gw.merge = AsyncMock()
    return gw


def _make_executor(
    tmp_path: Path,
    control_plane: AsyncMock,
    gateway: AsyncMock | None,
    *,
    retry_delays: tuple[float, ...] = (0.0, 0.0, 0.0),
) -> TurnExecutor:
    agent = _agent(tmp_path)
    env = MagicMock()
    env.personal_mode = False
    env.for_turn = AsyncMock(return_value=agent)
    env.board_token = AsyncMock(return_value="tok")
    env.env_for_role = AsyncMock(return_value={"GH_TOKEN": "tok"})
    env.logins = AsyncMock(return_value=[])
    env.require_skills = MagicMock()
    gates = PostTurnGateRunner(control_plane, gateway, env, MergeOptions(), tmp_path)
    return TurnExecutor(
        agent=agent,
        control_plane=control_plane,
        runtime=_CompletedRuntime(),
        environment=env,
        post_turn_gates=gates,
        activity_level=ActivityLevel.FULL,
        complete_turn_retry_delays=retry_delays,
    )


def _control_plane(requests: list[DaemonWorkRequest] | None = None) -> AsyncMock:
    cp = AsyncMock()
    cp.get_ticket_pr_state = AsyncMock(
        return_value=TicketPrState(pr_url=PR_URL, auto_merge_permitted=True)
    )
    cp.list_requests = AsyncMock(
        return_value=requests if requests is not None else [DaemonWorkRequest(id=10, ticket_id=42)]
    )
    cp.complete_turn = AsyncMock(
        return_value=CompleteTurnResult(outcome=CompleteTurnOutcome.APPLIED)
    )
    cp.record_activity = AsyncMock()
    return cp


@pytest.mark.parametrize(
    "requests_response",
    [
        [DaemonWorkRequest(id=10, ticket_id=42, stop_requested_by="owner")],
        [],
    ],
)
async def test_execute_should_abort_merge_with_stopped_when_request_stopped_or_missing(
    tmp_path: Path,
    requests_response: list[DaemonWorkRequest],
) -> None:
    # Setup
    cp = _control_plane(requests=requests_response)
    gw = _gateway()
    executor = _make_executor(tmp_path, cp, gw)

    # Execute & Assert
    with pytest.raises(AgentRunError, match="Turn stopped before PR merge") as exc_info:
        await executor.execute(
            DaemonWorkRequest(id=10, ticket_id=42),
            _turn(with_merge=True),
            opening_prompt="hi",
            nudge=None,
            give_up_if_refused=False,
            turn_steps=[],
        )

    assert exc_info.value.kind is TurnFailure.STOPPED
    assert exc_info.value.cost == pytest.approx(0.25)
    gw.merge.assert_not_awaited()
    cp.complete_turn.assert_not_awaited()


@pytest.mark.parametrize(
    "list_error",
    [
        TransientControlPlaneError("connection reset"),
        TransientControlPlaneError("HTTP 503: unavailable"),
    ],
)
async def test_execute_should_abort_merge_with_api_error_when_list_requests_fails_transiently(
    tmp_path: Path,
    list_error: Exception,
) -> None:
    # Setup
    cp = _control_plane()
    cp.list_requests = AsyncMock(side_effect=list_error)
    gw = _gateway()
    executor = _make_executor(tmp_path, cp, gw)

    # Execute & Assert
    with pytest.raises(AgentRunError, match="before PR merge") as exc_info:
        await executor.execute(
            DaemonWorkRequest(id=10, ticket_id=42),
            _turn(with_merge=True),
            opening_prompt="hi",
            nudge=None,
            give_up_if_refused=False,
            turn_steps=[],
        )

    assert exc_info.value.kind is TurnFailure.API_ERROR
    assert exc_info.value.cost == pytest.approx(0.25)
    gw.merge.assert_not_awaited()
    cp.complete_turn.assert_not_awaited()


@pytest.mark.parametrize(
    "transient_error",
    [
        TransientControlPlaneError("connection refused"),
        TransientControlPlaneError("HTTP 502: bad gateway"),
        TransientControlPlaneError("HTTP 429: rate limited"),
        TimeoutError("socket timeout"),
        ConnectionError("broken pipe"),
    ],
)
async def test_execute_should_retry_complete_turn_on_transient_errors_without_remerging(
    tmp_path: Path,
    transient_error: Exception,
) -> None:
    # Setup
    cp = _control_plane()
    cp.complete_turn = AsyncMock(
        side_effect=[transient_error, CompleteTurnResult(outcome=CompleteTurnOutcome.APPLIED)]
    )
    gw = _gateway()
    executor = _make_executor(tmp_path, cp, gw, retry_delays=(0.0, 0.0, 0.0))

    # Execute
    result = await executor.execute(
        DaemonWorkRequest(id=10, ticket_id=42),
        _turn(with_merge=True),
        opening_prompt="hi",
        nudge=None,
        give_up_if_refused=False,
        turn_steps=[],
    )

    # Assert
    assert result.outcome is CompleteTurnOutcome.APPLIED
    assert cp.complete_turn.await_count == 2
    gw.merge.assert_awaited_once()


@pytest.mark.parametrize(
    "non_transient_error",
    [
        TypeError("bug"),
        RuntimeError("boom"),
        ConflictError("stale"),
        UnauthorizedError("bad token"),
        UpgradeRequiredError("upgrade"),
        InvalidInputError("bad request"),
    ],
)
async def test_execute_should_not_retry_complete_turn_on_non_transient_errors(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    non_transient_error: Exception,
) -> None:
    # Setup
    cp = _control_plane()
    cp.complete_turn = AsyncMock(side_effect=non_transient_error)
    gw = _gateway()
    executor = _make_executor(tmp_path, cp, gw, retry_delays=(0.0, 0.0, 0.0))

    # Execute & Assert
    with caplog.at_level(logging.ERROR), pytest.raises(type(non_transient_error)):
        await executor.execute(
            DaemonWorkRequest(id=10, ticket_id=42),
            _turn(with_merge=True),
            opening_prompt="hi",
            nudge=None,
            give_up_if_refused=False,
            turn_steps=[],
        )

    assert cp.complete_turn.await_count == 1
    gw.merge.assert_awaited_once()
    assert executor.completed_request(10) is False
    assert not any("while cancelling" in r.getMessage() for r in caplog.records)


async def test_execute_should_raise_cancelled_when_post_merge_complete_turn_fails_on_cancel(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Setup
    entered = asyncio.Event()
    release = asyncio.Event()

    async def slow_failing_complete(_request_id: int, _result: TurnResult) -> CompleteTurnResult:
        entered.set()
        await release.wait()
        raise RuntimeError("boom")

    cp = _control_plane()
    cp.complete_turn = AsyncMock(side_effect=slow_failing_complete)
    gw = _gateway()
    executor = _make_executor(tmp_path, cp, gw)

    # Execute
    task = asyncio.create_task(
        executor.execute(
            DaemonWorkRequest(id=10, ticket_id=42),
            _turn(with_merge=True),
            opening_prompt="hi",
            nudge=None,
            give_up_if_refused=False,
            turn_steps=[],
        )
    )
    await entered.wait()
    task.cancel()
    await asyncio.sleep(0)
    assert not task.done()
    release.set()

    # Assert
    with caplog.at_level(logging.ERROR), pytest.raises(asyncio.CancelledError):
        await task
    error_records = [
        r
        for r in caplog.records
        if r.levelno == logging.ERROR and "post-merge complete_turn failed" in r.getMessage()
    ]
    assert len(error_records) == 1
    message = error_records[0].getMessage()
    assert "post-merge complete_turn failed" in message
    assert "10" in message
    assert "TH-69" in message
    assert "while cancelling" in message
    assert error_records[0].exc_info is not None
    assert isinstance(error_records[0].exc_info[1], RuntimeError)
    assert str(error_records[0].exc_info[1]) == "boom"
    assert executor.completed_request(10) is False
    gw.merge.assert_awaited_once()


async def test_execute_should_shield_complete_turn_cancellation_when_merged(
    tmp_path: Path,
) -> None:
    # Setup
    entered = asyncio.Event()
    release = asyncio.Event()
    finished = False

    async def slow_complete(_request_id: int, _result: TurnResult) -> CompleteTurnResult:
        nonlocal finished
        entered.set()
        await release.wait()
        finished = True
        return CompleteTurnResult(outcome=CompleteTurnOutcome.APPLIED)

    cp = _control_plane()
    cp.complete_turn = AsyncMock(side_effect=slow_complete)
    gw = _gateway()
    executor = _make_executor(tmp_path, cp, gw)

    # Execute
    task = asyncio.create_task(
        executor.execute(
            DaemonWorkRequest(id=10, ticket_id=42),
            _turn(with_merge=True),
            opening_prompt="hi",
            nudge=None,
            give_up_if_refused=False,
            turn_steps=[],
        )
    )
    await entered.wait()
    task.cancel()
    await asyncio.sleep(0)
    assert not task.done()
    release.set()

    # Assert
    with pytest.raises(asyncio.CancelledError):
        await task
    assert finished is True
    assert executor.completed_request(10) is True


async def test_execute_should_not_shield_complete_turn_cancellation_when_not_merged(
    tmp_path: Path,
) -> None:
    # Setup
    entered = asyncio.Event()
    complete_cancelled = False

    async def slow_complete(_request_id: int, _result: TurnResult) -> CompleteTurnResult:
        nonlocal complete_cancelled
        entered.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            complete_cancelled = True
            raise
        return CompleteTurnResult(outcome=CompleteTurnOutcome.APPLIED)

    cp = _control_plane()
    cp.complete_turn = AsyncMock(side_effect=slow_complete)
    executor = _make_executor(tmp_path, cp, None)

    # Execute
    task = asyncio.create_task(
        executor.execute(
            DaemonWorkRequest(id=10, ticket_id=42),
            _turn(with_merge=False),
            opening_prompt="hi",
            nudge=None,
            give_up_if_refused=False,
            turn_steps=[],
        )
    )
    await entered.wait()
    task.cancel()

    # Assert
    with pytest.raises(asyncio.CancelledError):
        await task
    assert complete_cancelled is True
    assert executor.completed_request(10) is False


@pytest.mark.parametrize(
    ("outcome", "expected_level"),
    [
        (CompleteTurnOutcome.DISCARDED, logging.ERROR),
        (CompleteTurnOutcome.ALREADY_APPLIED, logging.WARNING),
    ],
)
async def test_execute_should_log_post_merge_discarded_and_already_applied_outcomes(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    outcome: CompleteTurnOutcome,
    expected_level: int,
) -> None:
    # Setup
    cp = _control_plane()
    cp.complete_turn = AsyncMock(return_value=CompleteTurnResult(outcome=outcome))
    gw = _gateway()
    executor = _make_executor(tmp_path, cp, gw)

    # Execute
    with caplog.at_level(logging.WARNING):
        result = await executor.execute(
            DaemonWorkRequest(id=10, ticket_id=42),
            _turn(with_merge=True),
            opening_prompt="hi",
            nudge=None,
            give_up_if_refused=False,
            turn_steps=[],
        )

    # Assert
    assert result.outcome is outcome
    matching = [r for r in caplog.records if r.levelno == expected_level]
    assert len(matching) == 1
    message = matching[0].getMessage()
    assert "TH-69" in message
    assert "10" in message
    assert PR_REF.label in message
