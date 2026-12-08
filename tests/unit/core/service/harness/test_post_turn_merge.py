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
    PullRequestGatewayError,
    PullRequestRef,
    PullRequestSnapshot,
)
from taskmill_client.core.service.harness.post_turn_merge import PostTurnGateRunner

PR_URL = "https://github.com/org/repo/pull/1"
PR_REF = PullRequestRef(owner="org", repo="repo", number=1, url=PR_URL)
APPROVAL_GATES = (ClientGate.PR_GREEN, ClientGate.PR_ROLE_APPROVED)
LEAD_GATES = (ClientGate.PR_GREEN, ClientGate.PR_ALL_APPROVERS_APPROVED)


_DEFAULT_CHECKS: tuple[PrCheck, ...] = (
    PrCheck(name="ci", status="COMPLETED", conclusion="SUCCESS"),
)


def _snapshot(
    *,
    state: str = "OPEN",
    title: str = "feat: pr title",
    mergeable: str = "MERGEABLE",
    head_oid: str = "abc1234",
    reviews: tuple[PrReview, ...] = (),
    checks: tuple[PrCheck, ...] = _DEFAULT_CHECKS,
    closing_issues: tuple[str, ...] = (),
) -> PullRequestSnapshot:
    return PullRequestSnapshot(
        ref=PR_REF,
        state=state,
        title=title,
        mergeable=mergeable,
        head_oid=head_oid,
        reviews=reviews,
        checks=checks,
        closing_issues=closing_issues,
    )


def _turn(
    *,
    gates: tuple[ClientGate, ...] = (ClientGate.PR_GREEN,),
    actions: tuple[ClientAction, ...] = (),
    approver_roles: tuple[Role, ...] = (),
    on_refusal: GateRefusal = GateRefusal.RETRY,
) -> TurnBundle:
    return TurnBundle(
        request_id=1,
        ticket_id=42,
        ticket_key="TM-42",
        ticket_status=TicketStatus.IN_REVIEW,
        prompt="review",
        allowed_outputs=[AgentQueryStatus.COMPLETED, AgentQueryStatus.REQUEST_CHANGE],
        session_id="s1",
        turn_time_limit_min=30,
        contract=TurnContract(
            client_gates=gates,
            client_actions=actions,
            approver_roles=approver_roles,
            on_refusal=on_refusal,
        ),
    )


def _output(status: AgentQueryStatus = AgentQueryStatus.COMPLETED) -> AgentOutput:
    return AgentOutput(
        session_id="s1",
        total_cost=0.1,
        status=status,
        summary="LGTM",
        activities=[],
    )


def _control_plane(pr_url: str | None, *, auto_merge_permitted: bool = True) -> AsyncMock:
    cp = AsyncMock()
    cp.get_ticket_pr_state = AsyncMock(
        return_value=TicketPrState(pr_url=pr_url, auto_merge_permitted=auto_merge_permitted)
    )
    return cp


def _gateway(snapshot: PullRequestSnapshot | None = None) -> AsyncMock:
    gateway = AsyncMock()
    gateway.fetch_pr = AsyncMock(return_value=snapshot or _snapshot())
    gateway.merge = AsyncMock()
    return gateway


def _environment(*, personal_mode: bool = False, logins: list[str] | None = None) -> MagicMock:
    env = MagicMock()
    env.personal_mode = personal_mode
    env.env_for_role = AsyncMock(return_value={"GH_TOKEN": "tok"})
    env.logins = AsyncMock(return_value=logins if logins is not None else ["qa-bot"])
    return env


async def _run(
    role: Role,
    turn: TurnBundle,
    *,
    pr_url: str | None = PR_URL,
    gateway: AsyncMock | None = None,
    environment: MagicMock | None = None,
    output: AgentOutput | None = None,
    options: MergeOptions | None = None,
    cwd: Path = Path("."),
) -> tuple[AgentQueryStatus, str]:
    runner = PostTurnGateRunner(
        _control_plane(pr_url),
        gateway or _gateway(),
        environment or _environment(),
        options or MergeOptions(),
        cwd,
    )
    return await runner.run(role, turn, output or _output())


# --- PostTurnGateRunner orchestration tests ---


async def test_skips_gates_on_request_change() -> None:
    gateway = _gateway()
    status, summary = await _run(
        Role.REVIEWER,
        _turn(gates=APPROVAL_GATES),
        gateway=gateway,
        output=_output(AgentQueryStatus.REQUEST_CHANGE),
    )
    assert status is AgentQueryStatus.REQUEST_CHANGE
    assert summary == "LGTM"
    gateway.fetch_pr.assert_not_called()


async def test_send_back_refusal_returns_request_change_and_does_not_merge() -> None:
    gateway = _gateway(_snapshot(mergeable="CONFLICTING"))

    status, summary = await _run(
        Role.SQUAD_LEAD,
        _turn(
            gates=LEAD_GATES,
            actions=(ClientAction.MERGE_PR,),
            on_refusal=GateRefusal.SEND_BACK,
        ),
        gateway=gateway,
    )
    assert status is AgentQueryStatus.REQUEST_CHANGE
    assert "LGTM" in summary
    assert "CONFLICTING" in summary
    gateway.merge.assert_not_called()


async def test_retry_refusal_raises_agent_run_error_even_for_the_squad_lead() -> None:
    gateway = _gateway(
        _snapshot(checks=(PrCheck(name="test", status="COMPLETED", conclusion="FAILURE"),))
    )

    with pytest.raises(AgentRunError) as exc_info:
        await _run(
            Role.SQUAD_LEAD,
            _turn(gates=LEAD_GATES, on_refusal=GateRefusal.RETRY),
            gateway=gateway,
        )
    assert exc_info.value.kind is TurnFailure.AGENT_ERROR
    assert "test (FAILURE)" in str(exc_info.value)


@pytest.mark.parametrize("role", [Role.QA, Role.REVIEWER, Role.SQUAD_LEAD])
async def test_without_pr_url_and_no_pr_set_gate_the_turn_passes_unchecked(role: Role) -> None:
    gateway = _gateway()
    turn = _turn(gates=LEAD_GATES, actions=(ClientAction.MERGE_PR,))

    status, summary = await _run(role, turn, pr_url=None, gateway=gateway)

    assert status is AgentQueryStatus.COMPLETED
    assert summary == "LGTM"
    gateway.fetch_pr.assert_not_called()
    gateway.merge.assert_not_called()


async def test_pr_set_gate_without_pr_url_refuses_with_the_set_pr_reason() -> None:
    gateway = _gateway()
    turn = _turn(gates=(ClientGate.PR_SET, ClientGate.PR_GREEN))

    with pytest.raises(AgentRunError, match="set_pr") as exc_info:
        await _run(Role.DEV, turn, pr_url=None, gateway=gateway)
    assert exc_info.value.kind is TurnFailure.AGENT_ERROR
    gateway.fetch_pr.assert_not_called()


async def test_pr_set_gate_without_pr_url_follows_the_rows_send_back_policy() -> None:
    turn = _turn(gates=(ClientGate.PR_SET,), on_refusal=GateRefusal.SEND_BACK)

    status, summary = await _run(Role.DEV, turn, pr_url=None)

    assert status is AgentQueryStatus.REQUEST_CHANGE
    assert "set_pr" in summary


async def test_pr_set_only_with_pr_url_does_not_call_gateway() -> None:
    gateway = _gateway()
    turn = _turn(gates=(ClientGate.PR_SET,))

    status, summary = await _run(Role.DEV, turn, gateway=gateway)

    assert status is AgentQueryStatus.COMPLETED
    assert summary == "LGTM"
    gateway.fetch_pr.assert_not_called()


async def test_invalid_pr_url_refuses_without_calling_gateway() -> None:
    gateway = _gateway()
    with pytest.raises(AgentRunError, match="invalid pull request URL") as exc_info:
        await _run(
            Role.DEV, _turn(gates=(ClientGate.PR_GREEN,)), pr_url="not-a-pr", gateway=gateway
        )
    assert exc_info.value.kind is TurnFailure.AGENT_ERROR
    gateway.fetch_pr.assert_not_called()


async def test_approval_gates_and_logins_are_dropped_in_personal_mode() -> None:
    gateway = _gateway(_snapshot())
    environment = _environment(personal_mode=True)
    turn = _turn(gates=(*APPROVAL_GATES, ClientGate.PR_ALL_APPROVERS_APPROVED))

    status, _ = await _run(Role.REVIEWER, turn, gateway=gateway, environment=environment)

    assert status is AgentQueryStatus.COMPLETED
    environment.logins.assert_not_called()


async def test_approval_gates_resolve_logins_when_not_personal() -> None:
    gateway = _gateway(
        _snapshot(
            head_oid="abc1234",
            reviews=(PrReview(author_login="qa-bot", state="APPROVED", commit_oid="abc1234"),),
        )
    )
    environment = _environment(logins=["qa-bot"])
    turn = _turn(gates=APPROVAL_GATES)

    status, _ = await _run(Role.QA, turn, gateway=gateway, environment=environment)

    assert status is AgentQueryStatus.COMPLETED
    environment.logins.assert_awaited_once_with([Role.QA])


async def test_merge_runs_only_when_contract_carries_merge_pr_and_pr_is_not_merged() -> None:
    approved_open = _snapshot(
        state="OPEN",
        title="feat: ship it",
        head_oid="sha222",
        reviews=(PrReview(author_login="qa-bot", state="APPROVED", commit_oid="sha222"),),
    )
    already_merged = _snapshot(
        state="MERGED",
        head_oid="sha333",
        reviews=(PrReview(author_login="qa-bot", state="APPROVED", commit_oid="sha333"),),
    )
    without = _gateway(approved_open)
    with_merge = _gateway(approved_open)
    merged_gw = _gateway(already_merged)
    opts = MergeOptions(method="rebase", delete_branch=False)
    turn = _turn(gates=LEAD_GATES, approver_roles=(Role.QA,))
    merging = _turn(gates=LEAD_GATES, actions=(ClientAction.MERGE_PR,), approver_roles=(Role.QA,))

    await _run(Role.SQUAD_LEAD, turn, gateway=without, options=opts)
    await _run(Role.SQUAD_LEAD, merging, gateway=with_merge, options=opts, cwd=Path("/w"))
    await _run(Role.SQUAD_LEAD, merging, gateway=merged_gw, options=opts, cwd=Path("/w"))

    without.merge.assert_not_called()
    with_merge.merge.assert_awaited_once_with(
        PR_REF, "sha222", "feat: ship it", opts, {"GH_TOKEN": "tok"}, Path("/w")
    )
    merged_gw.merge.assert_not_called()


async def test_gateway_errors_translate_to_api_error_preserving_turn_cost() -> None:
    gateway = _gateway()
    gateway.fetch_pr = AsyncMock(side_effect=PullRequestGatewayError("gh failed"))

    with pytest.raises(AgentRunError, match="gh failed") as exc_info:
        await _run(Role.DEV, _turn(gates=(ClientGate.PR_GREEN,)), gateway=gateway)

    assert exc_info.value.kind is TurnFailure.API_ERROR
    assert exc_info.value.cost == 0.1


async def test_closing_issue_references_refuse_dev_retry_and_block_squad_lead_merge() -> None:
    gateway = _gateway(_snapshot(closing_issues=("#596",)))

    with pytest.raises(AgentRunError, match="#596") as exc_info:
        await _run(
            Role.DEV,
            _turn(gates=(ClientGate.PR_GREEN,), on_refusal=GateRefusal.RETRY),
            gateway=gateway,
        )
    assert exc_info.value.kind is TurnFailure.AGENT_ERROR

    status, summary = await _run(
        Role.SQUAD_LEAD,
        _turn(
            gates=LEAD_GATES,
            actions=(ClientAction.MERGE_PR,),
            on_refusal=GateRefusal.SEND_BACK,
        ),
        gateway=gateway,
    )
    assert status is AgentQueryStatus.REQUEST_CHANGE
    assert "#596" in summary
    gateway.merge.assert_not_called()


async def test_empty_checks_on_open_pr_raises_api_error_retry_even_on_send_back() -> None:
    gateway = _gateway(_snapshot(checks=()))
    turn = _turn(
        gates=LEAD_GATES,
        actions=(ClientAction.MERGE_PR,),
        on_refusal=GateRefusal.SEND_BACK,
    )

    with pytest.raises(AgentRunError, match="no status checks reported") as exc_info:
        await _run(Role.SQUAD_LEAD, turn, gateway=gateway)

    assert exc_info.value.kind is TurnFailure.API_ERROR
    assert exc_info.value.cost == 0.1
    gateway.merge.assert_not_called()


async def test_failing_checks_still_follow_send_back_policy() -> None:
    gateway = _gateway(
        _snapshot(checks=(PrCheck(name="test", status="COMPLETED", conclusion="FAILURE"),))
    )
    turn = _turn(
        gates=(ClientGate.PR_GREEN,),
        actions=(ClientAction.MERGE_PR,),
        on_refusal=GateRefusal.SEND_BACK,
    )

    status, summary = await _run(Role.SQUAD_LEAD, turn, gateway=gateway)

    assert status is AgentQueryStatus.REQUEST_CHANGE
    assert "test (FAILURE)" in summary
    gateway.merge.assert_not_called()


async def test_personal_mode_refuses_merge_pr_with_policy_auth_error() -> None:
    # Setup
    gateway = _gateway(_snapshot(state="OPEN"))
    environment = _environment(personal_mode=True)
    turn = _turn(
        gates=LEAD_GATES,
        actions=(ClientAction.MERGE_PR,),
        approver_roles=(Role.REVIEWER,),
        on_refusal=GateRefusal.SEND_BACK,
    )

    # Execute & Assert
    with pytest.raises(AgentRunError, match="Policy refusal:.*MERGE_PR") as exc_info:
        await _run(Role.SQUAD_LEAD, turn, gateway=gateway, environment=environment)

    assert exc_info.value.kind is TurnFailure.AUTH_ERROR
    assert exc_info.value.cost == 0.1
    gateway.merge.assert_not_called()


async def test_personal_mode_allows_already_merged_pr_with_merge_pr_action() -> None:
    # Setup
    gateway = _gateway(_snapshot(state="MERGED"))
    environment = _environment(personal_mode=True)
    turn = _turn(
        gates=LEAD_GATES,
        actions=(ClientAction.MERGE_PR,),
        on_refusal=GateRefusal.SEND_BACK,
    )

    # Execute
    status, summary = await _run(Role.SQUAD_LEAD, turn, gateway=gateway, environment=environment)

    # Assert
    assert status is AgentQueryStatus.COMPLETED
    assert summary == "LGTM"
    gateway.merge.assert_not_called()


@pytest.mark.parametrize("blank_pr_url", [None, "", "   "])
async def test_task_without_pr_url_or_whitespace_passes_unchecked(
    blank_pr_url: str | None,
) -> None:
    # Setup
    gateway = _gateway()
    turn = _turn(
        gates=LEAD_GATES,
        actions=(ClientAction.MERGE_PR,),
        approver_roles=(Role.REVIEWER,),
    )

    # Execute
    status, summary = await _run(Role.SQUAD_LEAD, turn, pr_url=blank_pr_url, gateway=gateway)

    # Assert
    assert status is AgentQueryStatus.COMPLETED
    assert summary == "LGTM"
    gateway.fetch_pr.assert_not_called()
    gateway.merge.assert_not_called()


async def test_task_with_pr_url_enforces_pr_green_approvals_and_merge() -> None:
    # Setup: TASK contract has no ClientGate.PR_SET, but has PR_GREEN + approval gates + MERGE_PR
    failing_ci = _gateway(
        _snapshot(checks=(PrCheck(name="pytest", status="COMPLETED", conclusion="FAILURE"),))
    )
    unapproved = _gateway(_snapshot(head_oid="sha111", reviews=()))
    ready = _gateway(
        _snapshot(
            head_oid="sha111",
            title="fix: task with pr",
            reviews=(PrReview(author_login="rev-bot", state="APPROVED", commit_oid="sha111"),),
        )
    )
    environment = _environment(logins=["rev-bot"])
    turn = _turn(
        gates=(ClientGate.PR_GREEN, ClientGate.PR_ALL_APPROVERS_APPROVED),
        actions=(ClientAction.MERGE_PR,),
        approver_roles=(Role.REVIEWER,),
        on_refusal=GateRefusal.SEND_BACK,
    )

    # Execute & Assert: failing CI refused, no merge
    ci_status, ci_summary = await _run(
        Role.SQUAD_LEAD, turn, gateway=failing_ci, environment=environment
    )
    assert ci_status is AgentQueryStatus.REQUEST_CHANGE
    assert "pytest (FAILURE)" in ci_summary
    failing_ci.merge.assert_not_called()

    # Execute & Assert: missing approval refused, no merge
    appr_status, appr_summary = await _run(
        Role.SQUAD_LEAD, turn, gateway=unapproved, environment=environment
    )
    assert appr_status is AgentQueryStatus.REQUEST_CHANGE
    assert "rev-bot hasn't approved" in appr_summary
    unapproved.merge.assert_not_called()

    # Execute & Assert: green & approved merges PR
    ok_status, _ = await _run(Role.SQUAD_LEAD, turn, gateway=ready, environment=environment)
    assert ok_status is AgentQueryStatus.COMPLETED
    ready.merge.assert_awaited_once()


async def test_evaluate_should_return_pending_merge_without_merging_until_execute_merge() -> None:
    # Setup
    snapshot = _snapshot(
        state="OPEN",
        title="feat: split evaluate and merge",
        head_oid="sha999",
        reviews=(PrReview(author_login="qa-bot", state="APPROVED", commit_oid="sha999"),),
    )
    gateway = _gateway(snapshot)
    opts = MergeOptions(method="squash", delete_branch=True)
    runner = PostTurnGateRunner(
        _control_plane(PR_URL), gateway, _environment(), opts, Path("/work")
    )
    turn = _turn(gates=LEAD_GATES, actions=(ClientAction.MERGE_PR,), approver_roles=(Role.QA,))
    output = _output()

    # Execute & Assert
    decision = await runner.evaluate(Role.SQUAD_LEAD, turn, output)
    assert decision.status is AgentQueryStatus.COMPLETED
    assert decision.pending_merge is not None
    assert decision.pending_merge.snapshot.head_oid == "sha999"
    gateway.merge.assert_not_called()

    await runner.execute_merge(decision.pending_merge, output)
    gateway.merge.assert_awaited_once_with(
        PR_REF, "sha999", "feat: split evaluate and merge", opts, {"GH_TOKEN": "tok"}, Path("/work")
    )
