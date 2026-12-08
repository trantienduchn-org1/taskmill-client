import re
from enum import StrEnum
from pathlib import Path

# Full GitHub pull request URL format accepted by `set_pr` and `PullRequestGateway`.
PULL_REQUEST_URL: re.Pattern[str] = re.compile(
    r"https://github\.com/([\w.-]+)/([\w.-]+)/pull/(\d+)"
)


class TicketStatus(StrEnum):
    """The ticket's real state. Every board shows one column per value, in this order."""

    BACKLOG = "backlog"
    TODO = "todo"
    IN_PROGRESS = "in_progress"
    IN_TEST = "in_test"
    IN_REVIEW = "in_review"
    DONE = "done"
    CANCELLED = "cancelled"

    def is_closed(self) -> bool:
        return self in (TicketStatus.DONE, TicketStatus.CANCELLED)

    def is_workable(self) -> bool:
        """Open and out of Backlog: an agent holding the ticket has a turn on it."""
        return not self.is_closed() and self is not TicketStatus.BACKLOG


def is_safe_ticket_key(ticket_key: str) -> bool:
    """Return True when ``ticket_key`` is a single safe path segment."""
    if not ticket_key or ticket_key in (".", ".."):
        return False
    if "/" in ticket_key or "\\" in ticket_key or "\x00" in ticket_key:
        return False
    path = Path(ticket_key)
    return not path.is_absolute() and path.name == ticket_key
