from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

from taskmill_client.core.domain.ticket import PULL_REQUEST_URL

type MergeMethod = Literal["squash", "merge", "rebase"]


class PullRequestGatewayError(Exception):
    """Raised on transient GitHub/CLI or merge errors from a PullRequestGateway."""


@dataclass(frozen=True)
class PullRequestRef:
    """Parsed GitHub pull request reference."""

    owner: str
    repo: str
    number: int
    url: str

    @property
    def label(self) -> str:
        return f"{self.owner}/{self.repo}#{self.number}"

    @classmethod
    def parse(cls, pr_url: str) -> "PullRequestRef | None":
        cleaned: str = pr_url.strip()
        match = PULL_REQUEST_URL.fullmatch(cleaned)
        if match is None:
            return None
        owner, repo, number = match.groups()
        return cls(owner=owner, repo=repo, number=int(number), url=cleaned)


@dataclass(frozen=True)
class PrReview:
    """Latest opinionated review by an author on a pull request."""

    author_login: str
    state: str
    commit_oid: str


@dataclass(frozen=True)
class PrCheck:
    """Normalized CI check run or commit status on a pull request's head commit."""

    name: str
    status: str
    conclusion: str


@dataclass(frozen=True)
class PullRequestSnapshot:
    """Read-only snapshot of a pull request fetched from the hosting platform."""

    ref: PullRequestRef
    state: str
    title: str
    mergeable: str
    head_oid: str
    reviews: tuple[PrReview, ...]
    checks: tuple[PrCheck, ...]
    closing_issues: tuple[str, ...] = ()


@dataclass(frozen=True)
class MergeOptions:
    """Client-owned pull request merge settings."""

    method: MergeMethod = "squash"
    delete_branch: bool = True


class PullRequestGateway(Protocol):
    """Pure-I/O pull request gateway: fetches PR snapshots and executes merges."""

    async def fetch_pr(
        self,
        pr: PullRequestRef,
        env: dict[str, str],
        cwd: Path,
        *,
        wait_mergeable: bool = False,
    ) -> PullRequestSnapshot:
        """Fetch current PR state, reviews, and head-commit checks. When `wait_mergeable` is
        True, retry locally while GitHub is still computing mergeability (`UNKNOWN`). Raise
        `PullRequestGatewayError` on transient CLI/API/timeout errors."""
        ...

    async def merge(
        self,
        pr: PullRequestRef,
        head_oid: str,
        title: str,
        options: MergeOptions,
        env: dict[str, str],
        cwd: Path,
    ) -> None:
        """Idempotently merge `pr` according to `options`, pinning `--match-head-commit` to
        the required non-empty `head_oid`. Raise `PullRequestGatewayError` when `head_oid` is
        empty or on CLI/merge/timeout errors."""
        ...
