from collections.abc import Mapping
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from taskmill_client.core.domain.actor import Actor, ActorKind, Role
from taskmill_client.core.domain.fleet import AgentProvider
from taskmill_client.core.domain.harness import Agent, AgentRunError, GithubApp, TurnFailure
from taskmill_client.core.service.harness.agent_environment import AgentEnvironment
from taskmill_client.pkg.agent_tokens import AgentTokenError
from taskmill_client.pkg.github_app import GithubCredentials


def _environment(
    github_apps: Mapping[str, GithubApp],
    *,
    impersonate_mode: bool,
    tokens: MagicMock | None = None,
) -> AgentEnvironment:
    return AgentEnvironment(
        [],
        github_apps,
        tokens or MagicMock(),
        MagicMock(),
        Path("."),
        MagicMock(),
        impersonate_mode=impersonate_mode,
    )


def _agent(role: Role = Role.DEV, cwd: Path = Path(".")) -> Agent:
    return Agent(
        actor=Actor(
            id=1,
            username="dev-1",
            display_name="dev-1",
            kind=ActorKind.AGENT,
            role=role.value,
        ),
        role=role,
        cwd=cwd,
        provider=AgentProvider.CLAUDE,
        model="claude-sonnet-4-6",
    )


def test_personal_mode_reflects_impersonate_mode_regardless_of_github_apps() -> None:
    apps = {"qa": GithubApp(app_id=1, key_path="/keys/qa.pem")}

    assert _environment({}, impersonate_mode=True).personal_mode is False
    assert _environment(apps, impersonate_mode=True).personal_mode is False
    assert _environment({}, impersonate_mode=False).personal_mode is True
    assert _environment(apps, impersonate_mode=False).personal_mode is True


async def test_impersonate_mode_for_turn_raises_auth_error_on_unconfigured_role() -> None:
    # Setup
    env = _environment(
        {"qa": GithubApp(app_id=1, key_path="/keys/qa.pem")},
        impersonate_mode=True,
    )

    # Execute & Assert
    with pytest.raises(AgentRunError, match=r"vsc_impersonate_mode is true.*'dev'") as exc_info:
        await env.for_turn(_agent(Role.DEV))
    assert exc_info.value.kind is TurnFailure.AUTH_ERROR


async def test_impersonate_mode_env_for_role_raises_auth_error_on_unconfigured_role() -> None:
    # Setup
    env = _environment({}, impersonate_mode=True)

    # Execute & Assert
    with pytest.raises(
        AgentRunError, match=r"vsc_impersonate_mode is true.*'reviewer'"
    ) as exc_info:
        await env.env_for_role(Role.REVIEWER)
    assert exc_info.value.kind is TurnFailure.AUTH_ERROR


async def test_impersonate_mode_logins_raises_auth_error_on_unconfigured_role() -> None:
    # Setup
    tokens = MagicMock()
    tokens.credentials = AsyncMock(
        return_value=GithubCredentials(
            token="tok",
            git_name="qa-bot[bot]",
            git_email="qa@example.com",
            expires_at=9999999999.0,
        )
    )
    env = _environment(
        {"qa": GithubApp(app_id=1, key_path="/keys/qa.pem")},
        impersonate_mode=True,
        tokens=tokens,
    )

    # Execute & Assert
    with pytest.raises(
        AgentRunError, match=r"vsc_impersonate_mode is true.*'reviewer'"
    ) as exc_info:
        await env.logins([Role.QA, Role.REVIEWER])
    assert exc_info.value.kind is TurnFailure.AUTH_ERROR


async def test_personal_mode_returns_no_app_credentials_even_if_apps_passed() -> None:
    # Setup
    tokens = MagicMock()
    tokens.credentials = AsyncMock()
    env = _environment(
        {"dev": GithubApp(app_id=1, key_path="/keys/dev.pem")},
        impersonate_mode=False,
        tokens=tokens,
    )
    agent = _agent(Role.DEV)

    # Execute
    turn_agent = await env.for_turn(agent)
    role_env = await env.env_for_role(Role.DEV)
    role_logins = await env.logins([Role.DEV])

    # Assert
    assert turn_agent.env == {}
    assert role_env == {}
    assert role_logins == []
    tokens.credentials.assert_not_called()


async def test_board_token_error_suggests_admin_key_rotate(tmp_path: Path) -> None:
    agent_tokens = MagicMock()
    agent_tokens.token = AsyncMock(side_effect=AgentTokenError("missing key"))
    env = AgentEnvironment(
        [],
        {},
        MagicMock(),
        agent_tokens,
        tmp_path,
        MagicMock(),
        impersonate_mode=False,
    )
    agent = _agent(Role.DEV, cwd=tmp_path)

    with pytest.raises(AgentTokenError, match=r"taskmill admin key rotate dev-1"):
        await env.board_token(agent)


def test_require_skills_checks_sandbox_for_protocol_skill_and_skill_path_for_user_skills(
    tmp_path: Path,
) -> None:
    from taskmill_client.core.domain.fleet import PROTOCOL_SKILL_NAME
    from taskmill_client.core.domain.harness import AgentQuery, AgentQueryStatus
    from taskmill_client.core.domain.ticket import TicketStatus
    from taskmill_client.pkg.skills import SkillFolder

    skill_path = tmp_path / "skills"
    (skill_path / "dev").mkdir(parents=True)
    (skill_path / "dev" / "SKILL.md").write_text("# dev\n", encoding="utf-8")
    cwd = tmp_path / "sandbox" / "dev-1"
    cwd.mkdir(parents=True)

    env = AgentEnvironment(
        [],
        {},
        MagicMock(),
        MagicMock(),
        tmp_path,
        SkillFolder(skill_path),
        impersonate_mode=False,
    )
    agent = _agent(Role.DEV, cwd=cwd)
    agent_with_protocol = Agent(
        actor=agent.actor,
        role=agent.role,
        cwd=agent.cwd,
        provider=agent.provider,
        model=agent.model,
        core_skills=[PROTOCOL_SKILL_NAME, "dev"],
    )
    query_ok = AgentQuery(
        agent=agent_with_protocol,
        ticket_id=1,
        ticket_key="TH-1",
        ticket_status=TicketStatus.IN_PROGRESS,
        prompt="Work",
        allowed=[AgentQueryStatus.COMPLETED],
        board_token="tok",
        opening_prompt="/{role_skill} {skills}",
    )

    # Fails with MISSING_SKILL if taskmill-protocol was not synced to the sandbox
    with pytest.raises(AgentRunError, match=PROTOCOL_SKILL_NAME) as exc_proto:
        env.require_skills("dev-1", query_ok)
    assert exc_proto.value.kind is TurnFailure.MISSING_SKILL

    # Succeeds once taskmill-protocol/SKILL.md exists in the sandbox (absent from skill_path)
    proto_file = cwd / ".agents" / "skills" / PROTOCOL_SKILL_NAME / "SKILL.md"
    proto_file.parent.mkdir(parents=True)
    proto_file.write_text("# protocol\n", encoding="utf-8")
    env.require_skills("dev-1", query_ok)

    # Still raises MISSING_SKILL for genuinely missing user skill (without listing protocol skill)
    query_missing = AgentQuery(
        agent=agent_with_protocol,
        ticket_id=1,
        ticket_key="TH-1",
        ticket_status=TicketStatus.IN_PROGRESS,
        prompt="Work",
        allowed=[AgentQueryStatus.COMPLETED],
        board_token="tok",
        opening_prompt="/{role_skill} {skills}",
        ticket_skills=["python"],
    )
    with pytest.raises(AgentRunError, match="python") as exc_info:
        env.require_skills("dev-1", query_missing)
    assert exc_info.value.kind is TurnFailure.MISSING_SKILL
    assert PROTOCOL_SKILL_NAME not in str(exc_info.value)
