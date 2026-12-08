import asyncio
from unittest.mock import AsyncMock, MagicMock

from taskmill_client.app.client.runner import until_stopped_or_halted


def _fake_manager() -> MagicMock:
    manager = MagicMock()
    manager.halted = asyncio.Event()
    manager.drain = AsyncMock()
    manager.wait_retired = AsyncMock()
    return manager


async def test_until_stopped_or_halted_drains_on_drain_event() -> None:
    # Setup
    manager = _fake_manager()
    drain_started = asyncio.Event()
    release_drain = asyncio.Event()
    drain_completed = False

    async def slow_drain() -> None:
        nonlocal drain_completed
        drain_started.set()
        await release_drain.wait()
        drain_completed = True

    manager.drain = AsyncMock(side_effect=slow_drain)
    stop_event = asyncio.Event()
    drain_event = asyncio.Event()

    # Execute
    waiter = asyncio.create_task(until_stopped_or_halted(manager, stop_event, drain_event))
    drain_event.set()
    await asyncio.wait_for(drain_started.wait(), timeout=2.0)
    assert not waiter.done()

    release_drain.set()
    await asyncio.wait_for(waiter, timeout=2.0)

    # Assert
    assert drain_completed is True
    manager.drain.assert_awaited_once()
    manager.wait_retired.assert_not_awaited()


async def test_until_stopped_or_halted_returns_immediately_on_stop_event() -> None:
    # Setup
    manager = _fake_manager()
    stop_event = asyncio.Event()
    drain_event = asyncio.Event()

    # Execute
    waiter = asyncio.create_task(until_stopped_or_halted(manager, stop_event, drain_event))
    stop_event.set()
    await asyncio.wait_for(waiter, timeout=2.0)

    # Assert
    manager.drain.assert_not_awaited()
    manager.wait_retired.assert_not_awaited()


async def test_until_stopped_or_halted_escalates_to_forceful_stop_when_stop_arrives_mid_drain() -> (
    None
):
    # Setup
    manager = _fake_manager()
    drain_started = asyncio.Event()
    drain_cancelled = False

    async def blocking_drain() -> None:
        nonlocal drain_cancelled
        drain_started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            drain_cancelled = True
            raise

    manager.drain = AsyncMock(side_effect=blocking_drain)
    stop_event = asyncio.Event()
    drain_event = asyncio.Event()

    # Execute
    waiter = asyncio.create_task(until_stopped_or_halted(manager, stop_event, drain_event))
    drain_event.set()
    await asyncio.wait_for(drain_started.wait(), timeout=2.0)
    assert not waiter.done()

    stop_event.set()
    await asyncio.wait_for(waiter, timeout=2.0)

    # Assert
    assert drain_cancelled is True
    manager.drain.assert_awaited_once()


async def test_until_stopped_or_halted_prefers_stop_when_both_signals_are_already_set() -> None:
    # Setup
    manager = _fake_manager()
    stop_event = asyncio.Event()
    drain_event = asyncio.Event()
    stop_event.set()
    drain_event.set()

    # Execute
    await asyncio.wait_for(until_stopped_or_halted(manager, stop_event, drain_event), timeout=2.0)

    # Assert
    manager.drain.assert_not_awaited()
