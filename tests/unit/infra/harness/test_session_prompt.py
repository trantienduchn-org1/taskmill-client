"""The first message of a new session, on every runtime: the owner's opening prompt, rendered.
Claude gets the skills by name; codex and agy, which read skills from disk, get their paths."""

from pathlib import Path
from typing import Any

import pytest

from taskmill_client.core.domain.actor import Actor, ActorKind, Role
from taskmill_client.core.domain.errors import InvalidInputError
from taskmill_client.core.domain.fleet import AgentProvider
from taskmill_client.core.domain.harness import Agent, AgentQuery, AgentQueryStatus
from taskmill_client.core.domain.opening_prompt import default_opening_prompt
from taskmill_client.core.domain.ticket import TicketStatus
from taskmill_client.infra.harness.session_prompt import (
    opening_command,
    role_badge_instruction,
    session_prompt,
    skill_paths_prompt,
)

SKILLS_DIR: str = "/home/wren/.skills"


def _query(
    opening_prompt: str, core_skills: list[str] | None = None, session_id: str | None = None
) -> AgentQuery:
    actor = Actor(id=7, username="wren", display_name="Wren", kind=ActorKind.AGENT, role="dev")
    agent = Agent(
        actor=actor,
        role=Role.DEV,
        cwd=Path("/work"),
        provider=AgentProvider.CLAUDE,
        model="some-model",
        core_skills=["dev"] if core_skills is None else core_skills,
    )
    return AgentQuery(
        agent=agent,
        ticket_id=2,
        ticket_key="TST-5",
        ticket_status=TicketStatus.IN_PROGRESS,
        prompt="Build it",
        allowed=[AgentQueryStatus.COMPLETED],
        board_token="tma_token",
        opening_prompt=opening_prompt,
        session_id=session_id,
        ticket_skills=["python", "testing"],
    )


def test_default_opening_prompt_should_open_claude_with_the_role_skill_and_the_others() -> None:
    assert (
        opening_command(_query(default_opening_prompt(AgentProvider.CLAUDE)))
        == "/dev Before any work, load these skills: python, testing"
    )


def test_opening_prompt_should_open_claude_with_its_variables_filled_by_name() -> None:
    # Setup
    template: str = "/{role_skill} {username} is on {ticket_key}; load {skills}. Break it {{now}}."

    # Execute
    command: str = opening_command(_query(template))

    # Assert
    assert command == "/dev wren is on TST-5; load python, testing. Break it {now}."


def test_opening_prompt_should_open_codex_and_agy_with_the_skills_as_paths_before_the_work() -> (
    None
):
    # Setup
    template: str = "{username} on {ticket_key}: read {role_skill} then {skills}."

    # Execute
    prompt: str = skill_paths_prompt(_query(template), SKILLS_DIR)

    # Assert
    assert prompt == (
        "wren on TST-5: read /home/wren/.skills/dev/SKILL.md then"
        " /home/wren/.skills/python/SKILL.md, /home/wren/.skills/testing/SKILL.md.\n\n"
        f"Build it\n\n{role_badge_instruction(_query(template))}"
    )


def test_claude_default_should_open_with_the_role_skill_as_a_slash_command() -> None:
    assert opening_command(_query(default_opening_prompt(AgentProvider.CLAUDE))) == (
        "/dev Before any work, load these skills: python, testing"
    )


@pytest.mark.parametrize("provider", [AgentProvider.CODEX, AgentProvider.ANTIGRAVITY])
def test_codex_and_agy_default_should_name_the_skill_files_to_read_without_a_slash(
    provider: AgentProvider,
) -> None:
    # Setup
    query: AgentQuery = _query(default_opening_prompt(provider))

    # Execute
    prompt: str = skill_paths_prompt(query, SKILLS_DIR)

    # Assert
    assert prompt == (
        "Before any work, read these skill files in order and follow them:"
        " /home/wren/.skills/dev/SKILL.md, /home/wren/.skills/python/SKILL.md,"
        " /home/wren/.skills/testing/SKILL.md.\n\n"
        f"Build it\n\n{role_badge_instruction(query)}"
    )


def test_role_and_ticket_status_should_be_filled_on_every_runtime() -> None:
    # Setup
    template: str = "{role} on {ticket_key} is {ticket_status}"
    query: AgentQuery = _query(template)

    # Execute and Assert
    assert opening_command(query) == "dev on TST-5 is in_progress"
    assert skill_paths_prompt(query, SKILLS_DIR).startswith("dev on TST-5 is in_progress\n")


def test_resumed_session_should_get_the_work_alone_on_every_runtime() -> None:
    # Setup
    query: AgentQuery = _query(default_opening_prompt(AgentProvider.CLAUDE), session_id="s-1")

    # Execute and Assert
    assert skill_paths_prompt(query, SKILLS_DIR) == f"Build it\n\n{role_badge_instruction(query)}"


def test_agent_without_a_role_skill_among_its_core_skills_should_still_get_the_template() -> None:
    assert opening_command(_query("Look at {ticket_key}", core_skills=[])) == "Look at TST-5"


def test_blank_opening_prompt_should_not_fall_back_to_a_default_opening() -> None:
    with pytest.raises(InvalidInputError, match="must not be empty"):
        opening_command(_query("  "))


async def test_new_claude_session_should_send_the_opening_apart_from_the_composed_work() -> None:
    # Execute
    query: AgentQuery = _query("Look at {ticket_key}")
    sent: list[dict[str, Any]] = [m async for m in session_prompt(query)]

    # Assert
    assert [(m["message"]["content"], "client_composed" in m) for m in sent] == [
        ("Look at TST-5", False),
        (f"Build it\n\n{role_badge_instruction(query)}", True),
    ]


async def test_resumed_claude_session_should_send_the_work_alone() -> None:
    # Execute
    query: AgentQuery = _query("Look at {ticket_key}", session_id="s-1")
    sent: list[dict[str, Any]] = [m async for m in session_prompt(query)]

    # Assert
    assert [m["message"]["content"] for m in sent] == [
        f"Build it\n\n{role_badge_instruction(query)}"
    ]


async def test_role_badge_should_link_ticket_ref_when_mcp_url_is_given() -> None:
    # Setup
    query: AgentQuery = _query("Look at {ticket_key}", session_id="s-1")
    mcp_url: str = "https://taskmill.dev/mcp"

    # Execute
    badge: str = role_badge_instruction(query, mcp_url=mcp_url)
    codex_prompt: str = skill_paths_prompt(query, SKILLS_DIR, mcp_url=mcp_url)
    claude_msgs: list[dict[str, Any]] = [m async for m in session_prompt(query, mcp_url=mcp_url)]

    # Assert
    expected_ref: str = "> 📌 *Ref: [TST-5](https://taskmill.dev/app/TST-5)*"
    assert expected_ref in badge
    assert expected_ref in codex_prompt
    assert expected_ref in claude_msgs[0]["message"]["content"]


async def test_personal_mode_should_append_comment_review_notice_across_runtimes() -> None:
    # Setup
    app_query: AgentQuery = _query("Look at {ticket_key}", session_id="s-1")
    personal_query: AgentQuery = AgentQuery(
        agent=app_query.agent,
        ticket_id=app_query.ticket_id,
        ticket_key=app_query.ticket_key,
        ticket_status=app_query.ticket_status,
        prompt=app_query.prompt,
        allowed=app_query.allowed,
        board_token=app_query.board_token,
        opening_prompt=app_query.opening_prompt,
        session_id=app_query.session_id,
        ticket_skills=app_query.ticket_skills,
        personal_mode=True,
    )

    # Execute
    app_claude: list[dict[str, Any]] = [m async for m in session_prompt(app_query)]
    personal_claude: list[dict[str, Any]] = [m async for m in session_prompt(personal_query)]
    app_codex: str = skill_paths_prompt(app_query, SKILLS_DIR)
    personal_codex: str = skill_paths_prompt(personal_query, SKILLS_DIR)

    # Assert
    assert "personal `gh` mode" not in app_claude[0]["message"]["content"]
    assert "personal `gh` mode" not in app_codex
    assert "personal `gh` mode" in personal_claude[0]["message"]["content"]
    assert "--comment" in personal_claude[0]["message"]["content"]
    assert "personal `gh` mode" in personal_codex
    assert "event=COMMENT" in personal_codex
