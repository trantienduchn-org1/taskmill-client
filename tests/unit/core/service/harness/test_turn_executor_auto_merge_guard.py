import asyncio
import logging
from collections.abc import AsyncIterator
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from taskmill_client.core.domain.actor import Actor, ActorKind, Role
from taskmill_client.core.domain.errors import TransientControlPlaneError, UnauthorizedError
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

PR_URL = "https://github.com/org/repo/pull/7"
PR_REF = PullRequestRef(owner="org", repo="repo", number=7, url=PR_URL)
_TURN_EXECUTOR_LOGGER = "taskmill_client.core.service.harness.turn_executor"


class _CompletedRuntime:
    def __init__(self, activities: list[AgentActivity] | None = None) -> None:
        self._activities = activities or []

    async def query(self, _query: AgentQuery) -> AsyncIterator[AgentActivity | AgentOutput]:
        yield AgentOutput(
            session_id="sess-1",
            total_cost=0.25,
            status=AgentQueryStatus.COMPLETED,
            summary="ship it",
            activities=list(self._activities),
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


def _turn() -> TurnBundle:
    return TurnBundle(
        request_id=10,
        ticket_id=42,
        ticket_key="TH-191",
        ticket_status=TicketStatus.IN_REVIEW,
        prompt="verify and merge",
        allowed_outputs=[AgentQueryStatus.COMPLETED],
        session_id="sess-1",
        turn_time_limit_min=5,
        contract=TurnContract(
            client_gates=(ClientGate.PR_GREEN,),
            client_actions=(ClientAction.MERGE_PR,),
        ),
    )


def _gateway() -> AsyncMock:
    snapshot = PullRequestSnapshot(
        ref=PR_REF,
        state="OPEN",
        title="fix: re-verify auto merge",
        mergeable="MERGEABLE",
        head_oid="deadbeef",
        reviews=(),
        checks=(PrCheck(name="ci", status="COMPLETED", conclusion="SUCCESS"),),
    )
    gw = AsyncMock()
    gw.fetch_pr = AsyncMock(return_value=snapshot)
    gw.merge = AsyncMock()
    return gw


def _control_plane(pr_state_mock: AsyncMock) -> AsyncMock:
    cp = AsyncMock()
    cp.get_ticket_pr_state = pr_state_mock
    cp.list_requests = AsyncMock(return_value=[DaemonWorkRequest(id=10, ticket_id=42)])
    cp.complete_turn = AsyncMock(
        return_value=CompleteTurnResult(outcome=CompleteTurnOutcome.APPLIED)
    )
    cp.record_activity = AsyncMock()
    return cp


def _make_executor(
    tmp_path: Path,
    control_plane: AsyncMock,
    gateway: AsyncMock,
    *,
    personal_mode: bool = False,
    activities: list[AgentActivity] | None = None,
) -> TurnExecutor:
    agent = _agent(tmp_path)
    env = MagicMock()
    env.personal_mode = personal_mode
    env.for_turn = AsyncMock(return_value=agent)
    env.board_token = AsyncMock(return_value="tok")
    env.env_for_role = AsyncMock(return_value={"GH_TOKEN": "tok"})
    env.logins = AsyncMock(return_value=[])
    env.require_skills = MagicMock()
    gates = PostTurnGateRunner(control_plane, gateway, env, MergeOptions(), tmp_path)
    return TurnExecutor(
        agent=agent,
        control_plane=control_plane,
        runtime=_CompletedRuntime(activities),
        environment=env,
        post_turn_gates=gates,
        activity_level=ActivityLevel.FULL,
        complete_turn_retry_delays=(0.0, 0.0, 0.0),
    )


async def test_execute_should_merge_and_shield_complete_turn_when_auto_merge_stays_permitted(
    tmp_path: Path,
) -> None:
    # Setup
    cp = _control_plane(
        AsyncMock(return_value=TicketPrState(pr_url=PR_URL, auto_merge_permitted=True))
    )
    gw = _gateway()
    executor = _make_executor(tmp_path, cp, gw)

    # Execute
    result = await executor.execute(
        DaemonWorkRequest(id=10, ticket_id=42),
        _turn(),
        opening_prompt="hi",
        nudge=None,
        give_up_if_refused=False,
        turn_steps=[],
    )

    # Assert
    assert result.outcome is CompleteTurnOutcome.APPLIED
    assert cp.get_ticket_pr_state.await_count == 2
    gw.merge.assert_awaited_once()
    cp.complete_turn.assert_awaited_once()
    assert cp.complete_turn.await_args is not None
    assert cp.complete_turn.await_args.args[1].status is AgentQueryStatus.COMPLETED


async def test_execute_should_skip_merge_and_complete_when_auto_merge_removed_before_evaluate(
    tmp_path: Path,
) -> None:
    # Setup
    cp = _control_plane(
        AsyncMock(return_value=TicketPrState(pr_url=PR_URL, auto_merge_permitted=False))
    )
    gw = _gateway()
    executor = _make_executor(tmp_path, cp, gw)

    # Execute
    result = await executor.execute(
        DaemonWorkRequest(id=10, ticket_id=42),
        _turn(),
        opening_prompt="hi",
        nudge=None,
        give_up_if_refused=False,
        turn_steps=[],
    )

    # Assert
    assert result.outcome is CompleteTurnOutcome.APPLIED
    cp.get_ticket_pr_state.assert_awaited_once_with(42)
    gw.merge.assert_not_awaited()
    cp.complete_turn.assert_awaited_once()
    assert cp.complete_turn.await_args is not None
    assert cp.complete_turn.await_args.args[1].status is AgentQueryStatus.COMPLETED


@pytest.mark.parametrize("personal_mode", [False, True])
async def test_execute_should_skip_merge_and_complete_when_auto_merge_removed_during_fetch_pr(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    personal_mode: bool,
) -> None:
    # Setup
    cp = _control_plane(
        AsyncMock(
            side_effect=[
                TicketPrState(pr_url=PR_URL, auto_merge_permitted=True),
                TicketPrState(pr_url=PR_URL, auto_merge_permitted=False),
            ]
        )
    )
    gw = _gateway()
    executor = _make_executor(tmp_path, cp, gw, personal_mode=personal_mode)

    # Execute
    with caplog.at_level(logging.INFO, logger=_TURN_EXECUTOR_LOGGER):
        result = await executor.execute(
            DaemonWorkRequest(id=10, ticket_id=42),
            _turn(),
            opening_prompt="hi",
            nudge=None,
            give_up_if_refused=False,
            turn_steps=[],
        )

    # Assert
    assert result.outcome is CompleteTurnOutcome.APPLIED
    assert cp.get_ticket_pr_state.await_count == 2
    gw.merge.assert_not_awaited()
    cp.complete_turn.assert_awaited_once()
    assert cp.complete_turn.await_args is not None
    assert cp.complete_turn.await_args.args[1].status is AgentQueryStatus.COMPLETED
    assert any("Skipping auto-merge" in r.getMessage() for r in caplog.records)


async def test_execute_should_not_shield_complete_turn_when_auto_merge_removed_during_fetch_pr(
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

    cp = _control_plane(
        AsyncMock(
            side_effect=[
                TicketPrState(pr_url=PR_URL, auto_merge_permitted=True),
                TicketPrState(pr_url=PR_URL, auto_merge_permitted=False),
            ]
        )
    )
    cp.complete_turn = AsyncMock(side_effect=slow_complete)
    gw = _gateway()
    executor = _make_executor(tmp_path, cp, gw)

    # Execute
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
    await entered.wait()
    task.cancel()

    # Assert
    with pytest.raises(asyncio.CancelledError):
        await task
    assert complete_cancelled is True
    gw.merge.assert_not_awaited()


async def test_execute_should_fail_closed_with_api_error_when_pr_state_check_fails_transiently(
    tmp_path: Path,
) -> None:
    # Setup
    activity = AgentActivity("text", "verified")
    cp = _control_plane(
        AsyncMock(
            side_effect=[
                TicketPrState(pr_url=PR_URL, auto_merge_permitted=True),
                TransientControlPlaneError("HTTP 503: unavailable"),
            ]
        )
    )
    gw = _gateway()
    executor = _make_executor(tmp_path, cp, gw, activities=[activity])

    # Execute & Assert
    with pytest.raises(AgentRunError, match="verify auto_merge permission") as exc_info:
        await executor.execute(
            DaemonWorkRequest(id=10, ticket_id=42),
            _turn(),
            opening_prompt="hi",
            nudge=None,
            give_up_if_refused=False,
            turn_steps=[],
        )
    assert exc_info.value.kind is TurnFailure.API_ERROR
    assert exc_info.value.cost == pytest.approx(0.25)
    assert exc_info.value.activities == (activity,)
    gw.merge.assert_not_awaited()
    cp.complete_turn.assert_not_awaited()


async def test_execute_should_fail_closed_when_fresh_pr_state_check_raises_non_transient_error(
    tmp_path: Path,
) -> None:
    # Setup
    cp = _control_plane(
        AsyncMock(
            side_effect=[
                TicketPrState(pr_url=PR_URL, auto_merge_permitted=True),
                UnauthorizedError("bad token"),
            ]
        )
    )
    gw = _gateway()
    executor = _make_executor(tmp_path, cp, gw)

    # Execute & Assert
    with pytest.raises(UnauthorizedError, match="bad token"):
        await executor.execute(
            DaemonWorkRequest(id=10, ticket_id=42),
            _turn(),
            opening_prompt="hi",
            nudge=None,
            give_up_if_refused=False,
            turn_steps=[],
        )
    gw.merge.assert_not_awaited()
    cp.complete_turn.assert_not_awaited()


async def test_execute_should_refuse_in_personal_mode_when_auto_merge_remains_permitted(
    tmp_path: Path,
) -> None:
    # Setup
    cp = _control_plane(
        AsyncMock(return_value=TicketPrState(pr_url=PR_URL, auto_merge_permitted=True))
    )
    gw = _gateway()
    executor = _make_executor(tmp_path, cp, gw, personal_mode=True)

    # Execute & Assert
    with pytest.raises(AgentRunError, match="Policy refusal:.*MERGE_PR") as exc_info:
        await executor.execute(
            DaemonWorkRequest(id=10, ticket_id=42),
            _turn(),
            opening_prompt="hi",
            nudge=None,
            give_up_if_refused=False,
            turn_steps=[],
        )
    assert exc_info.value.kind is TurnFailure.AUTH_ERROR
    gw.merge.assert_not_awaited()
    cp.complete_turn.assert_not_awaited()
