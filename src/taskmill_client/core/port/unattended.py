from typing import Protocol

from taskmill_client.core.domain.unattended import (
    ActiveRunsSnapshot,
    ExternalIssue,
    UnattendedRun,
)


class UnattendedApiError(Exception):
    """The taskmill server rejected or failed an unattended runs API request."""


class UnattendedRunConflictError(UnattendedApiError):
    """HTTP 409 Conflict from the unattended runs API (capacity, already closed, or duplicate)."""


class IssueProvider(Protocol):
    """External issue tracker operations used by the unattended dispatcher."""

    def list_queued(self) -> list[ExternalIssue]:
        """List open queued issues in FIFO order (oldest first)."""
        ...

    def dequeue(self, source_ref: str) -> None:
        """Remove the intake queue label from the issue."""
        ...

    def mark_running(self, source_ref: str) -> None:
        """Mark the issue as actively running (and clear any prior unattended-parked label)."""
        ...

    def mark_needs_owner(self, source_ref: str, summary: str) -> None:
        """Mark the issue as needing owner attention and post a summary comment."""
        ...


class UnattendedRuntime(Protocol):
    """Local agent runtime that hosts unattended Front Agent sessions."""

    def is_running(self, session_id: str) -> bool:
        """Return True iff the conversation/session is actively running."""
        ...

    def start_session(self, prompt: str, *, title: str) -> str:
        """Spawn a fresh unattended FA session and return its opaque session_id."""
        ...

    def archive_session(self, session_id: str) -> None:
        """Archive a finished or crashed unattended FA session to hide it from the active list."""
        ...


class UnattendedRunsClient(Protocol):
    """Server HTTP API client for `/api/unattended/runs`."""

    def active(self) -> ActiveRunsSnapshot:
        """Fetch currently running unattended runs and the tenant's concurrency cap."""
        ...

    def claim(
        self,
        source_ref: str,
        title: str,
        source_url: str | None = None,
        lease_seconds: int = 600,
    ) -> UnattendedRun:
        """Claim an unattended run slot for `source_ref`."""
        ...

    def attach_session(self, run_id: int, session_id: str) -> UnattendedRun:
        """Attach `session_id` to a running unattended run."""
        ...

    def finish(self, run_id: int, status: str, summary: str) -> UnattendedRun:
        """Close a running unattended run with a terminal status and summary."""
        ...
