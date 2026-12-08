import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum

from taskmill_client.core.domain.unattended import (
    ExternalIssue,
    UnattendedRun,
    parse_github_source_ref,
    parse_iso_timestamp,
)
from taskmill_client.core.port.unattended import (
    IssueProvider,
    UnattendedRunConflictError,
    UnattendedRunsClient,
    UnattendedRuntime,
)

logger = logging.getLogger(__name__)

LEASE_SECONDS: int = 600
PROMPT_TEMPLATE_VARIABLES: frozenset[str] = frozenset(
    {"run_id", "source_ref", "title", "source_url", "plan_key"}
)
_PLACEHOLDER_PATTERN: re.Pattern[str] = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}")


class UnattendedTickAction(StrEnum):
    """Observable outcome of a single `UnattendedDispatcherService.tick()` pass."""

    IDLE_AT_CAPACITY = "idle_at_capacity"
    IDLE_EMPTY_QUEUE = "idle_empty_queue"
    CLAIMED_AND_STARTED = "claimed_and_started"
    CLAIM_FAILED = "claim_failed"
    LAUNCH_FAILED = "launch_failed"


@dataclass(frozen=True)
class UnattendedTickResult:
    """Structured result returned by `UnattendedDispatcherService.tick()`."""

    action: UnattendedTickAction
    crashed_run_ids: tuple[int, ...] = ()
    started_run_id: int | None = None
    source_ref: str | None = None
    session_id: str | None = None
    detail: str | None = None


def validate_prompt_template(template: str) -> None:
    """Validate that a custom launch prompt template is non-empty and uses known `{var}` names."""
    if not template.strip():
        raise ValueError("prompt template must not be empty")
    referenced: set[str] = set(_PLACEHOLDER_PATTERN.findall(template))
    unknown: set[str] = referenced - PROMPT_TEMPLATE_VARIABLES
    if unknown:
        unknown_list: str = ", ".join(sorted(unknown))
        allowed_list: str = ", ".join(sorted(PROMPT_TEMPLATE_VARIABLES))
        raise ValueError(
            f"unknown prompt template variable(s): {unknown_list} (allowed: {allowed_list})"
        )


def format_session_title(source_ref: str, title: str) -> str:
    """Format an unattended session title with the GitHub issue number when available."""
    try:
        _, number = parse_github_source_ref(source_ref)
    except ValueError:
        return f"[Unattended] {title}"
    return f"[Unattended][#{number}] {title}"


def build_launch_prompt(run: UnattendedRun, *, prompt_template: str | None = None) -> str:
    """Build the self-contained launch prompt for a fresh unattended Front Agent session."""
    if prompt_template is not None:
        validate_prompt_template(prompt_template)
        values: dict[str, str] = {
            "run_id": str(run.id),
            "source_ref": run.source_ref,
            "title": run.title,
            "source_url": run.source_url or "",
            "plan_key": run.plan_key or "",
        }
        return _PLACEHOLDER_PATTERN.sub(lambda match: values[match.group(1)], prompt_template)

    lines: list[str] = [
        "/front-agent-unattended",
        "",
        "You are running in **Unattended (Autopilot) Mode** — the owner is not present.",
        "In all other respects, operate just like a normal live session: load the workspace's",
        "skills, investigate the codebase thoroughly, and challenge weak premises or ambiguities",
        "before creating a plan. Follow `front-agent-unattended` for autonomy, board actions,",
        "and parking whenever an owner decision is needed.",
        "",
        "Run details:",
        f"- `run_id`: {run.id}",
        f"- `source_ref`: {run.source_ref}",
        f"- `title`: {run.title}",
    ]
    if run.source_url:
        lines.append(f"- `source_url`: {run.source_url}")
    if run.plan_key:
        lines.append(f"- `plan_key`: {run.plan_key} (inherited open plan — resume it)")
    return "\n".join(lines)


class UnattendedDispatcherService:
    """Stateless 0-token reconciliation loop for unattended runs (ADR 0044)."""

    def __init__(
        self,
        runs_client: UnattendedRunsClient,
        issue_provider: IssueProvider,
        runtime: UnattendedRuntime,
        *,
        max_run_age_minutes: int = 120,
        prompt_template: str | None = None,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        if prompt_template is not None:
            validate_prompt_template(prompt_template)
        self._runs_client = runs_client
        self._issue_provider = issue_provider
        self._runtime = runtime
        self._max_run_age = timedelta(minutes=max_run_age_minutes)
        self._max_run_age_minutes = max_run_age_minutes
        self._prompt_template: str | None = prompt_template
        self._now_fn: Callable[[], datetime] = (
            now_fn if now_fn is not None else lambda: datetime.now(UTC)
        )

    def tick(self) -> UnattendedTickResult:
        """Run one reconciliation pass: recover crashed/aged runs, check capacity, claim next."""
        now: datetime = self._now_fn()
        snapshot = self._runs_client.active()

        crashed_ids: list[int] = []
        healthy_count: int = 0
        for run in snapshot.runs:
            if run.status != "running":
                continue
            reason: str | None = self._crash_reason(run, now)
            if reason is None:
                healthy_count += 1
                continue
            if self._reconcile_crashed(run, reason):
                crashed_ids.append(run.id)

        if healthy_count >= snapshot.max_parallel:
            return UnattendedTickResult(
                action=UnattendedTickAction.IDLE_AT_CAPACITY,
                crashed_run_ids=tuple(crashed_ids),
            )

        queued: list[ExternalIssue] = self._issue_provider.list_queued()
        if not queued:
            return UnattendedTickResult(
                action=UnattendedTickAction.IDLE_EMPTY_QUEUE,
                crashed_run_ids=tuple(crashed_ids),
            )

        return self._dispatch_issue(queued[0], crashed_ids)

    def _crash_reason(self, run: UnattendedRun, now: datetime) -> str | None:
        started_at: datetime = parse_iso_timestamp(run.started_at)
        if now - started_at > self._max_run_age:
            return (
                f"Unattended run #{run.id} exceeded max run age ({self._max_run_age_minutes}m) "
                "and was closed as crashed. Re-add the queue label to resume."
            )
        lease_expires_at: datetime = parse_iso_timestamp(run.lease_expires_at)
        if lease_expires_at < now:
            if run.session_id is None:
                return (
                    f"Unattended run #{run.id} lease expired before a session was attached "
                    "and was closed as crashed. Re-add the queue label to retry."
                )
            if not self._runtime.is_running(run.session_id):
                return (
                    f"Unattended run #{run.id} lease expired and session `{run.session_id}` "
                    "is no longer running; closed as crashed. Re-add the queue label to resume."
                )
        return None

    def _reconcile_crashed(self, run: UnattendedRun, reason: str) -> bool:
        try:
            self._runs_client.finish(run.id, "crashed", reason)
        except UnattendedRunConflictError:
            logger.info(
                "Unattended run #%s was already closed; skipping crash reconciliation", run.id
            )
            return False
        self._best_effort_archive_session(run.session_id)
        self._best_effort_mark_needs_owner(run.source_ref, reason)
        return True

    def _dispatch_issue(self, issue: ExternalIssue, crashed_ids: list[int]) -> UnattendedTickResult:
        # Dequeue before claim so no failure path can spin on the same issue.
        self._issue_provider.dequeue(issue.source_ref)

        try:
            claimed: UnattendedRun = self._runs_client.claim(
                source_ref=issue.source_ref,
                title=issue.title,
                source_url=issue.source_url,
                lease_seconds=LEASE_SECONDS,
            )
        except Exception as exc:
            reason = f"Failed to claim unattended run for `{issue.source_ref}`: {exc}"
            self._best_effort_mark_needs_owner(issue.source_ref, reason)
            return UnattendedTickResult(
                action=UnattendedTickAction.CLAIM_FAILED,
                crashed_run_ids=tuple(crashed_ids),
                source_ref=issue.source_ref,
                detail=reason,
            )

        session_id: str | None = None
        try:
            self._issue_provider.mark_running(issue.source_ref)
            prompt: str = build_launch_prompt(claimed, prompt_template=self._prompt_template)
            session_id = self._runtime.start_session(
                prompt,
                title=format_session_title(claimed.source_ref, claimed.title),
            )
            self._runs_client.attach_session(claimed.id, session_id)
        except Exception as exc:
            reason = (
                f"Unattended run #{claimed.id} failed during launch for `{issue.source_ref}`: {exc}"
            )
            self._best_effort_finish_crashed(claimed.id, reason)
            self._best_effort_archive_session(session_id)
            self._best_effort_mark_needs_owner(issue.source_ref, reason)
            return UnattendedTickResult(
                action=UnattendedTickAction.LAUNCH_FAILED,
                crashed_run_ids=tuple([*crashed_ids, claimed.id]),
                source_ref=issue.source_ref,
                detail=reason,
            )

        return UnattendedTickResult(
            action=UnattendedTickAction.CLAIMED_AND_STARTED,
            crashed_run_ids=tuple(crashed_ids),
            started_run_id=claimed.id,
            source_ref=claimed.source_ref,
            session_id=session_id,
        )

    def _best_effort_finish_crashed(self, run_id: int, reason: str) -> None:
        try:
            self._runs_client.finish(run_id, "crashed", reason)
        except Exception:
            logger.warning("Best-effort finish(crashed) failed for run #%s", run_id, exc_info=True)

    def _best_effort_archive_session(self, session_id: str | None) -> None:
        if session_id is None:
            return
        try:
            self._runtime.archive_session(session_id)
        except Exception:
            logger.warning(
                "Best-effort archive_session failed for session %s", session_id, exc_info=True
            )

    def _best_effort_mark_needs_owner(self, source_ref: str, summary: str) -> None:
        try:
            self._issue_provider.mark_needs_owner(source_ref, summary)
        except Exception:
            logger.warning("Best-effort mark_needs_owner failed for %s", source_ref, exc_info=True)
