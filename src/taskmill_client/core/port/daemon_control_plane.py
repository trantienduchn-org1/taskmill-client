from typing import Protocol

from taskmill_client.core.domain.harness import (
    AgentActivity,
    CompleteTurnResult,
    DaemonWorkRequest,
    StartTurnResult,
    TicketPrState,
    TurnFailureReport,
    TurnResult,
)


class DaemonControlPlane(Protocol):
    """The port through which one agent worker talks to the board: D1..D5 of ADR 0016, bound to
    that worker's actor."""

    async def list_requests(self) -> list[DaemonWorkRequest]:
        """D1: running work requests addressed to this agent, oldest first."""
        ...

    async def start_turn(self, request_id: int, announce_waiting: bool = False) -> StartTurnResult:
        """D2: claim `request_id` for a turn, check the ticket's budget and workflow, and assemble
        the prompt bundle."""
        ...

    async def record_activity(
        self, request_id: int, step_index: int, activity: AgentActivity
    ) -> None:
        """D3: broadcast a live step of the turn over the event hub."""
        ...

    async def complete_turn(self, request_id: int, result: TurnResult) -> CompleteTurnResult:
        """D4: record the finished turn's spend, session, activity log and workflow transition, and
        release the agent from busy."""
        ...

    async def fail_turn(self, request_id: int, failure: TurnFailureReport) -> None:
        """D5: record a failed turn's partial spend and activity log, clear a lost session,
        escalate when retries are exhausted, and release the agent from busy."""
        ...

    async def heartbeat_turn(self, request_id: int) -> None:
        """Renew the server-side turn lease for `request_id`; raises `ConflictError` if fenced."""
        ...

    async def get_ticket_pr_state(self, ticket_id: int) -> TicketPrState:
        """Fetch the latest PR URL and whether auto-merge is currently permitted for `ticket_id`."""
        ...

    async def get_ticket_pr_url(self, ticket_id: int) -> str | None:
        """Fetch the latest pr_url for `ticket_id` from the server."""
        ...
