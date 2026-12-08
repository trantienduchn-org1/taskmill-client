import asyncio
import logging
import threading
from collections.abc import AsyncIterator
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from taskmill_client.core.domain.actor import Role
from taskmill_client.core.domain.fleet import AgentProvider, AgentStatus
from taskmill_client.core.domain.harness import AgentManifest
from taskmill_client.core.service.harness.agent_manager import AgentManager
from taskmill_client.core.service.harness.agent_runspace_cleanup import (
    CleanupOutcome,
    cleanup_agent_runspace,
)
from taskmill_client.core.service.harness.agent_worker import AgentWorker
from taskmill_client.pkg.daemon_lock import DaemonLock
from taskmill_client.pkg.skills import SkillFolder

_ARCHIVED_AT = "2026-04-01T00:00:00Z"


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


def _dummy_worker(username: str) -> AgentWorker:
    worker = MagicMock(spec=AgentWorker)
    worker.agent = MagicMock()
    worker.agent.actor.username = username
    worker.start = AsyncMock()
    worker.stop = AsyncMock()
    worker.drain = AsyncMock()
    worker.opening_prompt = ""
    return worker


def _make_manager(
    sandbox_root: Path,
    get_agents: AsyncMock,
    monkeypatch: pytest.MonkeyPatch | None = None,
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

    def factory(m: AgentManifest, _k: Path) -> AgentWorker:
        return _dummy_worker(m.username)

    return AgentManager(manager_cp, factory, sandbox_root, sandbox_root, SkillFolder(None), 60.0)


@pytest.mark.parametrize("unsafe_name", ["", ".", "..", "../escape", "a/b", "a\\b"])
async def test_sync_once_should_reject_unsafe_usernames_before_cleanup_and_not_repeat(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    unsafe_name: str,
) -> None:
    # Setup
    sandbox_root = tmp_path / "sandbox"
    sandbox_root.mkdir()
    outside_keep = tmp_path / "keep.txt"
    outside_keep.write_text("safe")
    cleanup_spy = MagicMock(wraps=cleanup_agent_runspace)
    monkeypatch.setattr(
        "taskmill_client.core.service.harness.agent_manager.cleanup_agent_runspace",
        cleanup_spy,
    )
    manager = _make_manager(
        sandbox_root,
        AsyncMock(return_value=[_manifest(10, unsafe_name, _ARCHIVED_AT)]),
    )

    # Execute
    with caplog.at_level(logging.WARNING):
        await manager.sync_once()
        await manager.sync_once()
        await manager._wait_cleanup_tasks()

    # Assert
    cleanup_spy.assert_not_called()
    assert manager._cleanup_tasks == {}
    assert 10 in manager._settled_runspace_cleanups
    assert outside_keep.is_file()
    warnings = [
        r for r in caplog.records if r.levelno == logging.WARNING and "Refusing" in r.message
    ]
    assert len(warnings) == 1


async def test_sync_once_should_settle_symlink_target_without_repeated_tasks_or_warnings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Setup
    sandbox_root = tmp_path / "sandbox"
    sandbox_root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    secret = outside / "secret.txt"
    secret.write_text("keep")
    link = sandbox_root / "link-dev"
    link.symlink_to(outside)

    cleanup_spy = MagicMock(wraps=cleanup_agent_runspace)
    monkeypatch.setattr(
        "taskmill_client.core.service.harness.agent_manager.cleanup_agent_runspace",
        cleanup_spy,
    )
    manager = _make_manager(
        sandbox_root,
        AsyncMock(return_value=[_manifest(11, "link-dev", _ARCHIVED_AT)]),
    )

    # Execute
    with caplog.at_level(logging.WARNING):
        for _ in range(3):
            await manager.sync_once()
            await manager._wait_cleanup_tasks()

    # Assert
    assert secret.is_file()
    assert link.is_symlink()
    assert cleanup_spy.call_count == 1
    assert 11 in manager._settled_runspace_cleanups
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1


async def test_sync_once_should_settle_dangling_symlink_without_repeated_tasks_or_warnings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Setup
    sandbox_root = tmp_path / "sandbox"
    sandbox_root.mkdir()
    dangling = sandbox_root / "dangling-dev"
    dangling.symlink_to(tmp_path / "does-not-exist")

    cleanup_spy = MagicMock(wraps=cleanup_agent_runspace)
    monkeypatch.setattr(
        "taskmill_client.core.service.harness.agent_manager.cleanup_agent_runspace",
        cleanup_spy,
    )
    manager = _make_manager(
        sandbox_root,
        AsyncMock(return_value=[_manifest(12, "dangling-dev", _ARCHIVED_AT)]),
    )

    # Execute
    with caplog.at_level(logging.WARNING):
        for _ in range(3):
            await manager.sync_once()
            await manager._wait_cleanup_tasks()

    # Assert
    assert dangling.is_symlink()
    assert cleanup_spy.call_count == 1
    assert 12 in manager._settled_runspace_cleanups
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1


async def test_sync_once_should_settle_absent_runspace_without_repeated_tasks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Setup
    sandbox_root = tmp_path / "sandbox"
    sandbox_root.mkdir()
    cleanup_spy = MagicMock(wraps=cleanup_agent_runspace)
    monkeypatch.setattr(
        "taskmill_client.core.service.harness.agent_manager.cleanup_agent_runspace",
        cleanup_spy,
    )
    manager = _make_manager(
        sandbox_root,
        AsyncMock(return_value=[_manifest(14, "absent-dev", _ARCHIVED_AT)]),
    )

    # Execute
    with caplog.at_level(logging.WARNING):
        await manager.sync_once()
        await manager._wait_cleanup_tasks()
        await manager.sync_once()
        await manager._wait_cleanup_tasks()

    # Assert
    assert cleanup_spy.call_count == 1
    assert 14 in manager._settled_runspace_cleanups
    assert [r for r in caplog.records if r.levelno == logging.WARNING] == []


async def test_sync_once_should_retry_locked_runspace_after_lock_release(
    tmp_path: Path,
) -> None:
    # Setup
    sandbox_root = tmp_path / "sandbox"
    locked_dir = sandbox_root / "locked-dev"
    locked_dir.mkdir(parents=True)
    lock = DaemonLock(locked_dir / ".daemon.lock")
    manager = _make_manager(
        sandbox_root,
        AsyncMock(return_value=[_manifest(15, "locked-dev", _ARCHIVED_AT)]),
    )

    # Execute: first sync while locked leaves runspace intact and unsettled.
    lock.acquire()
    try:
        await manager.sync_once()
        await manager._wait_cleanup_tasks()
        assert locked_dir.is_dir()
        assert 15 not in manager._settled_runspace_cleanups
    finally:
        lock.release()

    # Execute: second sync after lock release removes runspace and settles.
    await manager.sync_once()
    await manager._wait_cleanup_tasks()

    # Assert
    assert not locked_dir.exists()
    assert 15 in manager._settled_runspace_cleanups


async def test_reconcile_fleet_should_clear_settled_marker_when_actor_becomes_live_again(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Setup
    sandbox_root = tmp_path / "sandbox"
    sandbox_root.mkdir()
    manifests: list[AgentManifest] = [_manifest(13, "reborn-dev", _ARCHIVED_AT)]
    manager = _make_manager(
        sandbox_root,
        AsyncMock(side_effect=lambda: manifests),
        monkeypatch,
    )

    # Execute: archived & absent -> settled
    await manager.sync_once()
    await manager._wait_cleanup_tasks()
    assert 13 in manager._settled_runspace_cleanups

    # Actor becomes live again -> settled marker cleared
    manifests = [_manifest(13, "reborn-dev", archived_at=None)]
    await manager.sync_once()
    assert 13 not in manager._settled_runspace_cleanups

    # Actor archived again -> worker retires, then resync cleans up runspace
    reborn_dir = sandbox_root / "reborn-dev"
    assert reborn_dir.is_dir()
    manifests = [_manifest(13, "reborn-dev", _ARCHIVED_AT)]
    await manager.sync_once()
    await manager.wait_retired()
    await manager.sync_once()
    await manager._wait_cleanup_tasks()
    await manager.stop()

    # Assert
    assert not reborn_dir.exists()
    assert 13 in manager._settled_runspace_cleanups


@pytest.mark.parametrize("shutdown_method", ["stop", "drain"])
async def test_runspace_cleanup_should_run_outside_lock_deduplicate_and_await_on_shutdown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shutdown_method: str
) -> None:
    # Setup: guard is background task in `_cleanup_tasks` outside `_lock`, awaited on shutdown.
    (tmp_path / "slow-dev").mkdir()
    started, allow_finish, calls = threading.Event(), threading.Event(), 0

    def _blocking_cleanup(_root: Path, _username: str) -> CleanupOutcome:
        nonlocal calls
        calls += 1
        started.set()
        allow_finish.wait(timeout=5.0)
        return CleanupOutcome.REMOVED

    monkeypatch.setattr(
        "taskmill_client.core.service.harness.agent_manager.cleanup_agent_runspace",
        _blocking_cleanup,
    )
    manager = _make_manager(
        tmp_path, AsyncMock(return_value=[_manifest(7, "slow-dev", _ARCHIVED_AT)])
    )
    waiting_for_cleanup = asyncio.Event()
    orig_wait_cleanup_tasks = manager._wait_cleanup_tasks

    async def _observed_wait_cleanup_tasks() -> None:
        waiting_for_cleanup.set()
        await orig_wait_cleanup_tasks()

    monkeypatch.setattr(manager, "_wait_cleanup_tasks", _observed_wait_cleanup_tasks)

    # Execute & Assert
    await manager.sync_once()
    assert await asyncio.to_thread(started.wait, 2.0)
    await asyncio.wait_for(manager.sync_once(), timeout=1.0)
    assert calls == 1

    shutdown_task = asyncio.create_task(getattr(manager, shutdown_method)())
    await asyncio.wait_for(waiting_for_cleanup.wait(), timeout=2.0)
    await asyncio.sleep(0)
    assert not shutdown_task.done()

    allow_finish.set()
    await asyncio.wait_for(shutdown_task, timeout=2.0)
    assert calls == 1 and manager._cleanup_tasks == {}
