from typing import Any, cast

import pytest

from taskmill_client.infra.harness.claude_policy import block_direct_merge


@pytest.mark.parametrize(
    "command",
    [
        "gh pr merge https://github.com/org/repo/pull/12 --squash",
        "sh -c 'gh pr merge 12'",
        "gh api -X PUT repos/org/repo/pulls/12/merge",
        (
            "gh api graphql -f query="
            "'mutation { mergePullRequest(input:{pullRequestId:\"x\"}) { clientMutationId } }'"
        ),
        "curl -X PUT https://api.github.com/repos/org/repo/pulls/12/merge",
        "git push origin main",
        "git push origin HEAD:main",
        "git push origin master --force",
        "git -C TM-42/worktree push origin main",
        "git push origin refs/heads/main",
    ],
)
async def test_block_direct_merge_denies_bypass_commands(command: str) -> None:
    hook = block_direct_merge()
    res = cast(
        dict[str, Any],
        await hook(cast(Any, {"tool_input": {"command": command}}), None, cast(Any, {})),
    )
    assert res["hookSpecificOutput"]["permissionDecision"] == "deny"


@pytest.mark.parametrize(
    "command",
    [
        "gh pr create --title 'feat: x' --body 'y'",
        "gh pr view https://github.com/org/repo/pull/12 --json mergeable,reviews",
        "git push -u origin feat/tm-42",
        "git push -u origin fix/main-menu",
        "git push origin docs/update-master-plan",
        "git -C TM-42/worktree fetch origin main",
    ],
)
async def test_block_direct_merge_allows_normal_commands(command: str) -> None:
    hook = block_direct_merge()
    res = await hook(cast(Any, {"tool_input": {"command": command}}), None, cast(Any, {}))
    assert res == {}
