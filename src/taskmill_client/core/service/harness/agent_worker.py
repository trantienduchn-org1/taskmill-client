import asyncio
import logging
import time
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import replace
from pathlib import Path

from taskmill_client.core.domain.harness import (
    Agent,
    AgentActivity,
    AgentRunError,
    CompleteTurnOutcome,
    CompleteTurnResult,
    CurrentTurn,
    DaemonWorkRequest,
    StartTurnOutcome,
    StartTurnResult,
    TurnBundle,
    TurnFailure,
    TurnFailureReport,
)
from taskmill_client.core.port.agent_runtime import AgentRuntime
from taskmill_client.core.port.daemon_control_plane import DaemonControlPlane
from taskmill_client.core.port.pull_request_gateway import MergeOptions, PullRequestGateway
from taskmill_client.core.service.harness.agent_environment import AgentEnvironment
from taskmill_client.core.service.harness.control_plane_retry import (
    DEFAULT_END_OF_TURN_RETRY_DELAYS,
    retry_transient_control_plane_call,
)
from taskmill_client.core.service.harness.post_turn_merge import PostTurnGateRunner
from taskmill_client.core.service.harness.request_tracker import RequestTracker
from taskmill_client.core.service.harness.turn_executor import TurnExecutor
from taskmill_client.core.service.harness.turn_failure_policy import (
    AGENT_ERROR_STRIKES,
    BACKOFF_SECONDS,
    RECHECK_SECONDS,
    FailureAction,
    decide_turn_failure,
)
from taskmill_client.core.service.harness.turn_heartbeat import (
    DEFAULT_TURN_HEARTBEAT_INTERVAL_SECONDS,
    TurnLeaseLostError,
)
from taskmill_client.core.service.harness.usage_pause import UsagePause
from taskmill_client.pkg.activity_redactor import ActivityLevel
from taskmill_client.pkg.client_protocol import UpgradeRequiredError
from taskmill_client.pkg.clock import utc_now
from taskmill_client.pkg.daemon_lock import DaemonLock

logger: logging.Logger = logging.getLogger(__name__)
DEFAULT_CANCEL_FAIL_TURN_TIMEOUT_SECONDS: float = 20.0


class AgentWorker:
    """Runs one agent's lifecycle loop: acquires the daemon lock, polls work requests via
    `RequestTracker`, delegates turn execution to `TurnExecutor`, and applies failure policy."""

    def __init__(
        self,
        agent: Agent,
        control_plane: DaemonControlPlane,
        runtime: AgentRuntime,
        environment: AgentEnvironment,
        usage_pause: UsagePause,
        opening_prompt: str,
        activity_level: ActivityLevel = ActivityLevel.OFF,
        lock_file: Path | None = None,
        merge_gate: PullRequestGateway | None = None,
        merge_options: MergeOptions | None = None,
        end_of_turn_retry_delays: Sequence[float] = DEFAULT_END_OF_TURN_RETRY_DELAYS,
        cancel_fail_turn_timeout_seconds: float = DEFAULT_CANCEL_FAIL_TURN_TIMEOUT_SECONDS,
        heartbeat_interval_seconds: float = DEFAULT_TURN_HEARTBEAT_INTERVAL_SECONDS,
    ) -> None:
        self._agent = agent
        self._control_plane = control_plane
        self._usage_pause = usage_pause
        self._lock = DaemonLock(lock_file or (agent.cwd / ".daemon.lock"))
        self._tracker = RequestTracker()
        self._end_of_turn_retry_delays: tuple[float, ...] = tuple(end_of_turn_retry_delays)
        self._cancel_fail_turn_timeout_seconds: float = cancel_fail_turn_timeout_seconds
        self._executor = TurnExecutor(
            agent=agent,
            control_plane=control_plane,
            runtime=runtime,
            environment=environment,
            post_turn_gates=PostTurnGateRunner(
                control_plane,
                merge_gate,
                environment,
                merge_options or MergeOptions(),
                agent.cwd,
            ),
            activity_level=activity_level,
            complete_turn_retry_delays=self._end_of_turn_retry_delays,
            heartbeat_interval_seconds=heartbeat_interval_seconds,
        )
        # Set by `wake` when the manager hears a request is committed for this agent.
        self._wake: asyncio.Event = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._current: CurrentTurn | None = None
        self.opening_prompt: str = opening_prompt  # the owner's; the manager keeps it current
        self._draining: bool = False
        self.halted: asyncio.Event = asyncio.Event()  # set when the server refuses this client

    @property
    def agent(self) -> Agent:
        return self._agent

    @property
    def current(self) -> CurrentTurn | None:
        return self._current

    def wake(self) -> None:
        """Wake up the worker immediately to poll requests (ADR 0016 §1 M1 work_changed)."""
        self._wake.set()
        self._executor.notify_stop_check()

    async def start(self) -> None:
        """Acquire the daemon lock, then listen."""
        self._lock.acquire()
        self._task = asyncio.create_task(self._listen(), name=f"agent-{self._agent.actor.username}")
        self._task.add_done_callback(self._log_end)

    def _log_end(self, task: asyncio.Task[None]) -> None:
        """A listen task that ends on an error is not restarted, so it must at least say so."""
        if not task.cancelled() and (error := task.exception()) is not None:
            logger.error("%s's worker stopped", self._agent.actor.username, exc_info=error)

    async def stop(self) -> None:
        """Stop listening, cancelling a turn in flight: its request stays open, so the next
        start runs it again. For shutdown; a running server uses `drain`."""
        if self._task is not None:
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        self._lock.release()

    async def drain(self) -> None:
        """Stop taking requests, and wait for a turn in flight to finish: its file writes and
        commits are real, so it is not cancelled."""
        self._draining = True
        if self._task is not None:
            if self._current is None:
                self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        self._lock.release()

    async def _listen(self) -> None:
        while not (self._draining or self.halted.is_set()):
            try:
                request: DaemonWorkRequest = await self._next_due()
            except UpgradeRequiredError as error:
                logger.error("%s's worker halts: %s", self._agent.actor.username, error)
                self.halted.set()
                return
            if self._draining or self.halted.is_set():
                return
            await self._usage_pause.wait()
            if self._draining or self.halted.is_set():
                return
            turn_steps: list[AgentActivity] = []
            self._current = CurrentTurn(request, utc_now())
            started_at: float = time.monotonic()
            self._executor.clear_completed()
            try:
                await self._run_locked(request, turn_steps, started_at=started_at)
            except asyncio.CancelledError:
                who: str = self._agent.actor.username
                ticket: str = self._ticket_label(request)
                duration: float = time.monotonic() - started_at
                if self._executor.completed_request(request.id):
                    logger.info("[%s][%s] Turn finished (duration=%.1fs)", who, ticket, duration)
                else:
                    logger.info("[%s][%s] Turn cancelled (duration=%.1fs)", who, ticket, duration)
                    # The worker task itself is being stopped or cancelled externally while in
                    # flight.
                    await self._shield_cancel_fail_turn(request, turn_steps)
                raise
            except Exception as error:
                await self._on_unexpected(request, error, started_at=started_at)
            finally:
                self._current = None

    def _ticket_label(self, request: DaemonWorkRequest, ticket_key: str | None = None) -> str:
        if ticket_key:
            return ticket_key
        if self._current is not None and self._current.ticket_key:
            return self._current.ticket_key
        return str(request.ticket_id)

    async def _on_unexpected(
        self,
        request: DaemonWorkRequest,
        error: Exception,
        *,
        started_at: float | None = None,
    ) -> None:
        who: str = self._agent.actor.username
        ticket: str = self._ticket_label(request)
        duration: float = 0.0 if started_at is None else time.monotonic() - started_at
        run_error = AgentRunError(f"{type(error).__name__}: {error}", TurnFailure.UNEXPECTED)
        logger.error(
            "[%s][%s] Turn failed (kind=%s, request=%s, duration=%.1fs): %s",
            who,
            ticket,
            TurnFailure.UNEXPECTED.value,
            request.id,
            duration,
            run_error,
            exc_info=error,
        )
        try:
            action = self._apply_failure_policy(
                request, run_error, started_at=started_at, log_failure=False
            )
            await self._report_failure(request, run_error, action)
        except Exception:
            logger.exception("couldn't handle the failure of request %s; retrying", request.id)
            self._retry_in(request.id, RECHECK_SECONDS)

    async def _next_due(self) -> DaemonWorkRequest:
        loop: asyncio.AbstractEventLoop = asyncio.get_running_loop()
        while True:
            self._wake.clear()
            now: float = loop.time()
            soonest: float = now + RECHECK_SECONDS
            try:
                running: list[DaemonWorkRequest] = await self._control_plane.list_requests()
            except UpgradeRequiredError:
                raise
            except Exception:
                # A network blip must not end the worker: nothing restarts its task.
                logger.warning(
                    "%s could not read its requests; retrying",
                    self._agent.actor.username,
                    exc_info=True,
                )
            else:
                self._tracker.retain(r.id for r in running)
                now = loop.time()
                due = self._tracker.next_due(running, now)
                if due is not None:
                    return due
                soonest = self._tracker.soonest_retry_at(now + RECHECK_SECONDS)
            with suppress(TimeoutError):
                async with asyncio.timeout(min(soonest - now, RECHECK_SECONDS)):
                    await self._wake.wait()

    async def _run_locked(
        self,
        request: DaemonWorkRequest,
        turn_steps: list[AgentActivity],
        *,
        started_at: float | None = None,
    ) -> None:
        started: StartTurnResult = await self._control_plane.start_turn(
            request.id, announce_waiting=self._tracker.should_announce_waiting(request.id)
        )
        if started.outcome is StartTurnOutcome.CLOSED:
            self._tracker.forget(request.id)
            return
        if started.outcome is StartTurnOutcome.BLOCKED:
            delay = started.retry_after_seconds or RECHECK_SECONDS
            self._tracker.mark_waiting(request.id, asyncio.get_running_loop().time() + delay)
            return
        if started.outcome in (
            StartTurnOutcome.OVER_BUDGET,
            StartTurnOutcome.NO_ALLOWED_OUTPUTS,
            StartTurnOutcome.AGENT_BUSY,
        ):
            self._retry_in(request.id, started.retry_after_seconds or RECHECK_SECONDS)
            return

        if started.turn is None:
            self._retry_in(request.id, RECHECK_SECONDS)
            return

        turn_started_at: float = time.monotonic() if started_at is None else started_at
        try:
            await self._serve(request, started.turn, turn_steps, started_at=turn_started_at)
        except TurnLeaseLostError:
            logger.warning(
                "[%s][%s] Turn aborted: lease lost (request=%s)",
                self._agent.actor.username,
                self._ticket_label(request, started.turn.ticket_key),
                request.id,
            )
            self._tracker.forget(request.id)
            return
        except AgentRunError as error:
            action = self._apply_failure_policy(
                request,
                error,
                started_at=turn_started_at,
                ticket_key=started.turn.ticket_key,
            )
            try:
                await self._report_failure(request, error, action)
            except Exception:
                logger.exception("couldn't report the failure of request %s; retrying", request.id)
                self._retry_in(request.id, RECHECK_SECONDS)

    async def _serve(
        self,
        request: DaemonWorkRequest,
        turn: TurnBundle,
        turn_steps: list[AgentActivity] | None = None,
        *,
        started_at: float | None = None,
    ) -> None:
        turn_started_at: float = time.monotonic() if started_at is None else started_at
        if self._current is not None:
            self._current = replace(self._current, ticket_key=turn.ticket_key)
        who: str = self._agent.actor.username
        ticket: str = self._ticket_label(request, turn.ticket_key)
        logger.info(
            "[%s][%s] Turn started (status=%s, request=%s)",
            who,
            ticket,
            turn.ticket_status.value,
            request.id,
        )
        give_up_if_refused: bool = (
            self._tracker.strikes_for(request.id) + 1
        ) >= AGENT_ERROR_STRIKES
        completed: CompleteTurnResult = await self._executor.execute(
            request,
            turn,
            opening_prompt=self.opening_prompt,
            nudge=self._tracker.nudge_for(request.id),
            give_up_if_refused=give_up_if_refused,
            turn_steps=turn_steps if turn_steps is not None else [],
        )
        if completed.outcome is CompleteTurnOutcome.ASK_REFUSED:
            refused_msg: str = completed.refused_reason or "ask refused"
            self._apply_failure_policy(
                request,
                AgentRunError(refused_msg, kind=TurnFailure.AGENT_ERROR),
                started_at=turn_started_at,
                ticket_key=turn.ticket_key,
            )
            return

        duration: float = time.monotonic() - turn_started_at
        logger.info(
            "[%s][%s] Turn finished (outcome=%s, duration=%.1fs)",
            who,
            ticket,
            completed.outcome.value,
            duration,
        )
        self._tracker.forget(request.id)

    def _apply_failure_policy(
        self,
        request: DaemonWorkRequest,
        error: AgentRunError,
        *,
        started_at: float | None = None,
        ticket_key: str | None = None,
        log_failure: bool = True,
    ) -> FailureAction:
        strikes: int = self._tracker.record_strike(request.id)
        who: str = self._agent.actor.username
        if log_failure:
            duration: float = 0.0 if started_at is None else time.monotonic() - started_at
            ticket: str = self._ticket_label(request, ticket_key)
            logger.warning(
                "[%s][%s] Turn failed (kind=%s, strike=%s, request=%s, duration=%.1fs): %s",
                who,
                ticket,
                error.kind.value,
                strikes,
                request.id,
                duration,
                error,
            )

        action = decide_turn_failure(who, error, strikes, BACKOFF_SECONDS)
        if action.clear_strikes:
            self._tracker.clear_strikes(request.id)
        if action.pause_usage:
            self._usage_pause.pause_for(error)
        if action.forget:
            self._tracker.forget(request.id)
        if action.retry_delay is not None:
            self._retry_in(request.id, action.retry_delay)
        if action.nudge is not None:
            self._tracker.set_nudge(request.id, action.nudge)
        return action

    async def _report_failure(
        self, request: DaemonWorkRequest, error: AgentRunError, action: FailureAction
    ) -> None:
        fail_acts = self._executor.redact_outgoing(error.activities)
        report = TurnFailureReport(
            kind=error.kind,
            message=str(error),
            cost_usd=error.cost,
            usage=error.usage,
            activities=fail_acts,
            clear_session=error.clear_session,
            give_up=action.give_up,
            give_up_reason=action.give_up_reason,
        )
        await self._fail_turn_with_retry(request, report)

    async def _fail_turn_with_retry(
        self, request: DaemonWorkRequest, report: TurnFailureReport
    ) -> None:
        await retry_transient_control_plane_call(
            lambda: self._control_plane.fail_turn(request.id, report),
            delays=self._end_of_turn_retry_delays,
            operation="failing",
            agent=self._agent.actor.username,
            request_id=request.id,
            ticket=self._ticket_label(request),
        )

    async def _shield_cancel_fail_turn(
        self, request: DaemonWorkRequest, turn_steps: list[AgentActivity]
    ) -> None:
        report = TurnFailureReport(
            kind=TurnFailure.INTERRUPTED,
            message="worker task cancelled",
            activities=self._executor.redact_outgoing(turn_steps),
        )

        async def _bounded_fail_turn() -> None:
            async with asyncio.timeout(self._cancel_fail_turn_timeout_seconds):
                await self._fail_turn_with_retry(request, report)

        inner: asyncio.Task[None] = asyncio.create_task(
            _bounded_fail_turn(),
            name=f"cancel-fail-turn-{self._agent.actor.username}-{request.id}",
        )
        while not inner.done():
            try:
                await asyncio.shield(inner)
            except asyncio.CancelledError:
                # Keep waiting for the bounded inner task; _listen re-raises CancelledError.
                continue
            except Exception:
                # Inner task failed; handled and logged via inner.result() below.
                break
        try:
            inner.result()
        except Exception:
            logger.error(
                "%s cancel fail_turn failed for request %s on %s",
                self._agent.actor.username,
                request.id,
                self._ticket_label(request),
                exc_info=True,
            )

    def _retry_in(self, request_id: int, delay: float) -> None:
        self._tracker.schedule_retry(request_id, asyncio.get_running_loop().time() + delay)
