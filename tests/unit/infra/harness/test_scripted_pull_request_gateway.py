from pathlib import Path

from taskmill_client.core.port.pull_request_gateway import MergeOptions, PullRequestRef
from taskmill_client.core.service.harness.post_turn_merge import check_pr_green
from taskmill_client.infra.harness.scripted_pull_request_gateway import (
    NO_COMMIT,
    ScriptedPullRequestGateway,
)

PR: PullRequestRef = PullRequestRef("example", "repo", 7, "https://github.com/example/repo/pull/7")


async def test_should_report_any_pull_request_as_open_mergeable_and_green() -> None:
    snapshot = await ScriptedPullRequestGateway().fetch_pr(PR, {}, Path("."), wait_mergeable=True)

    assert (snapshot.ref, snapshot.state, snapshot.head_oid) == (PR, "OPEN", NO_COMMIT)
    assert check_pr_green(snapshot) is None


async def test_should_merge_nothing_and_raise_nothing() -> None:
    await ScriptedPullRequestGateway().merge(PR, NO_COMMIT, "title", MergeOptions(), {}, Path("."))
