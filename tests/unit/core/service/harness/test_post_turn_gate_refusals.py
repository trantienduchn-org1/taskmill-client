from collections.abc import Mapping
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from taskmill_client.core.domain.actor import Role
from taskmill_client.core.domain.harness import (
    AgentOutput,
    AgentQueryStatus,
    AgentRunError,
    ClientAction,
    ClientGate,
    GateRefusal,
    TicketPrState,
    TurnBundle,
    TurnContract,
    TurnFailure,
)
from taskmill_client.core.domain.ticket import TicketStatus
from taskmill_client.core.port.pull_request_gateway import (
    MergeOptions,
    PrCheck,
    PrReview,
    PullRequestRef,
    PullRequestSnapshot,
)
from taskmill_client.core.service.harness.post_turn_merge import PostTurnGateRunner

PR_URL = "https://github.com/org/repo/pull/1"
PR_REF = PullRequestRef(owner="org", repo="repo", number=1, url=PR_URL)
_DEFAULT_CHECKS: tuple[PrCheck, ...] = (
    PrCheck(name="ci", status="COMPLETED", conclusion="SUCCESS"),
)


def _snapshot(
    *,
    state: str = "OPEN",
    mergeable: str = "MERGEABLE",
    head_oid: str = "abc1234",
    reviews: tuple[PrReview, ...] = (),
    checks: tuple[PrCheck, ...] = _DEFAULT_CHECKS,
) -> PullRequestSnapshot:
    return PullRequestSnapshot(
        ref=PR_REF,
        state=state,
        title="feat: pr title",
        mergeable=mergeable,
        head_oid=head_oid,
        reviews=reviews,
        checks=checks,
    )


def _turn(
    *,
    gates: tuple[ClientGate, ...],
    actions: tuple[ClientAction, ...] = (),
    on_refusal: GateRefusal = GateRefusal.RETRY,
    gate_refusals: Mapping[ClientGate, GateRefusal] = {},
) -> TurnBundle:
    return TurnBundle(
        request_id=1,
        ticket_id=42,
        ticket_key="TH-42",
        ticket_status=TicketStatus.IN_REVIEW,
        prompt="review",
        allowed_outputs=[AgentQueryStatus.COMPLETED, AgentQueryStatus.REQUEST_CHANGE],
        session_id="s1",
        turn_time_limit_min=30,
        contract=TurnContract(
            client_gates=gates,
            client_actions=actions,
            on_refusal=on_refusal,
            gate_refusals=gate_refusals,
        ),
    )


def _output(cost: float = 0.1) -> AgentOutput:
    return AgentOutput(
        session_id="s1",
        total_cost=cost,
        status=AgentQueryStatus.COMPLETED,
        summary="LGTM",
        activities=[],
    )


def _runner(
    *,
    pr_url: str | None = PR_URL,
    snapshot: PullRequestSnapshot | None = None,
) -> tuple[PostTurnGateRunner, AsyncMock]:
    control_plane = AsyncMock()
    control_plane.get_ticket_pr_state = AsyncMock(
        return_value=TicketPrState(pr_url=pr_url, auto_merge_permitted=True)
    )

    gateway = AsyncMock()
    gateway.fetch_pr = AsyncMock(return_value=snapshot or _snapshot())
    gateway.merge = AsyncMock()

    environment = MagicMock()
    environment.personal_mode = False
    environment.env_for_role = AsyncMock(return_value={"GH_TOKEN": "tok"})
    environment.logins = AsyncMock(return_value=["rev-bot"])

    runner = PostTurnGateRunner(control_plane, gateway, environment, MergeOptions(), Path("."))
    return runner, gateway


@pytest.mark.parametrize(
    ("snapshot", "expected_fragment"),
    [
        (_snapshot(mergeable="CONFLICTING"), "CONFLICTING"),
        (
            _snapshot(checks=(PrCheck(name="test", status="COMPLETED", conclusion="FAILURE"),)),
            "test (FAILURE)",
        ),
    ],
)
async def test_post_turn_runner_should_send_back_when_pr_green_override_is_send_back(
    snapshot: PullRequestSnapshot,
    expected_fragment: str,
) -> None:
    # Setup
    runner, gateway = _runner(snapshot=snapshot)
    turn = _turn(
        gates=(ClientGate.PR_GREEN, ClientGate.PR_ROLE_APPROVED),
        actions=(ClientAction.MERGE_PR,),
        on_refusal=GateRefusal.RETRY,
        gate_refusals={
            ClientGate.PR_GREEN: GateRefusal.SEND_BACK,
            ClientGate.PR_ROLE_APPROVED: GateRefusal.RETRY,
        },
    )

    # Execute
    status, summary = await runner.run(Role.REVIEWER, turn, _output())

    # Assert
    assert status is AgentQueryStatus.REQUEST_CHANGE
    assert "LGTM" in summary
    assert expected_fragment in summary
    gateway.merge.assert_not_called()


async def test_post_turn_runner_should_retry_when_role_approval_override_is_retry() -> None:
    # Setup
    runner, _ = _runner(snapshot=_snapshot(reviews=()))
    turn = _turn(
        gates=(ClientGate.PR_GREEN, ClientGate.PR_ROLE_APPROVED),
        on_refusal=GateRefusal.RETRY,
        gate_refusals={
            ClientGate.PR_GREEN: GateRefusal.SEND_BACK,
            ClientGate.PR_ROLE_APPROVED: GateRefusal.RETRY,
        },
    )

    # Execute & Assert
    with pytest.raises(AgentRunError, match="hasn't approved") as exc_info:
        await runner.run(Role.REVIEWER, turn, _output())
    assert exc_info.value.kind is TurnFailure.AGENT_ERROR


async def test_post_turn_runner_should_fall_back_to_on_refusal_when_gate_refusals_empty() -> None:
    # Setup
    runner, _ = _runner(snapshot=_snapshot(mergeable="CONFLICTING"))
    turn = _turn(
        gates=(ClientGate.PR_GREEN, ClientGate.PR_ROLE_APPROVED),
        on_refusal=GateRefusal.RETRY,
        gate_refusals={},
    )

    # Execute & Assert
    with pytest.raises(AgentRunError, match="CONFLICTING") as exc_info:
        await runner.run(Role.REVIEWER, turn, _output())
    assert exc_info.value.kind is TurnFailure.AGENT_ERROR


async def test_post_turn_runner_should_honor_pr_set_override_when_pr_url_missing() -> None:
    # Setup
    runner, gateway = _runner(pr_url=None)
    turn = _turn(
        gates=(ClientGate.PR_SET,),
        on_refusal=GateRefusal.RETRY,
        gate_refusals={ClientGate.PR_SET: GateRefusal.SEND_BACK},
    )

    # Execute
    status, summary = await runner.run(Role.DEV, turn, _output())

    # Assert
    assert status is AgentQueryStatus.REQUEST_CHANGE
    assert "set_pr" in summary
    gateway.fetch_pr.assert_not_called()


async def test_post_turn_runner_should_use_on_refusal_for_invalid_pr_url() -> None:
    # Setup
    runner, gateway = _runner(pr_url="not-a-pr")
    turn = _turn(
        gates=(ClientGate.PR_GREEN,),
        on_refusal=GateRefusal.RETRY,
        gate_refusals={ClientGate.PR_GREEN: GateRefusal.SEND_BACK},
    )

    # Execute & Assert
    with pytest.raises(AgentRunError, match="invalid pull request URL") as exc_info:
        await runner.run(Role.REVIEWER, turn, _output())
    assert exc_info.value.kind is TurnFailure.AGENT_ERROR
    gateway.fetch_pr.assert_not_called()


async def test_post_turn_runner_should_use_on_refusal_for_closed_pr() -> None:
    # Setup
    runner, _ = _runner(snapshot=_snapshot(state="CLOSED"))
    turn = _turn(
        gates=(ClientGate.PR_GREEN,),
        on_refusal=GateRefusal.RETRY,
        gate_refusals={ClientGate.PR_GREEN: GateRefusal.SEND_BACK},
    )

    # Execute & Assert
    with pytest.raises(AgentRunError, match="CLOSED") as exc_info:
        await runner.run(Role.REVIEWER, turn, _output())
    assert exc_info.value.kind is TurnFailure.AGENT_ERROR


async def test_post_turn_runner_should_raise_api_error_for_pending_checks_despite_send_back() -> (
    None
):
    # Setup
    runner, gateway = _runner(snapshot=_snapshot(state="OPEN", checks=()))
    turn = _turn(
        gates=(ClientGate.PR_GREEN,),
        actions=(ClientAction.MERGE_PR,),
        on_refusal=GateRefusal.RETRY,
        gate_refusals={ClientGate.PR_GREEN: GateRefusal.SEND_BACK},
    )

    # Execute & Assert
    with pytest.raises(AgentRunError, match="no status checks reported") as exc_info:
        await runner.run(Role.REVIEWER, turn, _output(cost=0.25))
    assert exc_info.value.kind is TurnFailure.API_ERROR
    assert exc_info.value.cost == 0.25
    gateway.merge.assert_not_called()
