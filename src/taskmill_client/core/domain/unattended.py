import re
from dataclasses import dataclass
from datetime import UTC, datetime

_REPO_PATTERN: re.Pattern[str] = re.compile(r"^[a-z0-9][a-z0-9-]*/[a-z0-9._-]+$")
_GITHUB_SOURCE_REF_PATTERN: re.Pattern[str] = re.compile(
    r"^github:([a-z0-9][a-z0-9-]*/[a-z0-9._-]+)#([1-9][0-9]*)$"
)


def format_github_source_ref(repo: str, number: int) -> str:
    """Format a canonical lowercase `github:<owner>/<repo>#<number>` source reference."""
    normalized: str = repo.strip().lower()
    if not _REPO_PATTERN.fullmatch(normalized):
        raise ValueError(f"invalid GitHub repo {repo!r}: expected '<owner>/<repo>'")
    if isinstance(number, bool) or number <= 0:
        raise ValueError(f"invalid GitHub issue number {number!r}: must be a positive integer")
    return f"github:{normalized}#{number}"


def parse_github_source_ref(source_ref: str) -> tuple[str, int]:
    """Parse canonical `github:<owner>/<repo>#<number>` into `(repo, number)`."""
    match = _GITHUB_SOURCE_REF_PATTERN.fullmatch(source_ref)
    if match is None:
        raise ValueError(
            f"source_ref must be canonical 'github:<owner>/<repo>#<number>', got {source_ref!r}"
        )
    return match.group(1), int(match.group(2))


def parse_iso_timestamp(value: str) -> datetime:
    """Parse an ISO-8601 timestamp into a timezone-aware UTC datetime."""
    parsed: datetime = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


@dataclass(frozen=True)
class ExternalIssue:
    """An external issue candidate returned by an issue provider."""

    source_ref: str
    title: str
    source_url: str
    created_at: str


@dataclass(frozen=True)
class UnattendedRun:
    """A server-tracked unattended run for an external issue (ADR 0044)."""

    id: int
    source_ref: str
    title: str
    status: str
    started_at: str
    lease_expires_at: str
    source_url: str | None = None
    plan_key: str | None = None
    session_id: str | None = None
    summary: str | None = None
    finished_at: str | None = None


@dataclass(frozen=True)
class ActiveRunsSnapshot:
    """Current running unattended runs and the tenant's concurrency cap."""

    runs: tuple[UnattendedRun, ...]
    max_parallel: int
