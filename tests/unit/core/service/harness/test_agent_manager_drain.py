import asyncio
import logging
import shutil
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from taskmill_client.core.domain.actor import Actor, ActorKind, Role
from taskmill_client.core.domain.fleet import AgentProvider, AgentStatus
from taskmill_client.core.domain.harness import (
    Agent,
    AgentActivity,
    AgentManifest,
    AgentOutput,
    AgentQuery,
    AgentQueryStatus,
    CompleteTurnOutcome,
    CompleteTurnResult,
    DaemonWorkRequest,
    StartTurnOutcome,
    StartTurnResult,
    TurnBundle,
    TurnFailure,
    TurnFailureReport,
)
from taskmill_client.core.domain.ticket import TicketStatus
from taskmill_client.core.service.harness.agent_manager import AgentManager
from taskmill_client.core.service.harness.agent_worker import AgentWorker
from taskmill_client.core.service.harness.usage_pause import UsagePause
from taskmill_client.pkg.skills import SkillFolder


class _BlockingRuntime:
    def __init__(self, turn_started: asyncio.Event, release_turn: asyncio.Event) -> None:
        self._turn_started = turn_started
        self._release_turn = release_turn

    async def query(self, _query: AgentQuery) -> AsyncIterator[AgentActivity | AgentOutput]:
        self._turn_started.set()
        await self._release_turn.wait()
        yield AgentOutput(
            session_id="sess-1",
            total_cost=0.1,
            status=AgentQueryStatus.COMPLETED,
            summary="done",
            activities=[],
        )


def _manifest(actor_id: int, username: str, archived_at: str | None = None) -> AgentManifest:
    return AgentManifest(
        actor_id=actor_id,
        username=username,
        role=Role.DEV,
        provider=AgentProvider.CLAUDE,
        model="claude-sonnet-4-6",
        permission_mode="default",
        effort="medium",
        allowed_tools=[],
        disallowed_tools=[],
        status=AgentStatus.IDLE,
        archived_at=archived_at,
        has_keys=True,
        active_key_fingerprints=[],
        agents_md="",
        opening_prompt="",
    )


def _worker(
    tmp_path: Path,
    username: str,
    control_plane: AsyncMock,
    runtime: _BlockingRuntime,
    usage_pause: UsagePause | None = None,
) -> AgentWorker:
    agent = Agent(
        actor=Actor(
            id=1,
            username=username,
            display_name=username,
            kind=ActorKind.AGENT,
            role="dev",
        ),
        role=Role.DEV,
        cwd=tmp_path / username,
        provider=AgentProvider.CLAUDE,
        model="claude-sonnet-4-6",
    )
    environment = MagicMock()
    environment.personal_mode = False
    environment.for_turn = AsyncMock(return_value=agent)
    environment.board_token = AsyncMock(return_value="tok")
    environment.env_for_role = AsyncMock(return_value={})
    environment.logins = AsyncMock(return_value=[])
    environment.require_skills = MagicMock()
    return AgentWorker(
        agent=agent,
        control_plane=control_plane,
        runtime=runtime,
        environment=environment,
        usage_pause=usage_pause or UsagePause(),
        opening_prompt="hello",
    )


def _busy_control_plane(request_id: int = 10) -> AsyncMock:
    request = DaemonWorkRequest(id=request_id, ticket_id=42)
    turn = TurnBundle(
        request_id=request_id,
        ticket_id=42,
        ticket_key="TH-1",
        ticket_status=TicketStatus.IN_PROGRESS,
        prompt="work",
        allowed_outputs=[AgentQueryStatus.COMPLETED],
        session_id="sess-1",
        turn_time_limit_min=5,
    )
    control_plane = AsyncMock()
    control_plane.list_requests = AsyncMock(return_value=[request])
    control_plane.start_turn = AsyncMock(
        return_value=StartTurnResult(outcome=StartTurnOutcome.STARTED, turn=turn)
    )
    control_plane.complete_turn = AsyncMock(
        return_value=CompleteTurnResult(outcome=CompleteTurnOutcome.APPLIED)
    )
    control_plane.fail_turn = AsyncMock()
    return control_plane


def _idle_control_plane(polled: asyncio.Event) -> AsyncMock:
    async def list_requests() -> list[DaemonWorkRequest]:
        polled.set()
        return []

    control_plane = AsyncMock()
    control_plane.list_requests = AsyncMock(side_effect=list_requests)
    control_plane.start_turn = AsyncMock()
    control_plane.complete_turn = AsyncMock()
    control_plane.fail_turn = AsyncMock()
    return control_plane


async def test_manager_drain_stops_loops_and_lets_inflight_turn_finish_while_stopping_idle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Setup
    monkeypatch.setattr(
        "taskmill_client.core.service.harness.agent_manager.key_is_usable",
        AsyncMock(return_value=True),
    )
    busy_manifest = _manifest(1, "busy-dev")
    idle_manifest = _manifest(2, "idle-dev")

    turn_started = asyncio.Event()
    release_turn = asyncio.Event()
    idle_polled = asyncio.Event()
    stream_started = asyncio.Event()

    busy_cp = _busy_control_plane()
    idle_cp = _idle_control_plane(idle_polled)

    workers: dict[str, AgentWorker] = {
        "busy-dev": _worker(
            tmp_path, "busy-dev", busy_cp, _BlockingRuntime(turn_started, release_turn)
        ),
        "idle-dev": _worker(
            tmp_path, "idle-dev", idle_cp, _BlockingRuntime(asyncio.Event(), asyncio.Event())
        ),
    }

    async def fake_stream() -> AsyncIterator[object]:
        stream_started.set()
        await asyncio.Event().wait()
        yield object()

    manager_cp = MagicMock()
    manager_cp.report_available_skills = AsyncMock()
    manager_cp.get_agents = AsyncMock(return_value=[busy_manifest, idle_manifest])
    manager_cp.stream = MagicMock(side_effect=fake_stream)

    manager = AgentManager(
        control_plane=manager_cp,
        worker_factory=lambda manifest, _key_file: workers[manifest.username],
        sandbox_root=tmp_path,
        agent_keys_dir=tmp_path,
        skills=SkillFolder(None),
        fleet_poll_seconds=60.0,
    )

    # Execute
    await manager.start()
    await asyncio.wait_for(turn_started.wait(), timeout=2.0)
    await asyncio.wait_for(idle_polled.wait(), timeout=2.0)
    await asyncio.wait_for(stream_started.wait(), timeout=2.0)

    drain_task = asyncio.create_task(manager.drain())
    await asyncio.sleep(0.05)

    # Idle worker exits promptly; busy worker stays alive until its turn finishes.
    assert not drain_task.done()
    assert workers["idle-dev"]._lock.is_locked is False
    assert workers["busy-dev"]._lock.is_locked is True
    assert manager.running_workers == {}
    assert manager._poll_task is None
    assert manager._stream_task is None

    # Additional syncs after drain starts must be ignored.
    calls_before_sync = manager_cp.get_agents.await_count
    await manager.sync_once()
    assert manager_cp.get_agents.await_count == calls_before_sync

    release_turn.set()
    await asyncio.wait_for(drain_task, timeout=2.0)

    # Assert
    assert workers["busy-dev"]._lock.is_locked is False
    busy_cp.complete_turn.assert_awaited_once()
    busy_cp.fail_turn.assert_not_awaited()
    idle_cp.start_turn.assert_not_awaited()


async def test_manager_stop_during_drain_cancels_inflight_turn_and_reports_interrupted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Setup
    monkeypatch.setattr(
        "taskmill_client.core.service.harness.agent_manager.key_is_usable",
        AsyncMock(return_value=True),
    )
    busy_manifest = _manifest(1, "busy-dev")
    turn_started = asyncio.Event()
    release_turn = asyncio.Event()
    busy_cp = _busy_control_plane()
    busy_worker = _worker(
        tmp_path, "busy-dev", busy_cp, _BlockingRuntime(turn_started, release_turn)
    )

    async def fake_stream() -> AsyncIterator[object]:
        await asyncio.Event().wait()
        yield object()

    manager_cp = MagicMock()
    manager_cp.report_available_skills = AsyncMock()
    manager_cp.get_agents = AsyncMock(return_value=[busy_manifest])
    manager_cp.stream = MagicMock(side_effect=fake_stream)

    manager = AgentManager(
        control_plane=manager_cp,
        worker_factory=lambda _manifest, _key_file: busy_worker,
        sandbox_root=tmp_path,
        agent_keys_dir=tmp_path,
        skills=SkillFolder(None),
        fleet_poll_seconds=60.0,
    )

    # Execute
    await manager.start()
    await asyncio.wait_for(turn_started.wait(), timeout=2.0)

    drain_task = asyncio.create_task(manager.drain())
    await asyncio.sleep(0.05)
    assert not drain_task.done()

    # Escalate mid-drain (mirrors SIGTERM arriving after SIGUSR1)
    drain_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await drain_task
    await asyncio.wait_for(manager.stop(), timeout=2.0)

    # Assert
    assert busy_worker._lock.is_locked is False
    busy_cp.complete_turn.assert_not_awaited()
    busy_cp.fail_turn.assert_awaited_once()
    report: TurnFailureReport = busy_cp.fail_turn.await_args.args[1]
    assert report.kind is TurnFailure.INTERRUPTED


async def test_worker_drain_exits_promptly_when_blocked_in_usage_pause(tmp_path: Path) -> None:
    # Setup
    listed = asyncio.Event()

    async def list_requests() -> list[DaemonWorkRequest]:
        listed.set()
        return [DaemonWorkRequest(id=10, ticket_id=42)]

    control_plane = AsyncMock()
    control_plane.list_requests = AsyncMock(side_effect=list_requests)
    control_plane.start_turn = AsyncMock()
    control_plane.fail_turn = AsyncMock()

    pause = UsagePause()
    pause.pause_until(datetime.now(UTC) + timedelta(hours=1))

    worker = _worker(
        tmp_path,
        "paused-dev",
        control_plane,
        _BlockingRuntime(asyncio.Event(), asyncio.Event()),
        usage_pause=pause,
    )

    # Execute
    await worker.start()
    await asyncio.wait_for(listed.wait(), timeout=2.0)
    await asyncio.sleep(0.05)
    await asyncio.wait_for(worker.drain(), timeout=2.0)

    # Assert
    assert worker._lock.is_locked is False
    control_plane.start_turn.assert_not_awaited()
    control_plane.fail_turn.assert_not_awaited()


_ARCHIVED_AT = "2026-11-30T00:00:00Z"


def _idle_worker(root: Path, username: str) -> AgentWorker:
    idle_rt = _BlockingRuntime(asyncio.Event(), asyncio.Event())
    return _worker(root, username, _idle_control_plane(asyncio.Event()), idle_rt)


def _make_manager(
    tmp_path: Path,
    get_agents: AsyncMock,
    worker: AgentWorker | None = None,
    monkeypatch: pytest.MonkeyPatch | None = None,
    keys_dir: Path | None = None,
) -> AgentManager:
    if monkeypatch is not None:
        monkeypatch.setattr(
            "taskmill_client.core.service.harness.agent_manager.key_is_usable",
            AsyncMock(return_value=True),
        )

    async def fake_stream() -> AsyncIterator[object]:
        await asyncio.Event().wait()
        yield object()

    manager_cp = MagicMock(
        report_available_skills=AsyncMock(),
        get_agents=get_agents,
        stream=MagicMock(side_effect=fake_stream),
    )

    def factory(_m: AgentManifest, _k: Path) -> AgentWorker:
        assert worker is not None
        return worker

    return AgentManager(
        manager_cp, factory, tmp_path, keys_dir or tmp_path, SkillFolder(None), 60.0
    )


async def test_sync_once_should_remove_archived_idle_runspace_and_keep_live_and_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Setup
    sandbox_root, keys_dir = tmp_path / "sandbox", tmp_path / "keys"
    keys_dir.mkdir()
    old_dir = sandbox_root / "old-dev"
    (old_dir / "_repos").mkdir(parents=True)
    old_key = keys_dir / "old-dev.pem"
    old_key.write_text("private-key")
    manifests = [_manifest(1, "old-dev", _ARCHIVED_AT), _manifest(2, "live-dev")]
    manager = _make_manager(
        sandbox_root,
        AsyncMock(return_value=manifests),
        _idle_worker(sandbox_root, "live-dev"),
        monkeypatch,
        keys_dir,
    )

    # Execute
    await manager.sync_once()
    await manager._wait_cleanup_tasks()
    await manager.stop()

    # Assert
    assert not old_dir.exists()
    assert (sandbox_root / "live-dev").is_dir()
    assert old_key.is_file()


async def test_reconcile_fleet_should_defer_runspace_cleanup_until_retiring_turn_drains(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Setup: guard is `_retiring` holding the draining worker until `_release` sets `_resync`.
    turn_started, release_turn, resynced = asyncio.Event(), asyncio.Event(), asyncio.Event()
    busy_cp = _busy_control_plane()
    busy_worker = _worker(
        tmp_path, "busy-dev", busy_cp, _BlockingRuntime(turn_started, release_turn)
    )
    manifests: list[AgentManifest] = [_manifest(1, "busy-dev")]

    async def get_agents() -> list[AgentManifest]:
        if release_turn.is_set():
            resynced.set()
        return manifests

    manager = _make_manager(tmp_path, AsyncMock(side_effect=get_agents), busy_worker, monkeypatch)

    # Execute
    await manager.start()
    await asyncio.wait_for(turn_started.wait(), timeout=2.0)
    manifests = [_manifest(1, "busy-dev", _ARCHIVED_AT)]
    await manager.sync_once()

    # Assert while turn is in flight: retiring, runspace intact, no cleanup scheduled.
    assert 1 in manager._retiring and 1 not in manager._cleanup_tasks
    assert (tmp_path / "busy-dev").is_dir()

    release_turn.set()
    await asyncio.wait_for(manager.wait_retired(), timeout=2.0)
    await asyncio.wait_for(resynced.wait(), timeout=2.0)
    await manager.drain()

    assert not (tmp_path / "busy-dev").exists()
    busy_cp.complete_turn.assert_awaited_once()
    busy_cp.fail_turn.assert_not_awaited()


async def test_sync_once_should_isolate_cleanup_error_from_other_agents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # Setup
    broken_dir, other_dir = tmp_path / "broken-dev", tmp_path / "other-old"
    broken_dir.mkdir()
    other_dir.mkdir()
    real_rmtree = shutil.rmtree

    def _flaky_rmtree(path: Path) -> None:
        if Path(path) == broken_dir:
            raise PermissionError("denied")
        real_rmtree(path)

    monkeypatch.setattr(shutil, "rmtree", _flaky_rmtree)
    manifests = [
        _manifest(1, "broken-dev", _ARCHIVED_AT),
        _manifest(2, "other-old", _ARCHIVED_AT),
        _manifest(3, "live-dev"),
    ]
    manager = _make_manager(
        tmp_path, AsyncMock(return_value=manifests), _idle_worker(tmp_path, "live-dev"), monkeypatch
    )

    # Execute
    with caplog.at_level(logging.WARNING):
        await manager.sync_once()
        await manager._wait_cleanup_tasks()
    live_running = 3 in manager.running_workers
    await manager.stop()

    # Assert
    assert broken_dir.is_dir() and not other_dir.exists() and live_running
    assert any(r.levelno == logging.WARNING and "broken-dev" in r.message for r in caplog.records)
