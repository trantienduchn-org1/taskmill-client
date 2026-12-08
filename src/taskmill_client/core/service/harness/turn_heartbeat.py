import asyncio
import logging
from contextlib import suppress

from taskmill_client.core.domain.errors import ConflictError, NotFoundError
from taskmill_client.core.port.daemon_control_plane import DaemonControlPlane

logger: logging.Logger = logging.getLogger(__name__)
DEFAULT_TURN_HEARTBEAT_INTERVAL_SECONDS: float = 60.0


class TurnLeaseLostError(Exception):
    """Raised when the server rejects a turn heartbeat with 409 Conflict (lease fenced)."""


async def run_turn_heartbeat(
    control_plane: DaemonControlPlane,
    request_id: int,
    agent_username: str,
    interval_seconds: float,
    lease_lost: asyncio.Event,
) -> None:
    """Send an immediate heartbeat and repeat every `interval_seconds` until cancelled or fenced."""
    wait_event: asyncio.Event = asyncio.Event()
    while True:
        try:
            await control_plane.heartbeat_turn(request_id)
        except ConflictError:
            logger.warning(
                "%s heartbeat for request %s rejected (409 fenced); aborting turn",
                agent_username,
                request_id,
            )
            lease_lost.set()
            return
        except NotFoundError:
            logger.warning(
                "%s server does not support turn heartbeat (404); "
                "stopping heartbeat for request %s",
                agent_username,
                request_id,
            )
            return
        except Exception:
            logger.warning(
                "%s heartbeat for request %s failed; retrying on next tick",
                agent_username,
                request_id,
                exc_info=True,
            )
        # Use asyncio.timeout + Event.wait rather than asyncio.sleep so unit tests that monkeypatch
        # asyncio.sleep (e.g. end-of-turn retry tests) cannot spin-loop or observe heartbeat ticks.
        with suppress(TimeoutError):
            async with asyncio.timeout(interval_seconds):
                await wait_event.wait()
