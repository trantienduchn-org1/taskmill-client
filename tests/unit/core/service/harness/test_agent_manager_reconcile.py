import asyncio
import logging
from collections.abc import AsyncIterator
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from taskmill_client.core.domain.actor import Role
from taskmill_client.core.domain.fleet import AgentProvider, AgentStatus
from taskmill_client.core.domain.harness import AgentManifest
from taskmill_client.core.service.harness.agent_manager import AgentManager
from taskmill_client.core.service.harness.agent_worker import AgentWorker
from taskmill_client.pkg.skills import SkillFolder


def _manifest(
    actor_id: int,
    username: str,
    *,
    has_keys: bool = True,
    agents_md: str = "",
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
        has_keys=has_keys,
        active_key_fingerprints=[],
        agents_md=agents_md,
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


@pytest.mark.parametrize("unsafe_name", ["..", "../escape", "a/b", "a\\b", "../bad\nuser", "", "."])
@pytest.mark.parametrize("has_keys", [False, True])
async def test_sync_once_should_skip_unsafe_username_reconcile_before_side_effects(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    unsafe_name: str,
    has_keys: bool,
) -> None:
    # Setup
    sandbox_root = tmp_path / "sandbox"
    agent_keys_dir = tmp_path / "keys"
    skills_root = tmp_path / "skills"
    (skills_root / "demo-skill").mkdir(parents=True)
    (skills_root / "demo-skill" / "SKILL.md").write_text("# demo\n", encoding="utf-8")
    sandbox_root.mkdir()
    agent_keys_dir.mkdir()

    monkeypatch.setattr(
        "taskmill_client.core.service.harness.agent_manager.key_is_usable",
        AsyncMock(return_value=True),
    )

    async def fake_stream() -> AsyncIterator[object]:
        await asyncio.Event().wait()
        yield object()

    unsafe_manifest = _manifest(1, unsafe_name, has_keys=has_keys, agents_md="# bad")
    good_manifest = _manifest(2, "good-dev", has_keys=True, agents_md="# good")
    manager_cp = MagicMock(
        report_available_skills=AsyncMock(),
        get_agents=AsyncMock(return_value=[unsafe_manifest, good_manifest]),
        register_key=AsyncMock(),
        stream=MagicMock(side_effect=fake_stream),
    )

    started_actors: list[int] = []

    def factory(m: AgentManifest, _k: Path) -> AgentWorker:
        started_actors.append(m.actor_id)
        return _dummy_worker(m.username)

    manager = AgentManager(
        manager_cp,
        factory,
        sandbox_root,
        agent_keys_dir,
        SkillFolder(skills_root),
        60.0,
    )

    # Execute
    with caplog.at_level(logging.WARNING):
        await manager.sync_once()

    # Assert
    warnings = [
        r for r in caplog.records if r.levelno == logging.WARNING and "unsafe username" in r.message
    ]
    assert len(warnings) == 1
    assert (
        warnings[0].message
        == f"Skipping reconciliation for agent {unsafe_name!r} (1): unsafe username"
    )
    manager_cp.register_key.assert_not_called()
    assert list(agent_keys_dir.rglob("*.pem")) == []
    assert not (tmp_path / "escape.pem").exists()
    assert not (tmp_path / "..pem").exists()
    assert not (sandbox_root / "_repos").exists()
    assert not (sandbox_root / "AGENTS.md").exists()
    assert not (sandbox_root / ".agents").exists()
    assert not (sandbox_root / ".claude").exists()
    assert not (tmp_path / "_repos").exists()
    assert not (tmp_path / "AGENTS.md").exists()
    assert not (tmp_path / ".agents").exists()
    assert not (tmp_path / ".claude").exists()
    assert not (tmp_path / "escape").exists()
    assert not (sandbox_root / "a").exists()

    assert started_actors == [2]
    assert (sandbox_root / "good-dev" / "_repos").is_dir()
    assert (sandbox_root / "good-dev" / "AGENTS.md").read_text(encoding="utf-8") == "# good"
    assert (sandbox_root / "good-dev" / ".agents" / "skills" / "demo-skill").is_symlink()
    assert (sandbox_root / "good-dev" / ".claude" / "skills").is_symlink()
