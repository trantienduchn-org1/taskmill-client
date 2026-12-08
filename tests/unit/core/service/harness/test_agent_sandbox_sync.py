import asyncio
import logging
import os
from collections.abc import AsyncIterator
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from taskmill_client.core.domain.actor import Role
from taskmill_client.core.domain.fleet import PROTOCOL_SKILL_NAME, AgentProvider, AgentStatus
from taskmill_client.core.domain.harness import AgentManifest
from taskmill_client.core.service.harness.agent_manager import AgentManager
from taskmill_client.core.service.harness.agent_sandbox_sync import sync_protocol_skill
from taskmill_client.core.service.harness.agent_worker import AgentWorker
from taskmill_client.pkg.skills import SkillFolder


def _manifest(
    actor_id: int = 1,
    username: str = "dev-1",
    *,
    agents_md: str = "",
    protocol_skill: str = "",
) -> AgentManifest:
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
        archived_at=None,
        has_keys=True,
        active_key_fingerprints=[],
        agents_md=agents_md,
        protocol_skill=protocol_skill,
        opening_prompt="/{role_skill} {skills}",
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


def test_sync_protocol_skill_writes_on_diff_and_restores_tampered_file(tmp_path: Path) -> None:
    sandbox = tmp_path / "sandbox"
    (sandbox / "dev-1").mkdir(parents=True)
    content_v1 = "---\nname: taskmill-protocol\n---\n\n# v1\n"
    m1 = _manifest(protocol_skill=content_v1)

    sync_protocol_skill(sandbox, m1)
    skill_file = sandbox / "dev-1" / ".agents" / "skills" / PROTOCOL_SKILL_NAME / "SKILL.md"
    assert skill_file.read_text(encoding="utf-8") == content_v1

    # Write-on-diff: unchanged content leaves mtime untouched
    os.utime(skill_file, (1_700_000_000, 1_700_000_000))
    sync_protocol_skill(sandbox, m1)
    assert int(skill_file.stat().st_mtime) == 1_700_000_000

    # Tampered file is restored on next sync
    skill_file.write_text("# tampered\n", encoding="utf-8")
    sync_protocol_skill(sandbox, m1)
    assert skill_file.read_text(encoding="utf-8") == content_v1

    # Empty protocol_skill removes the directory
    sync_protocol_skill(sandbox, _manifest(protocol_skill=""))
    assert not skill_file.parent.exists()


def test_sync_protocol_skill_unlinks_agent_created_symlinks_before_writing(tmp_path: Path) -> None:
    sandbox = tmp_path / "sandbox"
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    skills_dir = sandbox / "dev-1" / ".agents" / "skills"
    skills_dir.mkdir(parents=True)
    (skills_dir / PROTOCOL_SKILL_NAME).symlink_to(outside)

    content = "---\nname: taskmill-protocol\n---\n\n# server copy\n"
    sync_protocol_skill(sandbox, _manifest(protocol_skill=content))

    skill_dir = skills_dir / PROTOCOL_SKILL_NAME
    assert not skill_dir.is_symlink()
    assert (skill_dir / "SKILL.md").read_text(encoding="utf-8") == content
    assert outside.read_text(encoding="utf-8") == "secret"


async def test_agent_manager_ignores_reserved_skill_in_skill_path_and_keeps_server_copy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    sandbox_root = tmp_path / "sandbox"
    agent_keys_dir = tmp_path / "keys"
    skills_root = tmp_path / "skills"
    sandbox_root.mkdir()
    agent_keys_dir.mkdir()
    (skills_root / "dev").mkdir(parents=True)
    (skills_root / "dev" / "SKILL.md").write_text("# user dev\n", encoding="utf-8")
    (skills_root / PROTOCOL_SKILL_NAME).mkdir(parents=True)
    (skills_root / PROTOCOL_SKILL_NAME / "SKILL.md").write_text(
        "# user shadowed protocol\n", encoding="utf-8"
    )

    monkeypatch.setattr(
        "taskmill_client.core.service.harness.agent_manager.key_is_usable",
        AsyncMock(return_value=True),
    )

    async def fake_stream() -> AsyncIterator[object]:
        await asyncio.Event().wait()
        yield object()

    server_protocol = "---\nname: taskmill-protocol\n---\n\n# server protocol\n"
    manifest = _manifest(1, "dev-1", agents_md="# invariants", protocol_skill=server_protocol)
    manager_cp = MagicMock(
        report_available_skills=AsyncMock(),
        get_agents=AsyncMock(return_value=[manifest]),
        register_key=AsyncMock(),
        stream=MagicMock(side_effect=fake_stream),
    )

    manager = AgentManager(
        manager_cp,
        lambda m, _k: _dummy_worker(m.username),
        sandbox_root,
        agent_keys_dir,
        SkillFolder(skills_root),
        60.0,
    )

    with caplog.at_level(logging.WARNING):
        await manager.report_available_skills()
        await manager.sync_once()
        await manager.sync_once()

    # Reserved skill is warned about once per path and excluded from reported available skills
    reserved_warnings = [
        r
        for r in caplog.records
        if r.levelno == logging.WARNING and PROTOCOL_SKILL_NAME in r.message
    ]
    assert len(reserved_warnings) == 1
    manager_cp.report_available_skills.assert_awaited_once_with(["dev"])

    # Server copy wins and is a real directory, not a symlink to skill_path
    protocol_dir = sandbox_root / "dev-1" / ".agents" / "skills" / PROTOCOL_SKILL_NAME
    assert not protocol_dir.is_symlink()
    assert (protocol_dir / "SKILL.md").read_text(encoding="utf-8") == server_protocol
    # User skill is still symlinked normally
    assert (sandbox_root / "dev-1" / ".agents" / "skills" / "dev").is_symlink()
