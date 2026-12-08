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
    checks: tuple[PrCheck, ...] = _DEFAULT_CHECKS,
) -> PullRequestSnapshot:
    return PullRequestSnapshot(
        ref=PR_REF,
        state=state,
        title="feat: auto merge check",
        mergeable="MERGEABLE",
        head_oid="abc1234",
        reviews=(),
        checks=checks,
    )


def _turn(
    *,
    gates: tuple[ClientGate, ...] = (ClientGate.PR_GREEN,),
    actions: tuple[ClientAction, ...] = (ClientAction.MERGE_PR,),
    on_refusal: GateRefusal = GateRefusal.SEND_BACK,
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
        ),
    )


def _output() -> AgentOutput:
    return AgentOutput(
        session_id="s1",
        total_cost=0.1,
        status=AgentQueryStatus.COMPLETED,
        summary="LGTM",
        activities=[],
    )


def _runner(
    *,
    auto_merge_permitted: bool,
    personal_mode: bool = False,
    snapshot: PullRequestSnapshot | None = None,
) -> tuple[PostTurnGateRunner, AsyncMock]:
    control_plane = AsyncMock()
    control_plane.get_ticket_pr_state = AsyncMock(
        return_value=TicketPrState(pr_url=PR_URL, auto_merge_permitted=auto_merge_permitted)
    )
    gateway = AsyncMock()
    gateway.fetch_pr = AsyncMock(return_value=snapshot or _snapshot())
    gateway.merge = AsyncMock()
    environment = MagicMock()
    environment.personal_mode = personal_mode
    environment.env_for_role = AsyncMock(return_value={"GH_TOKEN": "tok"})
    environment.logins = AsyncMock(return_value=["qa-bot"])
    runner = PostTurnGateRunner(control_plane, gateway, environment, MergeOptions(), Path("."))
    return runner, gateway


@pytest.mark.parametrize("personal_mode", [False, True])
async def test_post_turn_runner_should_skip_merge_without_auth_error_when_auto_merge_not_permitted(
    personal_mode: bool,
) -> None:
    # Setup
    runner, gateway = _runner(auto_merge_permitted=False, personal_mode=personal_mode)
    turn = _turn()
    output = _output()

    # Execute
    decision = await runner.evaluate(Role.SQUAD_LEAD, turn, output)
    status, summary = await runner.run(Role.SQUAD_LEAD, turn, output)

    # Assert
    assert decision.status is AgentQueryStatus.COMPLETED
    assert decision.pending_merge is None
    assert status is AgentQueryStatus.COMPLETED
    assert summary == "LGTM"
    gateway.merge.assert_not_called()


async def test_post_turn_runner_should_enforce_gates_when_auto_merge_not_permitted() -> None:
    # Setup
    failing = _snapshot(checks=(PrCheck(name="ci", status="COMPLETED", conclusion="FAILURE"),))
    runner, gateway = _runner(auto_merge_permitted=False, snapshot=failing)

    # Execute
    status, summary = await runner.run(Role.SQUAD_LEAD, _turn(), _output())

    # Assert
    assert status is AgentQueryStatus.REQUEST_CHANGE
    assert "ci (FAILURE)" in summary
    gateway.merge.assert_not_called()


async def test_post_turn_runner_should_refuse_merge_in_personal_mode_when_permitted() -> None:
    # Setup
    runner, gateway = _runner(auto_merge_permitted=True, personal_mode=True)
    turn = _turn()
    output = _output()

    # Execute
    decision = await runner.evaluate(Role.SQUAD_LEAD, turn, output)

    # Assert
    assert decision.pending_merge is not None
    with pytest.raises(AgentRunError, match="Policy refusal:.*MERGE_PR") as exc_info:
        await runner.run(Role.SQUAD_LEAD, turn, output)
    assert exc_info.value.kind is TurnFailure.AUTH_ERROR
    assert exc_info.value.cost == 0.1
    gateway.merge.assert_not_called()
