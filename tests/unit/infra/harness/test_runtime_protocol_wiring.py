import asyncio
from pathlib import Path

from taskmill_client.core.domain.actor import Actor, ActorKind, Role
from taskmill_client.core.domain.fleet import (
    AGENTS_MD,
    PROTOCOL_SKILL_NAME,
    AgentProvider,
    AgentStatus,
)
from taskmill_client.core.domain.harness import (
    Agent,
    AgentActivity,
    AgentManifest,
    AgentQuery,
    AgentQueryStatus,
)
from taskmill_client.core.domain.opening_prompt import default_opening_prompt
from taskmill_client.core.domain.ticket import TicketStatus
from taskmill_client.core.service.harness.agent_sandbox_sync import (
    sync_agents_md,
    sync_protocol_skill,
)
from taskmill_client.infra.harness.claude_policy import build_claude_options
from taskmill_client.infra.harness.session_prompt import opening_command, skill_paths_prompt
from taskmill_client.infra.harness.subprocess_runtime import AGENTS_SKILLS_DIR


def _setup_sandbox(tmp_path: Path, provider: AgentProvider) -> AgentQuery:
    sandbox = tmp_path / "sandbox"
    (sandbox / "dev-1").mkdir(parents=True)
    invariants = "# Taskmill Invariants\n- Never force-push.\n"
    protocol_text = "---\nname: taskmill-protocol\n---\n\n# Dev Board Protocol\n"
    manifest = AgentManifest(
        actor_id=1,
        username="dev-1",
        role=Role.DEV,
        provider=provider,
        model="test-model",
        permission_mode="default",
        effort="medium",
        allowed_tools=["Read", "Edit"],
        disallowed_tools=[],
        status=AgentStatus.IDLE,
        archived_at=None,
        has_keys=True,
        active_key_fingerprints=[],
        agents_md=invariants,
        protocol_skill=protocol_text,
        opening_prompt=default_opening_prompt(provider),
    )
    sync_agents_md(sandbox, manifest)
    sync_protocol_skill(sandbox, manifest)

    actor = Actor(id=1, username="dev-1", display_name="dev-1", kind=ActorKind.AGENT, role="dev")
    agent = Agent(
        actor=actor,
        role=Role.DEV,
        cwd=sandbox / "dev-1",
        provider=provider,
        model="test-model",
        core_skills=[PROTOCOL_SKILL_NAME, "dev"],
        allowed_tools=["Read", "Edit"],
    )
    return AgentQuery(
        agent=agent,
        ticket_id=10,
        ticket_key="TH-10",
        ticket_status=TicketStatus.IN_PROGRESS,
        prompt="Implement feature",
        allowed=[AgentQueryStatus.COMPLETED],
        board_token="tok",
        opening_prompt=default_opening_prompt(provider),
    )


def test_claude_turn_context_has_agents_md_and_protects_protocol_skill(tmp_path: Path) -> None:
    query = _setup_sandbox(tmp_path, AgentProvider.CLAUDE)
    denied: asyncio.Queue[AgentActivity] = asyncio.Queue()

    options = build_claude_options("http://localhost:8000/mcp", query, denied)
    opening = opening_command(query)

    # AGENTS.md is in cwd and Edit-denied
    agents_file = Path(str(options.cwd)) / AGENTS_MD
    assert "Never force-push." in agents_file.read_text(encoding="utf-8")
    assert f"Edit(/{agents_file})" in options.disallowed_tools
    # taskmill-protocol is allow-listed for Skill tool, readable, and Edit-denied
    assert PROTOCOL_SKILL_NAME in (options.skills or [])
    assert f"Edit(/{query.agent.cwd}/.agents/skills/{PROTOCOL_SKILL_NAME}/**)" in (
        options.disallowed_tools
    )
    assert f"Edit(/{query.agent.cwd}/.claude/skills/{PROTOCOL_SKILL_NAME}/**)" in (
        options.disallowed_tools
    )
    assert f"Read(/{query.agent.cwd}/.agents/skills/{PROTOCOL_SKILL_NAME}/**)" in (
        options.allowed_tools
    )
    assert PROTOCOL_SKILL_NAME in opening


def test_codex_and_antigravity_turn_context_reference_synced_protocol_and_agents_md(
    tmp_path: Path,
) -> None:
    for provider in (AgentProvider.CODEX, AgentProvider.ANTIGRAVITY):
        sub = tmp_path / provider.value
        query = _setup_sandbox(sub, provider)
        prompt = skill_paths_prompt(query, AGENTS_SKILLS_DIR)

        assert "Never force-push." in (query.agent.cwd / AGENTS_MD).read_text(encoding="utf-8")
        expected_rel = f"{AGENTS_SKILLS_DIR}/{PROTOCOL_SKILL_NAME}/SKILL.md"
        assert expected_rel in prompt
        assert "# Dev Board Protocol" in (query.agent.cwd / expected_rel).read_text(
            encoding="utf-8"
        )
