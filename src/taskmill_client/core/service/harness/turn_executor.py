import asyncio
import logging
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import replace

from taskmill_client.core.domain.harness import (
    Agent,
    AgentActivity,
    AgentOutput,
    AgentQuery,
    AgentRunError,
    CompleteTurnOutcome,
    CompleteTurnResult,
    DaemonWorkRequest,
    TicketPrState,
    TurnBundle,
    TurnFailure,
    TurnResult,
)
from taskmill_client.core.port.agent_runtime import AgentRuntime
from taskmill_client.core.port.daemon_control_plane import DaemonControlPlane
from taskmill_client.core.service.harness.agent_environment import AgentEnvironment
from taskmill_client.core.service.harness.control_plane_retry import (
    DEFAULT_END_OF_TURN_RETRY_DELAYS,
    is_transient_control_plane_error,
    retry_transient_control_plane_call,
)
from taskmill_client.core.service.harness.post_turn_merge import (
    PostTurnDecision,
    PostTurnGateRunner,
)
from taskmill_client.core.service.harness.turn_failure_policy import RECHECK_SECONDS
from taskmill_client.core.service.harness.turn_heartbeat import (
    DEFAULT_TURN_HEARTBEAT_INTERVAL_SECONDS,
    TurnLeaseLostError,
    run_turn_heartbeat,
)
from taskmill_client.pkg.activity_redactor import ActivityLevel, ActivityRedactor

logger: logging.Logger = logging.getLogger(__name__)
_LOGGED_ACTION_TYPES: frozenset[str] = frozenset({"tool_use", "skill"})
_MAX_ACTION_LOG_CHARS: int = 200


def _format_single_line_summary(text: str, max_chars: int = _MAX_ACTION_LOG_CHARS) -> str:
    """Collapse whitespace/newlines to a single space and cap length for 1-line INFO logs."""
    single_line: str = " ".join(text.split())
    if len(single_line) <= max_chars:
        return single_line
    return f"{single_line[: max_chars - 3]}..."


class TurnExecutor:
    """Executes one claimed turn: builds the query, runs the runtime under timeout and mid-turn
    stop-watch, retries once on `SESSION_LOST`, enforces post-turn gates/actions, redacts
    activities, and reports `complete_turn`."""

    def __init__(
        self,
        agent: Agent,
        control_plane: DaemonControlPlane,
        runtime: AgentRuntime,
        environment: AgentEnvironment,
        post_turn_gates: PostTurnGateRunner,
        activity_level: ActivityLevel = ActivityLevel.OFF,
        redactor: ActivityRedactor | None = None,
        complete_turn_retry_delays: Sequence[float] = DEFAULT_END_OF_TURN_RETRY_DELAYS,
        heartbeat_interval_seconds: float = DEFAULT_TURN_HEARTBEAT_INTERVAL_SECONDS,
    ) -> None:
        self._agent = agent
        self._control_plane = control_plane
        self._runtime = runtime
        self._environment = environment
        self._post_turn_gates = post_turn_gates
        self._activity_level = activity_level
        self._redactor = redactor or ActivityRedactor()
        self._complete_turn_retry_delays: tuple[float, ...] = tuple(complete_turn_retry_delays)
        self._heartbeat_interval_seconds: float = heartbeat_interval_seconds
        # Separate from the worker's poll wake event so mid-turn stop checks never consume it.
        self._stop_check: asyncio.Event = asyncio.Event()
        self._completed_request_id: int | None = None

    def clear_completed(self) -> None:
        """Reset per-turn completion tracking before starting a new worker iteration."""
        self._completed_request_id = None

    def completed_request(self, request_id: int) -> bool:
        """Whether `complete_turn` already succeeded for `request_id` in the current turn."""
        return self._completed_request_id == request_id

    def notify_stop_check(self) -> None:
        """Trigger an immediate mid-turn stop check if a turn is currently running."""
        self._stop_check.set()

    def redact_outgoing(self, activities: Sequence[AgentActivity]) -> list[AgentActivity]:
        """The activities as the activity level lets them leave this machine (D4 and D5)."""
        outgoing = self._redactor.start_pass(self._activity_level)
        sent = (outgoing.apply(a.type, a.content, tool_call_id=a.tool_call_id) for a in activities)
        return [
            AgentActivity(s[0], s[1], a.created_at)
            for a, s in zip(activities, sent, strict=True)
            if s is not None
        ]

    async def execute(
        self,
        request: DaemonWorkRequest,
        turn: TurnBundle,
        *,
        opening_prompt: str,
        nudge: str | None,
        give_up_if_refused: bool,
        turn_steps: list[AgentActivity],
    ) -> CompleteTurnResult:
        self._completed_request_id = None
        prompt: str = f"{turn.prompt}\n\n{nudge}" if nudge else turn.prompt
        query: AgentQuery = AgentQuery(
            agent=await self._environment.for_turn(self._agent),
            ticket_id=turn.ticket_id,
            ticket_key=turn.ticket_key,
            ticket_status=turn.ticket_status,
            prompt=prompt,
            allowed=turn.allowed_outputs,
            board_token=await self._environment.board_token(self._agent),
            session_id=turn.session_id,
            ticket_skills=turn.skills,
            opening_prompt=opening_prompt,
            personal_mode=self._environment.personal_mode,
        )

        self._environment.require_skills(self._agent.actor.username, query)
        lease_lost: asyncio.Event = asyncio.Event()
        heartbeat_task: asyncio.Task[None] = asyncio.create_task(
            run_turn_heartbeat(
                self._control_plane,
                request.id,
                self._agent.actor.username,
                self._heartbeat_interval_seconds,
                lease_lost,
            ),
            name=f"heartbeat-{self._agent.actor.username}-{request.id}",
        )
        try:
            accumulated_cost: float = 0.0
            accumulated_activities: tuple[AgentActivity, ...] = ()
            output: AgentOutput
            try:
                output = await self._attempt(
                    query, request, turn.turn_time_limit_min, turn_steps, lease_lost
                )
            except AgentRunError as error:
                if error.kind is not TurnFailure.SESSION_LOST or query.session_id is None:
                    raise
                logger.warning(
                    "%s couldn't resume its session on ticket %s; starting a new one",
                    self._agent.actor.username,
                    request.ticket_id,
                )
                accumulated_cost = error.cost
                accumulated_activities = error.activities
                try:
                    output = await self._attempt(
                        replace(query, session_id=None),
                        request,
                        turn.turn_time_limit_min,
                        turn_steps,
                        lease_lost,
                    )
                except AgentRunError as retry_error:
                    raise retry_error.with_context(
                        extra_cost=accumulated_cost,
                        prefix_activities=accumulated_activities,
                        clear_session=True,
                    ) from retry_error

            self._raise_if_lease_lost(lease_lost, request.id)
            try:
                decision: PostTurnDecision = await self._post_turn_gates.evaluate(
                    self._agent.role, turn, output
                )
            except AgentRunError as gate_error:
                raise gate_error.with_context(
                    extra_cost=accumulated_cost,
                    prefix_activities=accumulated_activities,
                ) from gate_error

            acts = self.redact_outgoing((*accumulated_activities, *output.activities))
            turn_result = TurnResult(
                session_id=output.session_id,
                total_cost_usd=output.total_cost + accumulated_cost,
                status=decision.status,
                summary=decision.summary,
                activities=acts,
                ask_to=output.ask_to,
                question=output.question,
                give_up_if_refused=give_up_if_refused,
                usage=output.usage,
            )

            merged_pr_label: str | None = None
            if decision.pending_merge is not None:
                self._raise_if_lease_lost(lease_lost, request.id)
                await self._ensure_request_active_before_merge(
                    request, output, accumulated_cost, accumulated_activities
                )
                if await self._is_auto_merge_permitted_before_merge(
                    turn, output, accumulated_cost, accumulated_activities
                ):
                    self._raise_if_lease_lost(lease_lost, request.id)
                    try:
                        await self._post_turn_gates.execute_merge(decision.pending_merge, output)
                    except AgentRunError as gate_error:
                        raise gate_error.with_context(
                            extra_cost=accumulated_cost,
                            prefix_activities=accumulated_activities,
                        ) from gate_error
                    merged_pr_label = decision.pending_merge.pr_ref.label
                else:
                    logger.info(
                        "[%s][%s] Skipping auto-merge for %s: auto_merge is no longer permitted",
                        self._agent.actor.username,
                        turn.ticket_key,
                        decision.pending_merge.pr_ref.label,
                    )

            if merged_pr_label is not None:
                return await self._shield_complete_turn(
                    request.id, turn_result, turn=turn, merged_pr_label=merged_pr_label
                )

            self._raise_if_lease_lost(lease_lost, request.id)
            result: CompleteTurnResult = await self._complete_turn_with_retry(
                request.id, turn_result, turn=turn, merged_pr_label=None
            )
            self._completed_request_id = request.id
            return result
        finally:
            heartbeat_task.cancel()
            # Not `suppress(CancelledError)`: a cancel of this worker task must not be swallowed.
            await asyncio.wait([heartbeat_task])

    @staticmethod
    def _raise_if_lease_lost(lease_lost: asyncio.Event, request_id: int) -> None:
        if lease_lost.is_set():
            raise TurnLeaseLostError(f"lease lost for request {request_id}")

    async def _ensure_request_active_before_merge(
        self,
        request: DaemonWorkRequest,
        output: AgentOutput,
        accumulated_cost: float,
        accumulated_activities: tuple[AgentActivity, ...],
    ) -> None:
        total_cost: float = output.total_cost + accumulated_cost
        all_activities: tuple[AgentActivity, ...] = (*accumulated_activities, *output.activities)
        try:
            requests: list[DaemonWorkRequest] = await self._control_plane.list_requests()
        except Exception as error:
            if is_transient_control_plane_error(error):
                raise AgentRunError(
                    f"Could not verify active request before PR merge: {error}",
                    kind=TurnFailure.API_ERROR,
                    cost=total_cost,
                    activities=all_activities,
                    usage=output.usage,
                ) from error
            raise
        active: DaemonWorkRequest | None = next((r for r in requests if r.id == request.id), None)
        if active is None or active.stop_requested_by is not None:
            raise AgentRunError(
                "Turn stopped before PR merge",
                kind=TurnFailure.STOPPED,
                cost=total_cost,
                activities=all_activities,
                usage=output.usage,
            )

    async def _is_auto_merge_permitted_before_merge(
        self,
        turn: TurnBundle,
        output: AgentOutput,
        accumulated_cost: float,
        accumulated_activities: tuple[AgentActivity, ...],
    ) -> bool:
        total_cost: float = output.total_cost + accumulated_cost
        all_activities: tuple[AgentActivity, ...] = (*accumulated_activities, *output.activities)
        try:
            pr_state: TicketPrState = await self._control_plane.get_ticket_pr_state(turn.ticket_id)
        except Exception as error:
            if is_transient_control_plane_error(error):
                raise AgentRunError(
                    f"Could not verify auto_merge permission before PR merge: {error}",
                    kind=TurnFailure.API_ERROR,
                    cost=total_cost,
                    activities=all_activities,
                    usage=output.usage,
                ) from error
            raise
        return pr_state.auto_merge_permitted

    async def _complete_turn_with_retry(
        self,
        request_id: int,
        turn_result: TurnResult,
        *,
        turn: TurnBundle,
        merged_pr_label: str | None,
    ) -> CompleteTurnResult:
        result: CompleteTurnResult = await retry_transient_control_plane_call(
            lambda: self._control_plane.complete_turn(request_id, turn_result),
            delays=self._complete_turn_retry_delays,
            operation="completing",
            agent=self._agent.actor.username,
            request_id=request_id,
            ticket=turn.ticket_key,
        )

        if merged_pr_label is not None:
            if result.outcome is CompleteTurnOutcome.DISCARDED:
                logger.error(
                    "Split-brain detected: PR %s was merged on GitHub, but request %s on %s "
                    "was DISCARDED by the board",
                    merged_pr_label,
                    request_id,
                    turn.ticket_key,
                )
            elif result.outcome is CompleteTurnOutcome.ALREADY_APPLIED:
                logger.warning(
                    "Post-merge complete_turn returned ALREADY_APPLIED for request %s on %s "
                    "(PR %s): may be a harmless lost-response retry or a concurrent stop/discard "
                    "race",
                    request_id,
                    turn.ticket_key,
                    merged_pr_label,
                )
        return result

    async def _shield_complete_turn(
        self,
        request_id: int,
        turn_result: TurnResult,
        *,
        turn: TurnBundle,
        merged_pr_label: str,
    ) -> CompleteTurnResult:
        inner: asyncio.Task[CompleteTurnResult] = asyncio.create_task(
            self._complete_turn_with_retry(
                request_id, turn_result, turn=turn, merged_pr_label=merged_pr_label
            ),
            name=f"complete-turn-{self._agent.actor.username}-{request_id}",
        )
        cancelled: bool = False
        while not inner.done():
            try:
                await asyncio.shield(inner)
            except asyncio.CancelledError:
                cancelled = True
            except Exception:
                # Inner task failed; handled and logged via inner.result() below.
                break
        try:
            result: CompleteTurnResult = inner.result()
        except Exception:
            if cancelled:
                logger.error(
                    "%s post-merge complete_turn failed for request %s on %s while cancelling",
                    self._agent.actor.username,
                    request_id,
                    turn.ticket_key,
                    exc_info=True,
                )
                raise asyncio.CancelledError from None
            raise
        self._completed_request_id = request_id
        if cancelled:
            raise asyncio.CancelledError
        return result

    async def _attempt(
        self,
        query: AgentQuery,
        request: DaemonWorkRequest,
        minutes: int,
        turn_steps: list[AgentActivity],
        lease_lost: asyncio.Event,
    ) -> AgentOutput:
        self._raise_if_lease_lost(lease_lost, request.id)
        attempt_steps: list[AgentActivity] = []
        run: asyncio.Task[AgentOutput] = asyncio.create_task(
            self._run(query, request, attempt_steps, turn_steps),
            name=f"turn-{self._agent.actor.username}",
        )
        stop_seen: asyncio.Task[None] = asyncio.create_task(
            self._watch_mid_turn(request.id), name=f"watch-{self._agent.actor.username}"
        )
        lease_lost_wait: asyncio.Task[bool] = asyncio.create_task(
            lease_lost.wait(), name=f"lease-lost-{self._agent.actor.username}"
        )
        try:
            done, _ = await asyncio.wait(
                {run, stop_seen, lease_lost_wait},
                timeout=minutes * 60,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if lease_lost_wait in done or lease_lost.is_set():
                raise TurnLeaseLostError(f"lease lost for request {request.id}")
            if run in done:  # the turn's own end wins over a Stop seen at the same moment
                return run.result()
            if stop_seen in done:
                raise AgentRunError("Turn stopped", TurnFailure.STOPPED, activities=attempt_steps)
            raise AgentRunError(
                f"timed out after {minutes} min", TurnFailure.TIMED_OUT, activities=attempt_steps
            )
        finally:
            run.cancel()
            stop_seen.cancel()
            lease_lost_wait.cancel()
            # Not `suppress(CancelledError)`: a cancel of this worker task must not be swallowed.
            await asyncio.wait([run, stop_seen, lease_lost_wait])

    async def _watch_mid_turn(self, request_id: int) -> None:
        while True:
            with suppress(TimeoutError):
                async with asyncio.timeout(RECHECK_SECONDS):
                    await self._stop_check.wait()
            self._stop_check.clear()
            try:
                requests: list[DaemonWorkRequest] = await self._control_plane.list_requests()
            except Exception:
                logger.warning(
                    "%s could not re-read its requests mid-turn",
                    self._agent.actor.username,
                    exc_info=True,
                )
                continue
            req: DaemonWorkRequest | None = next((r for r in requests if r.id == request_id), None)
            if req is None or req.stop_requested_by is not None:
                return

    async def _run(
        self,
        query: AgentQuery,
        request: DaemonWorkRequest,
        attempt_steps: list[AgentActivity],
        turn_steps: list[AgentActivity],
    ) -> AgentOutput:
        step_idx: int = 0
        live = self._redactor.start_pass(self._activity_level, for_live_stream=True)
        local_log = self._redactor.start_pass(ActivityLevel.HEADER, for_live_stream=True)
        async for step in self._runtime.query(query):
            if isinstance(step, AgentOutput):
                return step
            attempt_steps.append(step)
            turn_steps.append(step)
            local_formatted = local_log.apply(
                step.type, step.content, tool_call_id=step.tool_call_id
            )
            if local_formatted is not None and local_formatted[0] in _LOGGED_ACTION_TYPES:
                summary = _format_single_line_summary(local_formatted[1])
                logger.info(
                    "[%s][%s] %s: %s",
                    self._agent.actor.username,
                    query.ticket_key,
                    local_formatted[0],
                    summary,
                )
            formatted = live.apply(step.type, step.content, tool_call_id=step.tool_call_id)
            if formatted is not None:
                redacted_act = AgentActivity(formatted[0], formatted[1], step.created_at)
                try:
                    await self._control_plane.record_activity(request.id, step_idx, redacted_act)
                except Exception:
                    logger.warning(
                        "%s could not report a step of request %s",
                        self._agent.actor.username,
                        request.id,
                        exc_info=True,
                    )
            step_idx += 1
        who: str = f"{self._agent.actor.username}'s turn on ticket {query.ticket_id}"
        raise AgentRunError(f"{who} ended without an answer")
