"""Where the board token of a turn goes on its way to the claude CLI. Anything in a process's
arguments can be read by every local user (`ps`), so the token goes in the CLI's environment and
--mcp-config names only its variable. The real runtime and the real SDK build the command;
nothing is run (that the CLI expands the variable was checked by hand against CLI 2.1.306)."""

import asyncio
import dataclasses
from pathlib import Path

from claude_agent_sdk import ClaudeAgentOptions
from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport

from taskmill_client.core.domain.actor import Actor, ActorKind, Role
from taskmill_client.core.domain.fleet import AgentProvider
from taskmill_client.core.domain.harness import Agent, AgentActivity, AgentQuery, AgentQueryStatus
from taskmill_client.core.domain.opening_prompt import default_opening_prompt
from taskmill_client.core.domain.ticket import TicketStatus
from taskmill_client.infra.harness.claude_policy import BOARD_TOKEN_ENV, build_claude_options

BOARD_TOKEN: str = "tma_board-token-of-this-turn"


def _query(cwd: Path) -> AgentQuery:
    actor = Actor(id=7, username="wren", display_name="Wren", kind=ActorKind.AGENT, role="dev")
    agent = Agent(
        actor=actor, role=Role.DEV, cwd=cwd, provider=AgentProvider.CLAUDE, model="some-model"
    )
    return AgentQuery(
        agent=agent,
        ticket_id=2,
        ticket_key="TST-2",
        ticket_status=TicketStatus.IN_PROGRESS,
        prompt="Build it",
        allowed=[AgentQueryStatus.COMPLETED],
        board_token=BOARD_TOKEN,
        opening_prompt=default_opening_prompt(AgentProvider.CLAUDE),
    )


def _options(cwd: Path) -> ClaudeAgentOptions:
    denied: asyncio.Queue[AgentActivity] = asyncio.Queue()
    return dataclasses.replace(
        build_claude_options("http://board.test/mcp", _query(cwd), denied),
        cli_path="/usr/bin/claude",
    )


def test_board_token_should_not_be_in_the_cli_arguments(tmp_path: Path) -> None:
    # Setup
    options: ClaudeAgentOptions = _options(tmp_path)

    # Execute
    command: list[str] = SubprocessCLITransport(prompt="Build it", options=options)._build_command()

    # Assert
    assert not [arg for arg in command if BOARD_TOKEN in arg]


def test_board_token_should_reach_the_cli_through_its_environment(tmp_path: Path) -> None:
    # Setup
    options: ClaudeAgentOptions = _options(tmp_path)

    # Execute
    command: list[str] = SubprocessCLITransport(prompt="Build it", options=options)._build_command()

    # Assert: the CLI expands the variable the header names from its own environment
    (mcp_config,) = [command[i + 1] for i, arg in enumerate(command) if arg == "--mcp-config"]
    assert f"Bearer ${{{BOARD_TOKEN_ENV}}}" in mcp_config
    assert options.env[BOARD_TOKEN_ENV] == BOARD_TOKEN


def test_agent_should_not_be_allowed_to_edit_its_own_agents_md(tmp_path: Path) -> None:
    # Setup
    options: ClaudeAgentOptions = _options(tmp_path)

    # Assert: the owner's rules in the cwd are read-only for the agent
    assert f"Edit(/{tmp_path / 'AGENTS.md'})" in options.disallowed_tools
