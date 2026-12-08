import asyncio
import json
import stat
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from taskmill_client.app.client.config import ClientSettings, RuntimeArgsConfig
from taskmill_client.app.client.main import build_worker_factory
from taskmill_client.core.domain.actor import Actor, ActorKind, Role
from taskmill_client.core.domain.fleet import AgentProvider, AgentStatus
from taskmill_client.core.domain.harness import (
    Agent,
    AgentManifest,
    AgentQuery,
    AgentQueryStatus,
    AgentRunError,
)
from taskmill_client.core.domain.opening_prompt import default_opening_prompt
from taskmill_client.core.domain.ticket import TicketStatus


def _manifest(actor_id: int, username: str, provider: str) -> AgentManifest:
    return AgentManifest(
        actor_id=actor_id,
        username=username,
        role=Role.DEV,
        provider=AgentProvider(provider),
        model="default-model",
        permission_mode="default",
        effort="medium",
        allowed_tools=[],
        disallowed_tools=[],
        status=AgentStatus.IDLE,
        archived_at=None,
        has_keys=True,
        active_key_fingerprints=[],
        opening_prompt="/{role_skill} {skills}",
    )


async def test_workers_on_same_provider_share_usage_pause(tmp_path: Path) -> None:
    factory = build_worker_factory(ClientSettings(sandbox_root=tmp_path))
    claude_a = factory(_manifest(1, "dev-claude-1", "claude"), tmp_path / "a.pem")
    claude_b = factory(_manifest(2, "dev-claude-2", "claude"), tmp_path / "b.pem")

    assert claude_a._usage_pause is claude_b._usage_pause

    claude_a._usage_pause.pause_until(datetime.now(UTC) + timedelta(minutes=5))
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(claude_b._usage_pause.wait(), timeout=0.02)


async def test_workers_on_different_providers_have_isolated_usage_pauses(tmp_path: Path) -> None:
    factory = build_worker_factory(ClientSettings(sandbox_root=tmp_path))
    claude = factory(_manifest(1, "dev-claude", "claude"), tmp_path / "claude.pem")
    codex = factory(_manifest(2, "dev-codex", "codex"), tmp_path / "codex.pem")
    antigravity = factory(_manifest(3, "dev-agy", "antigravity"), tmp_path / "agy.pem")

    assert claude._usage_pause is not codex._usage_pause
    assert claude._usage_pause is not antigravity._usage_pause
    assert codex._usage_pause is not antigravity._usage_pause

    claude._usage_pause.pause_until(datetime.now(UTC) + timedelta(minutes=5))
    await asyncio.wait_for(codex._usage_pause.wait(), timeout=0.1)
    await asyncio.wait_for(antigravity._usage_pause.wait(), timeout=0.1)


def _write_argv_stub(bin_dir: Path, command: str) -> Path:
    record: Path = bin_dir / f"{command}-argv.json"
    executable: Path = bin_dir / command
    executable.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        f"open({str(record)!r}, 'w').write(json.dumps(sys.argv[1:]))\n"
        "sys.stdin.read()\n",
        encoding="utf-8",
    )
    executable.chmod(executable.stat().st_mode | stat.S_IXUSR)
    return record


def _query_for(cwd: Path, provider: AgentProvider) -> AgentQuery:
    actor = Actor(id=7, username="wren", display_name="Wren", kind=ActorKind.AGENT, role="dev")
    agent = Agent(
        actor=actor,
        role=Role.DEV,
        cwd=cwd,
        provider=provider,
        model="default-model",
        effort="medium",
    )
    return AgentQuery(
        agent=agent,
        ticket_id=2,
        ticket_key="TH-88",
        ticket_status=TicketStatus.IN_PROGRESS,
        prompt="Build it",
        allowed=[AgentQueryStatus.COMPLETED],
        board_token="tma_test-token",
        session_id=None,
        opening_prompt=default_opening_prompt(provider),
    )


async def test_build_worker_factory_should_wire_runtime_args_into_spawned_argv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Setup
    bin_dir: Path = tmp_path / "bin"
    bin_dir.mkdir()
    agy_record: Path = _write_argv_stub(bin_dir, "agy")
    codex_record: Path = _write_argv_stub(bin_dir, "codex")
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")

    settings = ClientSettings(
        sandbox_root=tmp_path / "sandbox",
        runtime_args=RuntimeArgsConfig(
            agy=["--dangerously-skip-permissions"],
            codex=["--dangerously-bypass-approvals-and-sandbox"],
        ),
    )
    factory = build_worker_factory(settings)
    agy_worker = factory(_manifest(1, "dev-agy", "antigravity"), tmp_path / "agy.pem")
    codex_worker = factory(_manifest(2, "dev-codex", "codex"), tmp_path / "codex.pem")
    agy_cwd: Path = tmp_path / "work-agy"
    codex_cwd: Path = tmp_path / "work-codex"
    agy_cwd.mkdir()
    codex_cwd.mkdir()

    # Execute
    with pytest.raises(AgentRunError):
        async for _ in agy_worker._executor._runtime.query(
            _query_for(agy_cwd, AgentProvider.ANTIGRAVITY)
        ):
            pass
    with pytest.raises(AgentRunError):
        async for _ in codex_worker._executor._runtime.query(
            _query_for(codex_cwd, AgentProvider.CODEX)
        ):
            pass

    # Assert
    agy_argv: list[str] = json.loads(agy_record.read_text(encoding="utf-8"))
    codex_argv: list[str] = json.loads(codex_record.read_text(encoding="utf-8"))
    assert "--dangerously-skip-permissions" in agy_argv
    assert "--dangerously-bypass-approvals-and-sandbox" in codex_argv
    assert codex_argv.index("--dangerously-bypass-approvals-and-sandbox") < codex_argv.index("-")
    assert codex_argv[-1] == "-"


def test_worker_factory_prepends_protocol_skill_only_when_non_empty(tmp_path: Path) -> None:
    from dataclasses import replace

    from taskmill_client.core.domain.fleet import PROTOCOL_SKILL_NAME

    factory = build_worker_factory(ClientSettings(sandbox_root=tmp_path))
    without_proto = factory(_manifest(1, "dev-1", "claude"), tmp_path / "a.pem")
    with_proto = factory(
        replace(_manifest(2, "dev-2", "claude"), protocol_skill="# protocol"),
        tmp_path / "b.pem",
    )

    assert without_proto.agent.core_skills == ["dev"]
    assert with_proto.agent.core_skills == [PROTOCOL_SKILL_NAME, "dev"]
