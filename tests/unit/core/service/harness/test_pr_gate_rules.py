from taskmill_client.core.domain.harness import ClientGate
from taskmill_client.core.port.pull_request_gateway import (
    PrCheck,
    PrReview,
    PullRequestRef,
    PullRequestSnapshot,
)
from taskmill_client.core.service.harness.post_turn_merge import (
    check_pr_approvals,
    check_pr_green,
    check_pr_set,
    evaluate_pr_gates,
)

PR_URL = "https://github.com/org/repo/pull/1"
PR_REF = PullRequestRef(owner="org", repo="repo", number=1, url=PR_URL)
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


def test_check_pr_set_requires_non_empty_url() -> None:
    assert check_pr_set(PR_URL) is None
    for blank in (None, "", "   "):
        refusal = check_pr_set(blank)
        assert refusal is not None
        assert "set_pr" in refusal


def test_check_pr_green_passes_for_merged_pr_and_when_all_checks_green() -> None:
    assert check_pr_green(_snapshot(state="MERGED", mergeable="CONFLICTING", checks=())) is None
    pending = check_pr_green(_snapshot(checks=()))
    assert pending is not None and "no status checks reported" in pending
    green = _snapshot(
        checks=(
            PrCheck(name="lint", status="COMPLETED", conclusion="SUCCESS"),
            PrCheck(name="skip", status="COMPLETED", conclusion="SKIPPED"),
            PrCheck(name="neutral", status="COMPLETED", conclusion="NEUTRAL"),
        )
    )
    assert check_pr_green(green) is None


def test_check_pr_green_refuses_conflicts_unmergeable_and_failing_checks() -> None:
    conflict = check_pr_green(_snapshot(mergeable="CONFLICTING"))
    assert conflict is not None and "CONFLICTING" in conflict

    unmergeable = check_pr_green(_snapshot(mergeable="UNKNOWN"))
    assert unmergeable is not None and "not mergeable (UNKNOWN)" in unmergeable

    bad_ci = check_pr_green(
        _snapshot(
            checks=(
                PrCheck(name="lint", status="COMPLETED", conclusion="SUCCESS"),
                PrCheck(name="test", status="COMPLETED", conclusion="FAILURE"),
                PrCheck(name="build", status="IN_PROGRESS", conclusion=""),
                PrCheck(name="deploy", status="COMPLETED", conclusion="PENDING"),
            )
        )
    )
    assert bad_ci is not None
    assert "test (FAILURE)" in bad_ci
    assert "build (IN_PROGRESS)" in bad_ci
    assert "deploy (PENDING)" in bad_ci
    assert "lint" not in bad_ci


def test_check_pr_green_refuses_closing_issue_references_unless_already_merged() -> None:
    refusal = check_pr_green(_snapshot(closing_issues=("#596", "other/repo#12")))
    assert refusal is not None
    assert "#596" in refusal
    assert "other/repo#12" in refusal
    assert "Ref #N" in refusal

    assert check_pr_green(_snapshot(state="MERGED", closing_issues=("#596",))) is None


def test_check_pr_approvals_requires_approved_on_current_head_oid() -> None:
    stale = _snapshot(
        head_oid="new1234",
        reviews=(PrReview(author_login="qa-bot", state="APPROVED", commit_oid="old0000"),),
    )
    refusal = check_pr_approvals(stale, ["qa-bot"])
    assert refusal is not None
    assert "qa-bot" in refusal
    assert "new1234" in refusal

    fresh = _snapshot(
        head_oid="abc1234",
        reviews=(
            PrReview(author_login="qa-bot", state="APPROVED", commit_oid="abc1234"),
            PrReview(author_login="rev-bot", state="APPROVED", commit_oid="abc1234"),
        ),
    )
    assert check_pr_approvals(fresh, ["qa-bot", "rev-bot"]) is None
    assert check_pr_approvals(_snapshot(), []) is None


def test_evaluate_pr_gates_should_return_gate_and_reason_or_none() -> None:
    # Setup & Execute
    closed = evaluate_pr_gates(_snapshot(state="CLOSED"), [ClientGate.PR_GREEN], [], [])
    role_first = evaluate_pr_gates(
        _snapshot(mergeable="CONFLICTING"),
        [ClientGate.PR_ROLE_APPROVED, ClientGate.PR_GREEN],
        ["qa-bot"],
        [],
    )
    green_fail = evaluate_pr_gates(
        _snapshot(mergeable="CONFLICTING"),
        [ClientGate.PR_GREEN],
        [],
        [],
    )
    passing = evaluate_pr_gates(_snapshot(), [ClientGate.PR_GREEN], [], [])

    # Assert
    assert closed is not None
    assert closed[0] is None
    assert "CLOSED" in closed[1]

    assert role_first is not None
    assert role_first[0] is ClientGate.PR_ROLE_APPROVED
    assert "qa-bot hasn't approved" in role_first[1]

    assert green_fail is not None
    assert green_fail[0] is ClientGate.PR_GREEN
    assert "CONFLICTING" in green_fail[1]

    assert passing is None
