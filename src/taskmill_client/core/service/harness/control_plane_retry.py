import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence

from taskmill_client.core.domain.errors import TransientControlPlaneError

logger: logging.Logger = logging.getLogger(__name__)
DEFAULT_END_OF_TURN_RETRY_DELAYS: tuple[float, ...] = (1.0, 2.0, 4.0, 8.0)


def is_transient_control_plane_error(error: Exception) -> bool:
    """Allowlist of transient control-plane errors safe to retry on idempotent calls."""
    return isinstance(error, TransientControlPlaneError | TimeoutError | ConnectionError)


async def retry_transient_control_plane_call[T](
    call: Callable[[], Awaitable[T]],
    *,
    delays: Sequence[float],
    operation: str,
    agent: str,
    request_id: int,
    ticket: str,
) -> T:
    """Run an idempotent end-of-turn control-plane call, retrying transient errors over `delays`."""
    schedule: tuple[float, ...] = tuple(delays)
    total_attempts: int = len(schedule) + 1
    attempt: int = 0
    while True:
        try:
            return await call()
        except Exception as error:
            if not is_transient_control_plane_error(error) or attempt >= len(schedule):
                raise
            delay: float = schedule[attempt]
            attempt += 1
            logger.warning(
                "%s transient error %s request %s on %s (attempt %s/%s); retrying in %.1fs: %s",
                agent,
                operation,
                request_id,
                ticket,
                attempt,
                total_attempts,
                delay,
                error,
            )
            await asyncio.sleep(delay)
