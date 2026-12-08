from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType

from taskmill_client.core.domain.actor import Role
from taskmill_client.core.domain.harness import (
    APPROVAL_GATES,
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
from taskmill_client.core.port.daemon_control_plane import DaemonControlPlane
from taskmill_client.core.port.pull_request_gateway import (
    MergeOptions,
    PullRequestGateway,
    PullRequestGatewayError,
    PullRequestRef,
    PullRequestSnapshot,
)
from taskmill_client.core.service.harness.agent_environment import AgentEnvironment

_PR_SET_REFUSAL: str = "PR gate refused: task ticket needs pr_url before completing (call set_pr)."
_PERSONAL_MODE_MERGE_REFUSAL: str = (
    "Policy refusal: auto-merge (MERGE_PR) is disabled in personal mode "
    "(vsc_impersonate_mode: false) because GitHub App approval gates cannot be verified. "
    "Merge the PR manually."
)
_PASSING_CONCLUSIONS: frozenset[str] = frozenset({"SUCCESS", "NEUTRAL", "SKIPPED"})


def check_pr_set(pr_url: str | None) -> str | None:
    """Pure rule for `ClientGate.PR_SET`."""
    return None if pr_url and pr_url.strip() else _PR_SET_REFUSAL


def _pending_checks_reason(snapshot: PullRequestSnapshot) -> str:
    return f"PR gate pending on {snapshot.ref.label}: no status checks reported on head commit yet."


def check_pr_green(snapshot: PullRequestSnapshot) -> str | None:
    """Pure rule for `ClientGate.PR_GREEN`: a merged PR passes; an open PR must be MERGEABLE,
    have no auto-closing issue references, and have at least one head-commit check with all
    checks passing."""
    if snapshot.state == "MERGED":
        return None
    if snapshot.mergeable == "CONFLICTING":
        return (
            f"PR gate refused: {snapshot.ref.label} has merge conflicts (CONFLICTING). "
            "Rebase and resolve conflicts before continuing."
        )
    if snapshot.mergeable != "MERGEABLE":
        return f"PR gate refused: {snapshot.ref.label} is not mergeable ({snapshot.mergeable})."
    if snapshot.closing_issues:
        refs = ", ".join(snapshot.closing_issues)
        return (
            f"PR gate refused on {snapshot.ref.label}: PR has auto-closing issue references "
            f"({refs}). Replace Closes/Fixes/Resolves keywords or sidebar closing links with "
            "Ref #N so merging does not auto-close the issue."
        )
    if not snapshot.checks:
        return _pending_checks_reason(snapshot)
    problems: list[str] = []
    for check in snapshot.checks:
        if check.status != "COMPLETED":
            problems.append(f"{check.name} ({check.status})")
        elif check.conclusion not in _PASSING_CONCLUSIONS:
            problems.append(f"{check.name} ({check.conclusion})")
    if not problems:
        return None
    return f"PR gate refused on {snapshot.ref.label}: CI checks not green: {', '.join(problems)}."


def check_pr_approvals(snapshot: PullRequestSnapshot, approvers: Sequence[str]) -> str | None:
    """Pure rule for `ClientGate.PR_ROLE_APPROVED` and `ClientGate.PR_ALL_APPROVERS_APPROVED`."""
    reviews: dict[str, tuple[str, str]] = {
        review.author_login: (review.state, review.commit_oid) for review in snapshot.reviews
    }
    missing: list[str] = []
    for login in approvers:
        state, oid = reviews.get(login, ("", ""))
        if (state, oid) != ("APPROVED", snapshot.head_oid):
            latest: str = f"{state} on {oid[:7]}" if state else "no review"
            missing.append(f"{login} hasn't approved {snapshot.head_oid[:7]} (latest: {latest})")
    if not missing:
        return None
    return f"PR gate refused on {snapshot.ref.label}: {'; '.join(missing)}."


def evaluate_pr_gates(
    snapshot: PullRequestSnapshot,
    gates: Sequence[ClientGate],
    role_logins: Sequence[str],
    approver_logins: Sequence[str],
) -> tuple[ClientGate | None, str] | None:
    """Evaluate all snapshot-based `ClientGate` rules in order, returning the first refusal."""
    if not gates:
        return None
    if snapshot.state not in ("OPEN", "MERGED"):
        return (
            None,
            f"PR gate refused: pull request {snapshot.ref.label} is {snapshot.state}, not OPEN.",
        )
    for gate in gates:
        refusal: str | None = None
        if gate is ClientGate.PR_GREEN:
            refusal = check_pr_green(snapshot)
        elif gate is ClientGate.PR_ROLE_APPROVED:
            refusal = check_pr_approvals(snapshot, role_logins)
        elif gate is ClientGate.PR_ALL_APPROVERS_APPROVED:
            refusal = check_pr_approvals(snapshot, approver_logins)
        if refusal is not None:
            return gate, refusal
    return None


@dataclass(frozen=True)
class PendingMerge:
    """Verified PR merge metadata captured during `PostTurnGateRunner.evaluate()`."""

    pr_ref: PullRequestRef
    snapshot: PullRequestSnapshot
    env: Mapping[str, str] = field(repr=False)


@dataclass(frozen=True)
class PostTurnDecision:
    """Read-only result of evaluating a turn's post-turn gates and merge eligibility."""

    status: AgentQueryStatus
    summary: str
    pending_merge: PendingMerge | None = None


class PostTurnGateRunner:
    """Executes a turn's `ClientGate` rules and `ClientAction` effects on a COMPLETED output."""

    def __init__(
        self,
        control_plane: DaemonControlPlane,
        pr_gateway: PullRequestGateway | None,
        environment: AgentEnvironment,
        merge_options: MergeOptions,
        cwd: Path,
    ) -> None:
        self._control_plane = control_plane
        self._pr_gateway = pr_gateway
        self._environment = environment
        self._merge_options = merge_options
        self._cwd = cwd

    async def evaluate(self, role: Role, turn: TurnBundle, output: AgentOutput) -> PostTurnDecision:
        """Evaluate all read-only ClientGates and merge eligibility without mutating GitHub."""
        contract = turn.contract
        if (
            output.status is not AgentQueryStatus.COMPLETED
            or self._pr_gateway is None
            or (not contract.client_gates and not contract.client_actions)
        ):
            return PostTurnDecision(output.status, output.summary)

        pr_state: TicketPrState = await self._control_plane.get_ticket_pr_state(turn.ticket_id)
        pr_url: str | None = pr_state.pr_url
        if not pr_url or not pr_url.strip():
            status, summary = _without_pr(contract, output)
            return PostTurnDecision(status, summary)

        gates: tuple[ClientGate, ...] = _gates_to_check(contract, self._environment)
        needs_merge: bool = (
            ClientAction.MERGE_PR in contract.client_actions and pr_state.auto_merge_permitted
        )
        if not gates and not needs_merge:
            return PostTurnDecision(output.status, output.summary)

        pr_ref: PullRequestRef | None = PullRequestRef.parse(pr_url)
        if pr_ref is None:
            status, summary = _refuse(
                contract,
                output,
                f"PR gate refused: invalid pull request URL {pr_url!r}.",
                gate=None,
            )
            return PostTurnDecision(status, summary)

        env: dict[str, str] = await self._environment.env_for_role(role)
        snapshot: PullRequestSnapshot = await self._fetch_pr(
            pr_ref, env, output, wait_mergeable=ClientGate.PR_GREEN in gates
        )

        if gates:
            role_logins: list[str] = (
                await self._environment.logins([role])
                if ClientGate.PR_ROLE_APPROVED in gates
                else []
            )
            approver_logins: list[str] = (
                await self._environment.logins(list(contract.approver_roles))
                if ClientGate.PR_ALL_APPROVERS_APPROVED in gates
                else []
            )
            gate_result: tuple[ClientGate | None, str] | None = evaluate_pr_gates(
                snapshot, gates, role_logins, approver_logins
            )
            if gate_result is not None:
                failed_gate, refusal = gate_result
                if refusal == _pending_checks_reason(snapshot):
                    raise _api_error(refusal, output)
                status, summary = _refuse(contract, output, refusal, gate=failed_gate)
                return PostTurnDecision(status, summary)

        pending_merge: PendingMerge | None = None
        if needs_merge and snapshot.state != "MERGED":
            pending_merge = PendingMerge(
                pr_ref=pr_ref,
                snapshot=snapshot,
                env=MappingProxyType(dict(env)),
            )

        return PostTurnDecision(output.status, output.summary, pending_merge=pending_merge)

    async def execute_merge(self, pending: PendingMerge, output: AgentOutput) -> None:
        """Execute `ClientAction.MERGE_PR` using the verified snapshot captured in `evaluate()`."""
        if self._environment.personal_mode:
            raise AgentRunError(
                _PERSONAL_MODE_MERGE_REFUSAL,
                kind=TurnFailure.AUTH_ERROR,
                cost=output.total_cost,
                activities=list(output.activities),
                usage=output.usage,
            )
        await self._merge_pr(pending.pr_ref, pending.snapshot, dict(pending.env), output)

    async def run(
        self, role: Role, turn: TurnBundle, output: AgentOutput
    ) -> tuple[AgentQueryStatus, str]:
        """Run the turn's ClientGates and ClientActions on a COMPLETED output. The TransitionRow
        declares them and what each refusal does (`contract.refusal_for(gate)`); this only
        executes."""
        decision: PostTurnDecision = await self.evaluate(role, turn, output)
        if decision.pending_merge is not None:
            await self.execute_merge(decision.pending_merge, output)
        return decision.status, decision.summary

    async def _fetch_pr(
        self,
        pr_ref: PullRequestRef,
        env: dict[str, str],
        output: AgentOutput,
        *,
        wait_mergeable: bool,
    ) -> PullRequestSnapshot:
        assert self._pr_gateway is not None
        try:
            return await self._pr_gateway.fetch_pr(
                pr_ref, env, self._cwd, wait_mergeable=wait_mergeable
            )
        except PullRequestGatewayError as error:
            raise _api_error(str(error), output) from error

    async def _merge_pr(
        self,
        pr_ref: PullRequestRef,
        snapshot: PullRequestSnapshot,
        env: dict[str, str],
        output: AgentOutput,
    ) -> None:
        assert self._pr_gateway is not None
        try:
            await self._pr_gateway.merge(
                pr_ref,
                snapshot.head_oid,
                snapshot.title,
                self._merge_options,
                env,
                self._cwd,
            )
        except PullRequestGatewayError as error:
            raise _api_error(str(error), output) from error


def _api_error(message: str, output: AgentOutput) -> AgentRunError:
    return AgentRunError(
        message,
        kind=TurnFailure.API_ERROR,
        cost=output.total_cost,
        activities=list(output.activities),
        usage=output.usage,
    )


def _gates_to_check(
    contract: TurnContract, environment: AgentEnvironment
) -> tuple[ClientGate, ...]:
    """Snapshot-based gates to evaluate: PR_SET is judged before fetching, and in personal mode
    (no GitHub App per role) there are no reviewer logins, so approval gates are dropped."""
    return tuple(
        gate
        for gate in contract.client_gates
        if gate is not ClientGate.PR_SET
        and not (environment.personal_mode and gate in APPROVAL_GATES)
    )


def _without_pr(contract: TurnContract, output: AgentOutput) -> tuple[AgentQueryStatus, str]:
    """A ticket with no PR has nothing for the other gates to check, so it passes unless the row
    declares the PR_SET gate (for example, a ticket already past In Progress without a PR passes).
    Only a row with the PR_SET gate refuses it."""
    if ClientGate.PR_SET in contract.client_gates:
        refusal = check_pr_set(None)
        assert refusal is not None
        return _refuse(contract, output, refusal, gate=ClientGate.PR_SET)
    return output.status, output.summary


def _refuse(
    contract: TurnContract,
    output: AgentOutput,
    reason: str,
    *,
    gate: ClientGate | None = None,
) -> tuple[AgentQueryStatus, str]:
    """What the row declares for a refusal: send the ticket back, or fail the turn so the same
    holder retries with the reason."""
    if contract.refusal_for(gate) is GateRefusal.SEND_BACK:
        return AgentQueryStatus.REQUEST_CHANGE, f"{output.summary}\n\n{reason}"
    raise AgentRunError(
        reason,
        kind=TurnFailure.AGENT_ERROR,
        cost=output.total_cost,
        activities=list(output.activities),
        usage=output.usage,
    )
