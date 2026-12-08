from datetime import UTC, datetime, timedelta

from taskmill_client.core.domain.unattended import (
    ActiveRunsSnapshot,
    ExternalIssue,
    UnattendedRun,
)
from taskmill_client.core.port.unattended import UnattendedApiError
from taskmill_client.core.service.unattended_dispatcher_service import (
    UnattendedDispatcherService,
    UnattendedTickAction,
    format_session_title,
)

NOW = datetime(2026, 11, 28, 12, 0, 0, tzinfo=UTC)


def test_format_session_title_includes_github_number_or_falls_back() -> None:
    assert (
        format_session_title("github:acme/widget#123", "Fix login")
        == "[Unattended][#123] Fix login"
    )
    assert format_session_title("jira:PROJ-9", "Fix login") == "[Unattended] Fix login"


def test_archive_failure_does_not_block_crash_reconciliation_and_attach_failure_archives() -> None:
    crashed_run = UnattendedRun(
        id=8,
        source_ref="github:acme/widget#10",
        title="Fix bug",
        status="running",
        started_at=(NOW - timedelta(minutes=150)).isoformat(),
        lease_expires_at=(NOW - timedelta(minutes=1)).isoformat(),
        source_url="https://github.com/acme/widget/issues/10",
        session_id="s8",
    )
    claimed_run = UnattendedRun(
        id=99,
        source_ref="github:acme/widget#66",
        title="Add widget",
        status="running",
        started_at=NOW.isoformat(),
        lease_expires_at=(NOW + timedelta(minutes=10)).isoformat(),
        source_url="https://github.com/acme/widget/issues/66",
        session_id=None,
    )

    class _Runs:
        def active(self) -> ActiveRunsSnapshot:
            return ActiveRunsSnapshot(runs=(crashed_run,), max_parallel=1)

        def claim(
            self,
            source_ref: str,
            title: str,
            source_url: str | None = None,
            lease_seconds: int = 600,
        ) -> UnattendedRun:
            return claimed_run

        def attach_session(self, run_id: int, session_id: str) -> UnattendedRun:
            raise UnattendedApiError("patch failed")

        def finish(self, run_id: int, status: str, summary: str) -> UnattendedRun:
            return crashed_run

    class _Issues:
        def __init__(self) -> None:
            self.marked: list[str] = []

        def list_queued(self) -> list[ExternalIssue]:
            return [
                ExternalIssue(
                    source_ref="github:acme/widget#66",
                    title="Add widget",
                    source_url="https://github.com/acme/widget/issues/66",
                    created_at="2026-11-28T10:00:00+00:00",
                )
            ]

        def dequeue(self, source_ref: str) -> None:
            return None

        def mark_running(self, source_ref: str) -> None:
            return None

        def mark_needs_owner(self, source_ref: str, summary: str) -> None:
            self.marked.append(source_ref)

    class _Runtime:
        def __init__(self) -> None:
            self.archived: list[str] = []

        def is_running(self, session_id: str) -> bool:
            return False

        def start_session(self, prompt: str, *, title: str) -> str:
            return "conv-66"

        def archive_session(self, session_id: str) -> None:
            self.archived.append(session_id)
            raise RuntimeError("archive failed")

    issues = _Issues()
    runtime = _Runtime()
    svc = UnattendedDispatcherService(_Runs(), issues, runtime, now_fn=lambda: NOW)
    result = svc.tick()

    assert result.action is UnattendedTickAction.LAUNCH_FAILED
    assert runtime.archived == ["s8", "conv-66"]
    assert issues.marked == ["github:acme/widget#10", "github:acme/widget#66"]
