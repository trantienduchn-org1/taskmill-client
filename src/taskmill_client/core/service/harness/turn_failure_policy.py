from dataclasses import dataclass

from taskmill_client.core.domain.harness import AgentRunError, TurnFailure

BACKOFF_SECONDS: list[float] = [30.0, 60.0, 120.0, 240.0]
RECHECK_SECONDS: float = 30.0
AGENT_ERROR_STRIKES: int = 2


@dataclass(frozen=True)
class FailureAction:
    give_up: bool = False
    give_up_reason: str | None = None
    retry_delay: float | None = None
    nudge: str | None = None
    forget: bool = False
    clear_strikes: bool = False
    pause_usage: bool = False


def decide_turn_failure(
    who: str,
    error: AgentRunError,
    strikes: int,
    backoff_seconds: list[float] | None = None,
) -> FailureAction:
    """Decide retry, backoff, nudge, or escalation for a failed turn."""
    backoffs = backoff_seconds if backoff_seconds is not None else BACKOFF_SECONDS
    if error.kind is TurnFailure.USAGE_LIMIT:
        return FailureAction(clear_strikes=True, pause_usage=True)
    if error.kind in (TurnFailure.API_ERROR, TurnFailure.UNEXPECTED):
        if strikes > len(backoffs):
            return FailureAction(
                give_up=True,
                give_up_reason=f"{who}'s turn failed {strikes} times in a row ({error})",
                forget=True,
            )
        return FailureAction(retry_delay=backoffs[strikes - 1])
    if error.kind in (TurnFailure.MISSING_SKILL, TurnFailure.AUTH_ERROR):
        return FailureAction(give_up=True, give_up_reason=f"{error}", forget=True)
    if error.kind is TurnFailure.STOPPED:
        return FailureAction(retry_delay=RECHECK_SECONDS, forget=True)
    if error.kind is TurnFailure.INTERRUPTED:
        return FailureAction(forget=True)
    if strikes >= AGENT_ERROR_STRIKES:
        return FailureAction(
            give_up=True,
            give_up_reason=f"{who} failed {strikes} turns without a valid answer ({error})",
            forget=True,
        )
    return FailureAction(
        nudge=(
            f"Your last turn ended without a valid answer: {str(error)[:300]}."
            " Finish and report your status."
        )
    )
