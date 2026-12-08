from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from taskmill_client.core.domain.unattended import (
    ActiveRunsSnapshot,
    ExternalIssue,
    UnattendedRun,
    format_github_source_ref,
    parse_github_source_ref,
)
from taskmill_client.core.port.unattended import (
    UnattendedApiError,
    UnattendedRunConflictError,
)
from taskmill_client.core.service.unattended_dispatcher_service import (
    UnattendedDispatcherService,
    UnattendedTickAction,
)

NOW = datetime(2026, 11, 28, 12, 0, 0, tzinfo=UTC)


def _iso(dt: datetime) -> str:
    return dt.isoformat()


def _make_run(
    run_id: int = 1,
    *,
    source_ref: str = "github:acme/widget#10",
    title: str = "Fix bug",
    status: str = "running",
    started_ago_minutes: int = 5,
    lease_offset_minutes: int = 5,
    source_url: str | None = "https://github.com/acme/widget/issues/10",
    plan_key: str | None = None,
    session_id: str | None = "conv-1",
) -> UnattendedRun:
    return UnattendedRun(
        id=run_id,
        source_ref=source_ref,
        title=title,
        status=status,
        started_at=_iso(NOW - timedelta(minutes=started_ago_minutes)),
        lease_expires_at=_iso(NOW + timedelta(minutes=lease_offset_minutes)),
        source_url=source_url,
        plan_key=plan_key,
        session_id=session_id,
    )


def _make_issue(
    number: int = 42,
    *,
    repo: str = "acme/widget",
    title: str = "Add widget",
    created_at: str = "2026-11-28T10:00:00+00:00",
) -> ExternalIssue:
    return ExternalIssue(
        source_ref=format_github_source_ref(repo, number),
        title=title,
        source_url=f"https://github.com/{repo}/issues/{number}",
        created_at=created_at,
    )


class FakeRunsClient:
    def __init__(
        self,
        *,
        active_runs: list[UnattendedRun] | None = None,
        max_parallel: int = 1,
        claim_result: UnattendedRun | Exception | None = None,
        finish_errors: dict[int, Exception] | None = None,
        attach_error: Exception | None = None,
    ) -> None:
        self._active_runs = tuple(active_runs or [])
        self._max_parallel = max_parallel
        self._claim_result = claim_result
        self._finish_errors = finish_errors or {}
        self._attach_error = attach_error
        self.calls: list[tuple[str, Any]] = []

    def active(self) -> ActiveRunsSnapshot:
        self.calls.append(("active", None))
        return ActiveRunsSnapshot(runs=self._active_runs, max_parallel=self._max_parallel)

    def claim(
        self,
        source_ref: str,
        title: str,
        source_url: str | None = None,
        lease_seconds: int = 600,
    ) -> UnattendedRun:
        self.calls.append(("claim", (source_ref, title, source_url, lease_seconds)))
        if isinstance(self._claim_result, Exception):
            raise self._claim_result
        if self._claim_result is not None:
            return self._claim_result
        return _make_run(
            run_id=99,
            source_ref=source_ref,
            title=title,
            source_url=source_url,
            session_id=None,
        )

    def attach_session(self, run_id: int, session_id: str) -> UnattendedRun:
        self.calls.append(("attach_session", (run_id, session_id)))
        if self._attach_error is not None:
            raise self._attach_error
        return _make_run(run_id=run_id, session_id=session_id)

    def finish(self, run_id: int, status: str, summary: str) -> UnattendedRun:
        self.calls.append(("finish", (run_id, status, summary)))
        if run_id in self._finish_errors:
            raise self._finish_errors[run_id]
        return _make_run(run_id=run_id, status=status)


class FakeIssueProvider:
    def __init__(
        self,
        queued: list[ExternalIssue] | None = None,
        *,
        mark_running_error: Exception | None = None,
    ) -> None:
        self._queued = list(queued or [])
        self._mark_running_error = mark_running_error
        self.calls: list[tuple[str, Any]] = []

    def list_queued(self) -> list[ExternalIssue]:
        self.calls.append(("list_queued", None))
        return list(self._queued)

    def dequeue(self, source_ref: str) -> None:
        self.calls.append(("dequeue", source_ref))

    def mark_running(self, source_ref: str) -> None:
        self.calls.append(("mark_running", source_ref))
        if self._mark_running_error is not None:
            raise self._mark_running_error

    def mark_needs_owner(self, source_ref: str, summary: str) -> None:
        self.calls.append(("mark_needs_owner", (source_ref, summary)))


class FakeRuntime:
    def __init__(
        self,
        *,
        running_sessions: set[str] | None = None,
        next_session_id: str = "conv-new",
        start_error: Exception | None = None,
        archive_error: Exception | None = None,
    ) -> None:
        self._running = set(running_sessions or set())
        self._next_session_id = next_session_id
        self._start_error = start_error
        self._archive_error = archive_error
        self.checked_sessions: list[str] = []
        self.started_sessions: list[tuple[str, str]] = []
        self.archived_sessions: list[str] = []

    def is_running(self, session_id: str) -> bool:
        self.checked_sessions.append(session_id)
        return session_id in self._running

    def start_session(self, prompt: str, *, title: str) -> str:
        self.started_sessions.append((prompt, title))
        if self._start_error is not None:
            raise self._start_error
        return self._next_session_id

    def archive_session(self, session_id: str) -> None:
        self.archived_sessions.append(session_id)
        if self._archive_error is not None:
            raise self._archive_error


def test_source_ref_format_and_parse_roundtrip() -> None:
    ref = format_github_source_ref("Acme/Widget.Core", 123)
    assert ref == "github:acme/widget.core#123"
    assert parse_github_source_ref(ref) == ("acme/widget.core", 123)

    with pytest.raises(ValueError):
        format_github_source_ref("not-a-repo", 1)
    with pytest.raises(ValueError):
        format_github_source_ref("acme/widget", 0)
    with pytest.raises(ValueError):
        parse_github_source_ref("github:Acme/Widget#1")


def test_idle_fast_path_makes_zero_github_calls_when_at_capacity() -> None:
    runs = FakeRunsClient(active_runs=[_make_run(1, lease_offset_minutes=5)], max_parallel=1)
    issues = FakeIssueProvider(queued=[_make_issue(42)])
    runtime = FakeRuntime()

    svc = UnattendedDispatcherService(runs, issues, runtime, now_fn=lambda: NOW)
    result = svc.tick()

    assert result.action is UnattendedTickAction.IDLE_AT_CAPACITY
    assert result.crashed_run_ids == ()
    assert issues.calls == []
    assert runtime.checked_sessions == []


def test_idle_empty_queue_returns_idle() -> None:
    runs = FakeRunsClient(active_runs=[], max_parallel=1)
    issues = FakeIssueProvider(queued=[])
    runtime = FakeRuntime()

    svc = UnattendedDispatcherService(runs, issues, runtime, now_fn=lambda: NOW)
    result = svc.tick()

    assert result.action is UnattendedTickAction.IDLE_EMPTY_QUEUE
    assert [name for name, _ in issues.calls] == ["list_queued"]


def test_lease_expired_and_running_session_stays_healthy_spike_s1() -> None:
    runs = FakeRunsClient(
        active_runs=[
            _make_run(1, started_ago_minutes=20, lease_offset_minutes=-2, session_id="s1")
        ],
        max_parallel=1,
    )
    issues = FakeIssueProvider(queued=[_make_issue(42)])
    runtime = FakeRuntime(running_sessions={"s1"})

    svc = UnattendedDispatcherService(runs, issues, runtime, now_fn=lambda: NOW)
    result = svc.tick()

    assert result.action is UnattendedTickAction.IDLE_AT_CAPACITY
    assert runtime.checked_sessions == ["s1"]
    assert issues.calls == []
    assert all(name != "finish" for name, _ in runs.calls)


def test_lease_expired_and_non_running_session_crashes_and_frees_capacity() -> None:
    runs = FakeRunsClient(
        active_runs=[
            _make_run(7, started_ago_minutes=20, lease_offset_minutes=-1, session_id="s7")
        ],
        max_parallel=1,
    )
    issues = FakeIssueProvider(queued=[_make_issue(42)])
    runtime = FakeRuntime(running_sessions=set(), next_session_id="conv-42")

    svc = UnattendedDispatcherService(runs, issues, runtime, now_fn=lambda: NOW)
    result = svc.tick()

    assert result.action is UnattendedTickAction.CLAIMED_AND_STARTED
    assert result.crashed_run_ids == (7,)
    assert result.started_run_id == 99
    assert result.session_id == "conv-42"
    assert ("finish", (7, "crashed", runs.calls[1][1][2])) == runs.calls[1]
    assert runtime.archived_sessions == ["s7"]
    assert issues.calls[0][0] == "mark_needs_owner"
    assert issues.calls[0][1][0] == "github:acme/widget#10"


def test_max_run_age_exceeded_crashes_even_when_session_is_running() -> None:
    runs = FakeRunsClient(
        active_runs=[
            _make_run(3, started_ago_minutes=121, lease_offset_minutes=5, session_id="s-stuck")
        ],
        max_parallel=1,
    )
    issues = FakeIssueProvider(queued=[])
    runtime = FakeRuntime(running_sessions={"s-stuck"})

    svc = UnattendedDispatcherService(
        runs, issues, runtime, max_run_age_minutes=120, now_fn=lambda: NOW
    )
    result = svc.tick()

    assert result.action is UnattendedTickAction.IDLE_EMPTY_QUEUE
    assert result.crashed_run_ids == (3,)
    assert runtime.checked_sessions == []
    assert any(
        name == "finish" and args[0] == 3 and args[1] == "crashed" for name, args in runs.calls
    )
    assert issues.calls[0][0] == "mark_needs_owner"


def test_missing_session_id_past_lease_expiry_crashes_run() -> None:
    runs = FakeRunsClient(
        active_runs=[
            _make_run(4, started_ago_minutes=15, lease_offset_minutes=-1, session_id=None)
        ],
        max_parallel=1,
    )
    issues = FakeIssueProvider(queued=[])
    runtime = FakeRuntime()

    svc = UnattendedDispatcherService(runs, issues, runtime, now_fn=lambda: NOW)
    result = svc.tick()

    assert result.action is UnattendedTickAction.IDLE_EMPTY_QUEUE
    assert result.crashed_run_ids == (4,)
    assert runtime.checked_sessions == []
    assert issues.calls[0][0] == "mark_needs_owner"


def test_finish_conflict_409_during_reconcile_skips_mark_needs_owner() -> None:
    runs = FakeRunsClient(
        active_runs=[
            _make_run(5, started_ago_minutes=150, lease_offset_minutes=-1, session_id="s5")
        ],
        max_parallel=1,
        finish_errors={5: UnattendedRunConflictError("already closed")},
    )
    issues = FakeIssueProvider(queued=[])
    runtime = FakeRuntime()

    svc = UnattendedDispatcherService(runs, issues, runtime, now_fn=lambda: NOW)
    result = svc.tick()

    assert result.action is UnattendedTickAction.IDLE_EMPTY_QUEUE
    assert result.crashed_run_ids == ()
    assert all(name != "mark_needs_owner" for name, _ in issues.calls)


@pytest.mark.parametrize(
    "claim_error",
    [UnattendedRunConflictError("already completed"), UnattendedApiError("server 500")],
)
def test_rule_a_dequeues_before_claim_and_marks_needs_owner_on_claim_failure(
    claim_error: Exception,
) -> None:
    events: list[str] = []

    class OrderedRuns(FakeRunsClient):
        def claim(
            self,
            source_ref: str,
            title: str,
            source_url: str | None = None,
            lease_seconds: int = 600,
        ) -> UnattendedRun:
            events.append("claim")
            return super().claim(source_ref, title, source_url, lease_seconds)

    class OrderedIssues(FakeIssueProvider):
        def dequeue(self, source_ref: str) -> None:
            events.append("dequeue")
            super().dequeue(source_ref)

        def mark_needs_owner(self, source_ref: str, summary: str) -> None:
            events.append("mark_needs_owner")
            super().mark_needs_owner(source_ref, summary)

    runs = OrderedRuns(active_runs=[], max_parallel=1, claim_result=claim_error)
    issues = OrderedIssues(queued=[_make_issue(55)])
    runtime = FakeRuntime()

    svc = UnattendedDispatcherService(runs, issues, runtime, now_fn=lambda: NOW)
    result = svc.tick()

    assert result.action is UnattendedTickAction.CLAIM_FAILED
    assert result.source_ref == "github:acme/widget#55"
    assert events == ["dequeue", "claim", "mark_needs_owner"]
    assert runtime.started_sessions == []


@pytest.mark.parametrize("failing_step", ["mark_running", "start_session", "attach_session"])
def test_rule_b_finishes_crashed_and_marks_needs_owner_on_post_claim_failure(
    failing_step: str,
) -> None:
    runs = FakeRunsClient(
        active_runs=[],
        max_parallel=1,
        attach_error=UnattendedApiError("patch failed")
        if failing_step == "attach_session"
        else None,
    )
    issues = FakeIssueProvider(
        queued=[_make_issue(66)],
        mark_running_error=RuntimeError("gh failed") if failing_step == "mark_running" else None,
    )
    runtime = FakeRuntime(
        start_error=RuntimeError("ls down") if failing_step == "start_session" else None
    )

    svc = UnattendedDispatcherService(runs, issues, runtime, now_fn=lambda: NOW)
    result = svc.tick()

    assert result.action is UnattendedTickAction.LAUNCH_FAILED
    assert result.crashed_run_ids == (99,)
    assert result.source_ref == "github:acme/widget#66"
    assert any(
        name == "finish" and args[0] == 99 and args[1] == "crashed" for name, args in runs.calls
    )
    assert any(
        name == "mark_needs_owner" and args[0] == "github:acme/widget#66"
        for name, args in issues.calls
    )


def test_happy_path_starts_session_without_inherited_plan_key() -> None:
    runs = FakeRunsClient(active_runs=[], max_parallel=1)
    issues = FakeIssueProvider(queued=[_make_issue(77, title="Implement feature")])
    runtime = FakeRuntime(next_session_id="conv-77")

    svc = UnattendedDispatcherService(runs, issues, runtime, now_fn=lambda: NOW)
    result = svc.tick()

    assert result.action is UnattendedTickAction.CLAIMED_AND_STARTED
    assert result.started_run_id == 99
    assert result.source_ref == "github:acme/widget#77"
    assert result.session_id == "conv-77"
    assert [name for name, _ in issues.calls] == ["list_queued", "dequeue", "mark_running"]
    assert [name for name, _ in runs.calls] == ["active", "claim", "attach_session"]
    assert runs.calls[1] == (
        "claim",
        (
            "github:acme/widget#77",
            "Implement feature",
            "https://github.com/acme/widget/issues/77",
            600,
        ),
    )
    assert len(runtime.started_sessions) == 1
    prompt, title = runtime.started_sessions[0]
    assert title == "[Unattended][#77] Implement feature"
    assert prompt.startswith("/front-agent-unattended")
    assert "Autopilot" in prompt
    assert "`run_id`: 99" in prompt
    assert "`source_ref`: github:acme/widget#77" in prompt
    assert "`source_url`: https://github.com/acme/widget/issues/77" in prompt
    assert "plan_key" not in prompt


def test_happy_path_includes_inherited_plan_key_in_launch_prompt() -> None:
    claimed = _make_run(
        run_id=101,
        source_ref="github:acme/widget#88",
        title="Resume feature",
        source_url="https://github.com/acme/widget/issues/88",
        plan_key="TM-42",
        session_id=None,
    )
    runs = FakeRunsClient(active_runs=[], max_parallel=1, claim_result=claimed)
    issues = FakeIssueProvider(queued=[_make_issue(88, title="Resume feature")])
    runtime = FakeRuntime(next_session_id="conv-88")

    svc = UnattendedDispatcherService(runs, issues, runtime, now_fn=lambda: NOW)
    result = svc.tick()

    assert result.action is UnattendedTickAction.CLAIMED_AND_STARTED
    prompt, _ = runtime.started_sessions[0]
    assert "`plan_key`: TM-42" in prompt


def test_custom_prompt_template_substitutes_variables_and_preserves_json_braces() -> None:
    claimed = _make_run(
        run_id=12,
        source_ref="github:acme/widget#90",
        title="Custom prompt run",
        source_url="https://github.com/acme/widget/issues/90",
        plan_key="TH-5",
        session_id=None,
    )
    runs = FakeRunsClient(active_runs=[], max_parallel=1, claim_result=claimed)
    issues = FakeIssueProvider(queued=[_make_issue(90, title="Custom prompt run")])
    runtime = FakeRuntime(next_session_id="conv-90")
    template = (
        "/front-agent-unattended\n"
        "run={run_id} ref={source_ref} title={title} url={source_url} plan={plan_key}\n"
        'Example JSON: {"status": "parked"}'
    )

    svc = UnattendedDispatcherService(
        runs, issues, runtime, prompt_template=template, now_fn=lambda: NOW
    )
    result = svc.tick()

    assert result.action is UnattendedTickAction.CLAIMED_AND_STARTED
    prompt, _ = runtime.started_sessions[0]
    assert prompt == (
        "/front-agent-unattended\n"
        "run=12 ref=github:acme/widget#90 title=Custom prompt run "
        "url=https://github.com/acme/widget/issues/90 plan=TH-5\n"
        'Example JSON: {"status": "parked"}'
    )


def test_custom_prompt_template_rejects_unknown_variable_or_blank() -> None:
    runs = FakeRunsClient(active_runs=[], max_parallel=1)
    issues = FakeIssueProvider(queued=[])
    runtime = FakeRuntime()

    with pytest.raises(ValueError, match="unknown prompt template variable"):
        UnattendedDispatcherService(runs, issues, runtime, prompt_template="bad {nope}")

    with pytest.raises(ValueError, match="must not be empty"):
        UnattendedDispatcherService(runs, issues, runtime, prompt_template="   \n")
