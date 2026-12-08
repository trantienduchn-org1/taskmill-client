import asyncio
from pathlib import Path

from taskmill_client.core.domain.actor import Actor, ActorKind, Role
from taskmill_client.core.domain.fleet import AgentProvider
from taskmill_client.core.domain.harness import (
    Agent,
    AgentActivity,
    AgentQuery,
    AgentQueryStatus,
)
from taskmill_client.core.domain.ticket import TicketStatus
from taskmill_client.infra.harness.claude_policy import _scope_paths, build_claude_options

AGENT_CWD: Path = Path("/tmp/agent-cwd")
EXPECTED_EDIT_RULE: str = "Edit(//tmp/agent-cwd/**)"
DISALLOWED_WRITE_RULE: str = "Write(//tmp/agent-cwd/**)"


def _query(allowed_tools: list[str]) -> AgentQuery:
    actor = Actor(
        id=1,
        username="reviewer-1",
        display_name="Reviewer",
        kind=ActorKind.AGENT,
        role="reviewer",
    )
    agent = Agent(
        actor=actor,
        role=Role.REVIEWER,
        cwd=AGENT_CWD,
        provider=AgentProvider.CLAUDE,
        model="claude-opus-5-5",
        allowed_tools=allowed_tools,
    )
    return AgentQuery(
        agent=agent,
        ticket_id=146,
        ticket_key="TH-146",
        ticket_status=TicketStatus.IN_REVIEW,
        prompt="Review PR",
        allowed=[AgentQueryStatus.COMPLETED, AgentQueryStatus.REQUEST_CHANGE],
        board_token="tma_token",
        opening_prompt="Review",
    )


def test_scope_paths_should_emit_edit_rule_when_only_write_is_allowed() -> None:
    # Setup
    query = _query(["Write"])

    # Execute
    rules = _scope_paths(query)

    # Assert
    assert EXPECTED_EDIT_RULE in rules
    assert DISALLOWED_WRITE_RULE not in rules


def test_build_claude_options_should_scope_edit_without_exposing_edit_tool_when_write_only() -> (
    None
):
    # Setup
    query = _query(["Write"])
    denied: asyncio.Queue[AgentActivity] = asyncio.Queue()

    # Execute
    options = build_claude_options("http://localhost:8000/mcp", query, denied)

    # Assert
    assert EXPECTED_EDIT_RULE in options.allowed_tools
    assert "mcp__board__*" in options.allowed_tools
    assert DISALLOWED_WRITE_RULE not in options.allowed_tools
    assert isinstance(options.tools, list)
    assert "Write" in options.tools
    assert "Skill" in options.tools
    assert "Edit" not in options.tools


def test_scope_paths_should_emit_edit_rule_once_when_edit_is_allowed() -> None:
    # Setup
    query = _query(["Edit"])

    # Execute
    rules = _scope_paths(query)

    # Assert
    assert rules.count(EXPECTED_EDIT_RULE) == 1
    assert not any(rule.startswith("Write(") for rule in rules)


def test_scope_paths_should_emit_edit_rule_once_when_both_edit_and_write_are_allowed() -> None:
    # Setup
    query = _query(["Edit", "Write"])

    # Execute
    rules = _scope_paths(query)

    # Assert
    assert rules.count(EXPECTED_EDIT_RULE) == 1
    assert DISALLOWED_WRITE_RULE not in rules


def test_scope_paths_should_emit_no_write_rules_when_only_read_is_allowed() -> None:
    # Setup
    query = _query(["Read"])

    # Execute
    rules = _scope_paths(query)

    # Assert
    assert not any(rule.startswith(("Edit(", "Write(")) for rule in rules)


def test_scope_paths_should_preserve_parameterized_edit_and_write_rules_verbatim() -> None:
    # Setup
    custom_write = "Write(/tmp/custom/**)"
    custom_edit = "Edit(/tmp/other/**)"
    query = _query([custom_write, custom_edit])

    # Execute
    rules = _scope_paths(query)

    # Assert
    assert custom_write in rules
    assert custom_edit in rules
    assert EXPECTED_EDIT_RULE not in rules
