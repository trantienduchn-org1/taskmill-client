import asyncio
from contextlib import suppress
from datetime import UTC, datetime, timedelta

from taskmill_client.core.domain.harness import AgentRunError

# asyncio's clock stops while the machine sleeps, so the wait re-reads the wall clock this often.
CHECK_SECONDS: float = 30.0
# After a usage limit lifts, a moment longer before the agents start again.
MARGIN: timedelta = timedelta(seconds=60)
# When the limit gives no reset time, assume this.
DEFAULT: timedelta = timedelta(minutes=15)


class UsagePause:
    """One pause for all of the harness's workers: while the account's usage limit is hit, no
    agent starts a turn."""

    def __init__(self) -> None:
        self._until: datetime | None = None

    def pause_until(self, until: datetime) -> None:
        """Hold every worker until `until`, or longer if a pause already runs past it."""
        if self._until is None or until > self._until:
            self._until = until

    def pause_for(self, error: AgentRunError) -> None:
        """Hold every worker until the usage limit `error` reports lifts, plus `MARGIN`."""
        resets_at: datetime = datetime.now(UTC) + DEFAULT
        if error.resets_at is not None:
            with suppress(ValueError):
                resets_at = datetime.fromisoformat(error.resets_at)
        self.pause_until(resets_at + MARGIN)

    async def wait(self) -> None:
        """Return once no pause is running. The pause may be extended while waiting."""
        while self._until is not None:
            left: float = (self._until - datetime.now(UTC)).total_seconds()
            if left <= 0:
                self._until = None
                return
            await asyncio.sleep(min(left, CHECK_SECONDS))
