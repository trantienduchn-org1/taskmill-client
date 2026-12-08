import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from taskmill_client.core.port.pull_request_gateway import (
    MergeOptions,
    PrCheck,
    PrReview,
    PullRequestGatewayError,
    PullRequestRef,
    PullRequestSnapshot,
)
from taskmill_client.infra.harness.github_pr_gateway import GithubPullRequestGateway

PR_REF = PullRequestRef(
    owner="org", repo="repo", number=42, url="https://github.com/org/repo/pull/42"
)


def _fake_process(returncode: int, stdout: bytes = b"", stderr: bytes = b"") -> AsyncMock:
    proc = AsyncMock()
    proc.returncode = returncode
    proc.communicate = AsyncMock(return_value=(stdout, stderr))
    proc.kill = MagicMock()
    proc.wait = AsyncMock(return_value=returncode)
    return proc


def _hanging_process() -> AsyncMock:
    async def _hang() -> tuple[bytes, bytes]:
        await asyncio.Future()
        return b"", b""  # pragma: no cover

    proc = AsyncMock()
    proc.returncode = None
    proc.communicate = AsyncMock(side_effect=_hang)
    proc.kill = MagicMock()
    proc.wait = AsyncMock(return_value=-9)
    return proc


def _pr_payload(
    *,
    state: str = "OPEN",
    title: str = "feat(harness): add gate",
    mergeable: str = "MERGEABLE",
    head_oid: str = "abc1234",
    reviews: list[dict[str, object]] | None = None,
    ci_contexts: list[dict[str, object]] | None = None,
    closing_issues: list[dict[str, object]] | None = None,
) -> dict[str, object]:
    rollup = {"contexts": {"nodes": ci_contexts}} if ci_contexts is not None else None
    return {
        "data": {
            "repository": {
                "pullRequest": {
                    "state": state,
                    "title": title,
                    "mergeable": mergeable,
                    "headRefOid": head_oid,
                    "closingIssuesReferences": {"nodes": closing_issues or []},
                    "latestOpinionatedReviews": {"nodes": reviews or []},
                    "commits": {"nodes": [{"commit": {"statusCheckRollup": rollup}}]},
                }
            }
        }
    }


async def test_fetch_pr_parses_snapshot_reviews_and_checks(tmp_path: Path) -> None:
    payload = _pr_payload(
        state="OPEN",
        title="feat: pure gateway",
        mergeable="MERGEABLE",
        head_oid="abc1234",
        reviews=[
            {"author": {"login": "qa-bot"}, "state": "APPROVED", "commit": {"oid": "abc1234"}}
        ],
        ci_contexts=[
            {
                "__typename": "CheckRun",
                "name": "lint",
                "status": "COMPLETED",
                "conclusion": "SUCCESS",
            },
            {"__typename": "StatusContext", "context": "deploy", "state": "PENDING"},
        ],
        closing_issues=[
            {"number": 596, "repository": {"nameWithOwner": "org/repo"}},
            {"number": 12, "repository": {"nameWithOwner": "other/repo"}},
        ],
    )
    proc = _fake_process(0, stdout=json.dumps(payload).encode())
    with patch("asyncio.create_subprocess_exec", return_value=proc) as mock_exec:
        snapshot = await GithubPullRequestGateway().fetch_pr(PR_REF, {"GH_TOKEN": "t"}, tmp_path)

    assert snapshot == PullRequestSnapshot(
        ref=PR_REF,
        state="OPEN",
        title="feat: pure gateway",
        mergeable="MERGEABLE",
        head_oid="abc1234",
        reviews=(PrReview(author_login="qa-bot", state="APPROVED", commit_oid="abc1234"),),
        checks=(
            PrCheck(name="lint", status="COMPLETED", conclusion="SUCCESS"),
            PrCheck(name="deploy", status="COMPLETED", conclusion="PENDING"),
        ),
        closing_issues=("#596", "other/repo#12"),
    )
    assert mock_exec.call_args.kwargs["stdin"] is asyncio.subprocess.DEVNULL


async def test_fetch_pr_retries_when_wait_mergeable_and_unknown_then_succeeds(
    tmp_path: Path,
) -> None:
    unknown = _pr_payload(mergeable="UNKNOWN")
    mergeable = _pr_payload(mergeable="MERGEABLE")
    sleep_mock = AsyncMock()
    with patch(
        "asyncio.create_subprocess_exec",
        side_effect=[
            _fake_process(0, stdout=json.dumps(unknown).encode()),
            _fake_process(0, stdout=json.dumps(mergeable).encode()),
        ],
    ):
        gate = GithubPullRequestGateway(retry_delays=(0.01, 0.02), sleep=sleep_mock)
        snapshot = await gate.fetch_pr(PR_REF, {"GH_TOKEN": "t"}, tmp_path, wait_mergeable=True)

    assert snapshot.mergeable == "MERGEABLE"
    sleep_mock.assert_awaited_once_with(0.01)


async def test_fetch_pr_does_not_retry_unknown_when_wait_mergeable_is_false(
    tmp_path: Path,
) -> None:
    unknown = _pr_payload(mergeable="UNKNOWN")
    sleep_mock = AsyncMock()
    with patch(
        "asyncio.create_subprocess_exec",
        return_value=_fake_process(0, stdout=json.dumps(unknown).encode()),
    ) as mock_exec:
        gate = GithubPullRequestGateway(retry_delays=(0.01, 0.02), sleep=sleep_mock)
        snapshot = await gate.fetch_pr(PR_REF, {"GH_TOKEN": "t"}, tmp_path, wait_mergeable=False)

    assert snapshot.mergeable == "UNKNOWN"
    assert mock_exec.call_count == 1
    sleep_mock.assert_not_called()


async def test_fetch_pr_raises_gateway_error_when_mergeable_stays_unknown(tmp_path: Path) -> None:
    unknown = _pr_payload(mergeable="UNKNOWN")
    sleep_mock = AsyncMock()
    with patch(
        "asyncio.create_subprocess_exec",
        side_effect=[
            _fake_process(0, stdout=json.dumps(unknown).encode()),
            _fake_process(0, stdout=json.dumps(unknown).encode()),
            _fake_process(0, stdout=json.dumps(unknown).encode()),
        ],
    ):
        gate = GithubPullRequestGateway(retry_delays=(0.01, 0.02), sleep=sleep_mock)
        with pytest.raises(PullRequestGatewayError, match="computing mergeability"):
            await gate.fetch_pr(PR_REF, {"GH_TOKEN": "t"}, tmp_path, wait_mergeable=True)


async def test_fetch_pr_timeout_kills_process_and_raises_gateway_error(tmp_path: Path) -> None:
    proc = _hanging_process()
    with patch("asyncio.create_subprocess_exec", return_value=proc):
        gate = GithubPullRequestGateway(subprocess_timeout=0.01)
        with pytest.raises(PullRequestGatewayError, match="timed out"):
            await gate.fetch_pr(PR_REF, {"GH_TOKEN": "t"}, tmp_path)

    proc.kill.assert_called_once()
    proc.wait.assert_awaited_once()


async def test_merge_runs_directly_without_second_graphql_fetch(tmp_path: Path) -> None:
    with patch(
        "asyncio.create_subprocess_exec",
        return_value=_fake_process(0),
    ) as mock_exec:
        gate = GithubPullRequestGateway()
        await gate.merge(
            PR_REF,
            "abc1234",
            "feat(harness): add gate",
            MergeOptions(method="rebase", delete_branch=False),
            {"GH_TOKEN": "t"},
            tmp_path,
        )

    assert mock_exec.call_count == 1
    merge_cmd = mock_exec.call_args.args
    assert merge_cmd[:3] == ("gh", "pr", "merge")
    assert "--rebase" in merge_cmd
    assert "--delete-branch" not in merge_cmd
    assert "--subject" not in merge_cmd
    assert merge_cmd[merge_cmd.index("--match-head-commit") + 1] == "abc1234"
    assert merge_cmd[-1] == PR_REF.url
    assert mock_exec.call_args.kwargs["stdin"] is asyncio.subprocess.DEVNULL


async def test_merge_squash_passes_subject_and_delete_branch(tmp_path: Path) -> None:
    with patch(
        "asyncio.create_subprocess_exec",
        return_value=_fake_process(0),
    ) as mock_exec:
        await GithubPullRequestGateway().merge(
            PR_REF,
            "old_sha",
            "feat: title",
            MergeOptions(method="squash", delete_branch=True),
            {"GH_TOKEN": "t"},
            tmp_path,
        )

    merge_cmd = mock_exec.call_args.args
    assert "--squash" in merge_cmd
    assert "--delete-branch" in merge_cmd
    assert merge_cmd[merge_cmd.index("--subject") + 1] == "feat: title"
    assert merge_cmd[merge_cmd.index("--match-head-commit") + 1] == "old_sha"


async def test_merge_timeout_kills_process_and_retry_succeeds_when_already_merged(
    tmp_path: Path,
) -> None:
    hanging_merge = _hanging_process()
    already_merged = _fake_process(1, stderr=b"GraphQL: Pull request #42 was already merged")
    with patch(
        "asyncio.create_subprocess_exec",
        side_effect=[hanging_merge, already_merged],
    ):
        gate = GithubPullRequestGateway(subprocess_timeout=0.01)
        with pytest.raises(PullRequestGatewayError, match="timed out"):
            await gate.merge(
                PR_REF, "abc1234", "title", MergeOptions(), {"GH_TOKEN": "t"}, tmp_path
            )
        hanging_merge.kill.assert_called_once()
        hanging_merge.wait.assert_awaited_once()

        await gate.merge(PR_REF, "abc1234", "title", MergeOptions(), {"GH_TOKEN": "t"}, tmp_path)


@pytest.mark.parametrize("ci_contexts", [None, []])
async def test_fetch_pr_parses_none_or_empty_status_check_rollup_as_empty_checks(
    tmp_path: Path, ci_contexts: list[dict[str, object]] | None
) -> None:
    payload = _pr_payload(ci_contexts=ci_contexts)
    proc = _fake_process(0, stdout=json.dumps(payload).encode())
    with patch("asyncio.create_subprocess_exec", return_value=proc):
        snapshot = await GithubPullRequestGateway().fetch_pr(PR_REF, {"GH_TOKEN": "t"}, tmp_path)

    assert snapshot.checks == ()


@pytest.mark.parametrize("head_oid", ["", "   "])
async def test_merge_requires_non_empty_head_oid_without_spawning_gh(
    tmp_path: Path, head_oid: str
) -> None:
    with patch("asyncio.create_subprocess_exec") as mock_exec:
        with pytest.raises(PullRequestGatewayError, match="head_oid is required"):
            await GithubPullRequestGateway().merge(
                PR_REF, head_oid, "title", MergeOptions(), {"GH_TOKEN": "t"}, tmp_path
            )

    mock_exec.assert_not_called()
