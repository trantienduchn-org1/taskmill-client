import asyncio
import json
import os
from collections.abc import Awaitable, Callable
from contextlib import suppress
from pathlib import Path
from typing import Any

from taskmill_client.core.port.pull_request_gateway import (
    MergeOptions,
    PrCheck,
    PrReview,
    PullRequestGatewayError,
    PullRequestRef,
    PullRequestSnapshot,
)

PR_GATE_QUERY: str = (
    "query($owner:String!,$repo:String!,$number:Int!){repository(owner:$owner,name:$repo){"
    "pullRequest(number:$number){state title mergeable headRefOid "
    "closingIssuesReferences(first:10){nodes{number repository{nameWithOwner}}} "
    "latestOpinionatedReviews(first:50){nodes{author{login} state commit{oid}}} "
    "commits(last:1){nodes{commit{statusCheckRollup{contexts(first:100){nodes{"
    "__typename "
    "... on CheckRun{name status conclusion} "
    "... on StatusContext{context state}"
    "}}}}}}}}}"
)
DEFAULT_RETRY_DELAYS: tuple[float, ...] = (2.0, 4.0, 8.0)
DEFAULT_SUBPROCESS_TIMEOUT: float = 60.0


def _parse_snapshot(pr: PullRequestRef, pull: dict[str, Any]) -> PullRequestSnapshot:
    reviews: list[PrReview] = []
    for raw_review in pull.get("latestOpinionatedReviews", {}).get("nodes", []):
        if not isinstance(raw_review, dict):
            continue
        author = raw_review.get("author")
        commit = raw_review.get("commit")
        if isinstance(author, dict) and isinstance(commit, dict):
            reviews.append(
                PrReview(
                    author_login=str(author.get("login") or ""),
                    state=str(raw_review.get("state") or ""),
                    commit_oid=str(commit.get("oid") or ""),
                )
            )

    checks: list[PrCheck] = []
    commit_nodes = pull.get("commits", {}).get("nodes", [])
    if commit_nodes:
        rollup = (commit_nodes[0].get("commit") or {}).get("statusCheckRollup")
        if isinstance(rollup, dict):
            for ctx in rollup.get("contexts", {}).get("nodes", []):
                if not isinstance(ctx, dict):
                    continue
                typename = ctx.get("__typename")
                if typename == "CheckRun":
                    checks.append(
                        PrCheck(
                            name=str(ctx.get("name") or "check"),
                            status=str(ctx.get("status") or ""),
                            conclusion=str(ctx.get("conclusion") or ""),
                        )
                    )
                elif typename == "StatusContext":
                    checks.append(
                        PrCheck(
                            name=str(ctx.get("context") or "status"),
                            status="COMPLETED",
                            conclusion=str(ctx.get("state") or ""),
                        )
                    )

    closing_issues: list[str] = []
    pr_repo_full: str = f"{pr.owner}/{pr.repo}"
    raw_closing = pull.get("closingIssuesReferences")
    if isinstance(raw_closing, dict):
        for raw_issue in raw_closing.get("nodes", []):
            if not isinstance(raw_issue, dict):
                continue
            number = raw_issue.get("number")
            if not isinstance(number, int) or isinstance(number, bool):
                continue
            issue_repo = raw_issue.get("repository")
            repo_name = (
                str(issue_repo.get("nameWithOwner") or "") if isinstance(issue_repo, dict) else ""
            )
            if repo_name and repo_name != pr_repo_full:
                closing_issues.append(f"{repo_name}#{number}")
            else:
                closing_issues.append(f"#{number}")

    return PullRequestSnapshot(
        ref=pr,
        state=str(pull.get("state") or ""),
        title=str(pull.get("title") or ""),
        mergeable=str(pull.get("mergeable") or ""),
        head_oid=str(pull.get("headRefOid") or ""),
        reviews=tuple(reviews),
        checks=tuple(checks),
        closing_issues=tuple(closing_issues),
    )


class GithubPullRequestGateway:
    """Pure-I/O GitHub PR gateway backed by the `gh` CLI."""

    def __init__(
        self,
        retry_delays: tuple[float, ...] = DEFAULT_RETRY_DELAYS,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        subprocess_timeout: float = DEFAULT_SUBPROCESS_TIMEOUT,
    ) -> None:
        self._retry_delays = retry_delays
        self._sleep = sleep
        self._subprocess_timeout = subprocess_timeout

    async def fetch_pr(
        self,
        pr: PullRequestRef,
        env: dict[str, str],
        cwd: Path,
        *,
        wait_mergeable: bool = False,
    ) -> PullRequestSnapshot:
        merged_env: dict[str, str] = {**os.environ, **env}
        if not wait_mergeable:
            return _parse_snapshot(pr, await self._fetch_raw_pr(pr, merged_env, cwd))

        for delay in (*self._retry_delays, None):
            snapshot = _parse_snapshot(pr, await self._fetch_raw_pr(pr, merged_env, cwd))
            if snapshot.state != "OPEN" or snapshot.mergeable != "UNKNOWN":
                return snapshot
            if delay is None:
                raise PullRequestGatewayError(
                    f"GitHub is still computing mergeability for {pr.label}"
                )
            await self._sleep(delay)
        raise AssertionError("unreachable")  # pragma: no cover

    async def merge(
        self,
        pr: PullRequestRef,
        head_oid: str,
        title: str,
        options: MergeOptions,
        env: dict[str, str],
        cwd: Path,
    ) -> None:
        pinned_oid: str = head_oid.strip()
        if not pinned_oid:
            raise PullRequestGatewayError(
                f"gh pr merge refused on {pr.label}: head_oid is required for --match-head-commit."
            )
        merged_env: dict[str, str] = {**os.environ, **env}
        cmd: list[str] = ["gh", "pr", "merge", f"--{options.method}"]
        if options.delete_branch:
            cmd.append("--delete-branch")
        if title and options.method == "squash":
            cmd.extend(["--subject", title])
        cmd.extend(["--match-head-commit", pinned_oid, pr.url])
        try:
            process = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=cwd,
                env=merged_env,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            _, stderr = await self._communicate_with_timeout(process, f"gh pr merge on {pr.label}")
            if process.returncode != 0:
                msg = stderr.decode().strip() or f"gh pr merge exited {process.returncode}"
                if "already merged" in msg.lower():
                    return
                raise PullRequestGatewayError(f"gh pr merge failed on {pr.label}: {msg}")
        except PullRequestGatewayError:
            raise
        except OSError as error:
            raise PullRequestGatewayError(
                f"couldn't run gh pr merge on {pr.label}: {error}"
            ) from error

    async def _communicate_with_timeout(
        self,
        process: asyncio.subprocess.Process,
        description: str,
    ) -> tuple[bytes, bytes]:
        try:
            return await asyncio.wait_for(process.communicate(), timeout=self._subprocess_timeout)
        except TimeoutError as error:
            with suppress(ProcessLookupError):
                process.kill()
            await process.wait()
            raise PullRequestGatewayError(
                f"{description} timed out after {self._subprocess_timeout:g}s"
            ) from error

    async def _fetch_raw_pr(
        self, pr: PullRequestRef, env: dict[str, str], cwd: Path
    ) -> dict[str, Any]:
        try:
            process = await asyncio.create_subprocess_exec(
                "gh",
                "api",
                "graphql",
                "-f",
                f"query={PR_GATE_QUERY}",
                "-f",
                f"owner={pr.owner}",
                "-f",
                f"repo={pr.repo}",
                "-F",
                f"number={pr.number}",
                cwd=cwd,
                env=env,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await self._communicate_with_timeout(
                process, f"gh api graphql on {pr.label}"
            )
            if process.returncode != 0:
                msg = stderr.decode().strip() or f"gh api graphql exited {process.returncode}"
                raise PullRequestGatewayError(msg)
            data: dict[str, Any] = json.loads(stdout)
            pull = data["data"]["repository"]["pullRequest"]
            if not isinstance(pull, dict):
                raise ValueError("pullRequest not found")
            return pull
        except PullRequestGatewayError:
            raise
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise PullRequestGatewayError(
                f"couldn't read PR state on {pr.label}: {error}"
            ) from error
