import logging
from collections.abc import AsyncIterator
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from taskmill_client.core.domain.actor import Role
from taskmill_client.core.domain.errors import UnauthorizedError
from taskmill_client.core.domain.fleet import AgentProvider, AgentStatus
from taskmill_client.core.domain.harness import AgentManifest, ManagerEvent, ManagerEventKind
from taskmill_client.core.service.harness.agent_manager import AgentManager
from taskmill_client.pkg.skills import SkillFolder


async def test_unauthorized_halt_suggests_current_login_and_up_commands(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    control_plane = MagicMock()
    control_plane.get_agents = AsyncMock(side_effect=UnauthorizedError("expired"))
    manager = AgentManager(
        control_plane=control_plane,
        worker_factory=MagicMock(),
        sandbox_root=tmp_path,
        agent_keys_dir=tmp_path,
        skills=SkillFolder(None),
    )

    with caplog.at_level(logging.ERROR):
        await manager.sync_once()

    assert manager.halted.is_set()
    assert "taskmill login" in caplog.text
    assert "taskmill up" in caplog.text
    assert "taskmill client" not in caplog.text


def _manifest(actor_id: int, username: str, role: Role) -> AgentManifest:
    return AgentManifest(
        actor_id=actor_id,
        username=username,
        role=role,
        provider=AgentProvider.CLAUDE,
        model="claude-sonnet-4-6",
        permission_mode="default",
        effort="medium",
        allowed_tools=[],
        disallowed_tools=[],
        status=AgentStatus.IDLE,
        archived_at=None,
        has_keys=True,
        active_key_fingerprints=[],
        agents_md="",
        opening_prompt="",
    )


async def test_validate_roles_runs_once_and_later_syncs_skip_only_unconfigured_agents(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    dev = _manifest(1, "dev-1", Role.DEV)
    reviewer = _manifest(2, "rev-1", Role.REVIEWER)

    control_plane = MagicMock()
    control_plane.get_agents = AsyncMock(side_effect=[[dev], [dev, reviewer], [dev, reviewer]])
    control_plane.report_available_skills = AsyncMock()

    validate_calls: list[set[Role]] = []
    reconciled_usernames: list[str] = []

    manager = AgentManager(
        control_plane=control_plane,
        worker_factory=MagicMock(),
        sandbox_root=tmp_path,
        agent_keys_dir=tmp_path,
        skills=SkillFolder(None),
        validate_roles=lambda roles: validate_calls.append(set(roles)),
        allowed_roles={Role.DEV},
    )

    async def fake_reconcile(manifest: AgentManifest, available: list[str]) -> None:
        reconciled_usernames.append(manifest.username)

    monkeypatch.setattr(manager, "_reconcile_agent", fake_reconcile)

    with caplog.at_level(logging.WARNING):
        await manager.sync_once()
        await manager.sync_once()
        await manager.sync_once()

    assert validate_calls == [{Role.DEV}]
    assert reconciled_usernames == ["dev-1", "dev-1", "dev-1"]
    skip_logs = [r.message for r in caplog.records if "Skipping agent rev-1" in r.message]
    assert len(skip_logs) == 1


async def test_sync_skills_links_all_available_into_agents_skills_and_symlinks_claude_skills(
    tmp_path: Path,
) -> None:
    skill_root = tmp_path / "handbook-skills"
    for name in ("dev", "python", "taskmill-agent-workflow"):
        (skill_root / name).mkdir(parents=True)
        (skill_root / name / "SKILL.md").write_text(f"# {name}")

    sandbox_root = tmp_path / "sandbox"
    # Pre-create an old real .claude/skills directory to verify migration to symlink
    old_claude_skills = sandbox_root / "dev-1" / ".claude" / "skills"
    old_claude_skills.mkdir(parents=True)
    (old_claude_skills / "stale").write_text("old")

    control_plane = MagicMock()
    control_plane.report_available_skills = AsyncMock()
    manager = AgentManager(
        control_plane=control_plane,
        worker_factory=MagicMock(),
        sandbox_root=sandbox_root,
        agent_keys_dir=tmp_path,
        skills=SkillFolder(skill_root),
    )

    await manager.report_available_skills()
    control_plane.report_available_skills.assert_awaited_once_with(
        ["dev", "python", "taskmill-agent-workflow"]
    )

    dev = _manifest(1, "dev-1", Role.DEV)
    manager._sync_skills(dev, ["dev", "python", "taskmill-agent-workflow"])

    agents_skills = sandbox_root / "dev-1" / ".agents" / "skills"
    assert sorted(p.name for p in agents_skills.iterdir()) == [
        "dev",
        "python",
        "taskmill-agent-workflow",
    ]
    assert all(p.is_symlink() for p in agents_skills.iterdir())
    claude_skills = sandbox_root / "dev-1" / ".claude" / "skills"
    assert claude_skills.is_symlink()
    assert claude_skills.readlink() == Path("..") / ".agents" / "skills"
    assert sorted(p.name for p in claude_skills.iterdir()) == [
        "dev",
        "python",
        "taskmill-agent-workflow",
    ]


async def test_stream_loop_should_log_work_changed_and_fleet_changed_at_debug_only(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Setup
    worker = MagicMock()
    worker.wake = MagicMock()
    control_plane = MagicMock()
    manager = AgentManager(
        control_plane=control_plane,
        worker_factory=MagicMock(),
        sandbox_root=tmp_path,
        agent_keys_dir=tmp_path,
        skills=SkillFolder(None),
    )
    manager._workers[7] = worker
    sync_once = AsyncMock()
    monkeypatch.setattr(manager, "sync_once", sync_once)

    async def fake_stream() -> AsyncIterator[ManagerEvent]:
        yield ManagerEvent(kind=ManagerEventKind.WORK_CHANGED, actor_id=7)
        yield ManagerEvent(kind=ManagerEventKind.FLEET_CHANGED)
        manager._stopping = True

    control_plane.stream = MagicMock(side_effect=fake_stream)

    # Execute (INFO level)
    with caplog.at_level(logging.INFO):
        await manager._stream_loop()

    # Assert (not emitted at INFO, actions still called)
    assert "work_changed received" not in caplog.text
    assert "fleet_changed received" not in caplog.text
    worker.wake.assert_called_once()
    sync_once.assert_awaited_once()

    # Execute (DEBUG level)
    caplog.clear()
    manager._stopping = False
    with caplog.at_level(logging.DEBUG):
        await manager._stream_loop()

    # Assert (emitted at DEBUG)
    debug_messages = [r.message for r in caplog.records if r.levelno == logging.DEBUG]
    assert any("work_changed received for actor 7; waking worker" in m for m in debug_messages)
    assert any(
        "fleet_changed received via SSE stream; triggering sync" in m for m in debug_messages
    )
