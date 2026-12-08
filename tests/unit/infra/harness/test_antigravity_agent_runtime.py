import json
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from contextlib import aclosing
from pathlib import Path
from typing import Any

import pytest

import taskmill_client.infra.harness.antigravity_agent_runtime as runtime_mod
from taskmill_client.core.domain.actor import Actor, ActorKind, Role
from taskmill_client.core.domain.fleet import AgentProvider
from taskmill_client.core.domain.harness import (
    Agent,
    AgentActivity,
    AgentOutput,
    AgentQuery,
    AgentQueryStatus,
    AgentRunError,
    TurnFailure,
)
from taskmill_client.core.domain.ticket import TicketStatus
from taskmill_client.infra.harness.antigravity_agent_runtime import (
    MCP_CONFIG,
    MCP_SERVER_PREFIX,
    AntigravityAgentRuntime,
)
from taskmill_client.infra.harness.subprocess_runtime import SubprocessTurnOutcome


def _make_query(
    cwd: Path,
    *,
    username: str = "dev-1",
    role: Role = Role.DEV,
    board_token: str = "synthetic-test-board-token",
) -> AgentQuery:
    agent = Agent(
        actor=Actor(
            id=1, username=username, display_name=username, kind=ActorKind.AGENT, role=role.value
        ),
        role=role,
        cwd=cwd,
        provider=AgentProvider.ANTIGRAVITY,
        model="test-model",
    )
    return AgentQuery(
        agent=agent,
        ticket_id=65,
        ticket_key="TH-65",
        ticket_status=TicketStatus.IN_PROGRESS,
        prompt="fix bug",
        allowed=[AgentQueryStatus.COMPLETED],
        board_token=board_token,
        opening_prompt="Work on the ticket.",
    )


def _setup_worktree(tmp_path: Path) -> tuple[Path, Path]:
    common_dir = tmp_path / "repo.git"
    git_dir = common_dir / "worktrees" / "wt"
    git_dir.mkdir(parents=True)
    (git_dir / "commondir").write_text("../..\n")
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    (worktree / ".git").write_text(f"gitdir: {git_dir}\n")
    return worktree, common_dir


def _success_lines() -> list[bytes]:
    events: list[dict[str, Any]] = [
        {"event": "init", "conversation_id": "conv-1"},
        {
            "event": "result",
            "result": {
                "status": "SUCCESS",
                "structured_output": {"status": "completed", "summary": "done"},
            },
        },
    ]
    return [json.dumps(e).encode() + b"\n" for e in events]


async def test_query_should_remove_mcp_config_and_exclude_in_worktree_when_turn_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Setup
    worktree, common_dir = _setup_worktree(tmp_path)
    query = _make_query(worktree)
    runtime = AntigravityAgentRuntime(
        "http://127.0.0.1:9000/mcp", extra_args=["--dangerously-skip-permissions"]
    )
    observed_mode: int | None = None
    observed_exclude: list[str] = []

    async def fake_stream(
        *,
        read_line: Callable[[bytes], list[AgentActivity]],
        **_: Any,
    ) -> AsyncIterator[AgentActivity]:
        nonlocal observed_mode, observed_exclude
        config_path = worktree / MCP_CONFIG
        assert config_path.is_file()
        observed_mode = config_path.stat().st_mode & 0o777
        observed_exclude = (common_dir / "info" / "exclude").read_text().splitlines()
        for raw in _success_lines():
            for activity in read_line(raw):
                yield activity

    monkeypatch.setattr(runtime_mod, "stream_subprocess_turn", fake_stream)

    # Execute
    items: list[AgentActivity | AgentOutput] = [item async for item in runtime.query(query)]

    # Assert
    assert observed_mode == 0o600
    assert MCP_CONFIG in observed_exclude
    assert not (worktree / MCP_CONFIG).exists()
    assert isinstance(items[-1], AgentOutput)


async def test_query_should_remove_mcp_config_when_subprocess_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Setup
    worktree, _ = _setup_worktree(tmp_path)
    query = _make_query(worktree)
    runtime = AntigravityAgentRuntime(
        "http://127.0.0.1:9000/mcp", extra_args=["--dangerously-skip-permissions"]
    )

    async def fake_stream(
        *,
        outcome: SubprocessTurnOutcome,
        **_: Any,
    ) -> AsyncIterator[AgentActivity]:
        assert (worktree / MCP_CONFIG).is_file()
        outcome.returncode = 1
        outcome.stderr = "agy crashed"
        if False:
            yield AgentActivity("text", "")

    monkeypatch.setattr(runtime_mod, "stream_subprocess_turn", fake_stream)

    # Execute & Assert
    with pytest.raises(AgentRunError, match="agy crashed"):
        async for _ in runtime.query(query):
            pass
    assert not (worktree / MCP_CONFIG).exists()


async def test_query_should_remove_mcp_config_when_generator_is_closed_mid_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Setup
    worktree, _ = _setup_worktree(tmp_path)
    query = _make_query(worktree)
    runtime = AntigravityAgentRuntime(
        "http://127.0.0.1:9000/mcp", extra_args=["--dangerously-skip-permissions"]
    )

    async def fake_stream(**_: Any) -> AsyncIterator[AgentActivity]:
        assert (worktree / MCP_CONFIG).is_file()
        yield AgentActivity("text", "working")
        yield AgentActivity("text", "more")

    monkeypatch.setattr(runtime_mod, "stream_subprocess_turn", fake_stream)

    # Execute
    gen = runtime.query(query)
    assert isinstance(gen, AsyncGenerator)
    async with aclosing(gen):
        first = await anext(gen)
        assert isinstance(first, AgentActivity)
        assert (worktree / MCP_CONFIG).is_file()

    # Assert
    assert not (worktree / MCP_CONFIG).exists()


async def test_query_should_fail_fast_without_spawning_when_permission_mode_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Setup
    worktree, _ = _setup_worktree(tmp_path)
    query = _make_query(worktree)
    runtime = AntigravityAgentRuntime("http://127.0.0.1:9000/mcp")
    spawned = False

    async def fail_if_called(**_: Any) -> AsyncIterator[AgentActivity]:
        nonlocal spawned
        spawned = True
        if False:
            yield AgentActivity("text", "")

    monkeypatch.setattr(runtime_mod, "stream_subprocess_turn", fail_if_called)

    # Execute & Assert
    with pytest.raises(AgentRunError, match="runtime_args.agy") as raised:
        async for _ in runtime.query(query):
            pass
    assert raised.value.kind is TurnFailure.AUTH_ERROR
    assert not spawned
    assert not (worktree / MCP_CONFIG).exists()


async def test_query_should_scope_mcp_server_name_per_agent_across_roles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Setup
    dev_wt, _ = _setup_worktree(tmp_path / "dev")
    lead_wt, _ = _setup_worktree(tmp_path / "lead")
    dev_query = _make_query(
        dev_wt, username="dev-1", role=Role.DEV, board_token="synthetic-dev-token"
    )
    lead_query = _make_query(
        lead_wt, username="lead-1", role=Role.SQUAD_LEAD, board_token="synthetic-lead-token"
    )
    runtime = AntigravityAgentRuntime(
        "http://127.0.0.1:9000/mcp", extra_args=["--dangerously-skip-permissions"]
    )
    observed: list[dict[str, Any]] = []

    def capture_for(worktree: Path) -> Callable[..., AsyncIterator[AgentActivity]]:
        async def fake_stream(
            *,
            read_line: Callable[[bytes], list[AgentActivity]],
            **_: Any,
        ) -> AsyncIterator[AgentActivity]:
            observed.append(json.loads((worktree / MCP_CONFIG).read_text()))
            for raw in _success_lines():
                for activity in read_line(raw):
                    yield activity

        return fake_stream

    # Execute
    monkeypatch.setattr(runtime_mod, "stream_subprocess_turn", capture_for(dev_wt))
    _ = [item async for item in runtime.query(dev_query)]
    monkeypatch.setattr(runtime_mod, "stream_subprocess_turn", capture_for(lead_wt))
    _ = [item async for item in runtime.query(lead_query)]

    # Assert
    dev_servers = observed[0]["mcpServers"]
    lead_servers = observed[1]["mcpServers"]
    assert list(dev_servers) == [f"{MCP_SERVER_PREFIX}_dev-1"]
    assert list(lead_servers) == [f"{MCP_SERVER_PREFIX}_lead-1"]
    assert dev_servers[f"{MCP_SERVER_PREFIX}_dev-1"] == {
        "url": "http://127.0.0.1:9000/mcp",
        "headers": {"Authorization": "Bearer synthetic-dev-token"},
    }
    assert lead_servers[f"{MCP_SERVER_PREFIX}_lead-1"] == {
        "url": "http://127.0.0.1:9000/mcp",
        "headers": {"Authorization": "Bearer synthetic-lead-token"},
    }


async def test_query_should_assign_distinct_mcp_server_names_for_same_role_agents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Setup
    first_wt, _ = _setup_worktree(tmp_path / "first")
    second_wt, _ = _setup_worktree(tmp_path / "second")
    first_query = _make_query(first_wt, username="dev-1", role=Role.DEV)
    second_query = _make_query(second_wt, username="dev-2", role=Role.DEV)
    runtime = AntigravityAgentRuntime(
        "http://127.0.0.1:9000/mcp", extra_args=["--dangerously-skip-permissions"]
    )
    server_keys: list[str] = []

    def capture_for(worktree: Path) -> Callable[..., AsyncIterator[AgentActivity]]:
        async def fake_stream(
            *,
            read_line: Callable[[bytes], list[AgentActivity]],
            **_: Any,
        ) -> AsyncIterator[AgentActivity]:
            servers = json.loads((worktree / MCP_CONFIG).read_text())["mcpServers"]
            server_keys.extend(servers.keys())
            for raw in _success_lines():
                for activity in read_line(raw):
                    yield activity

        return fake_stream

    # Execute
    monkeypatch.setattr(runtime_mod, "stream_subprocess_turn", capture_for(first_wt))
    _ = [item async for item in runtime.query(first_query)]
    monkeypatch.setattr(runtime_mod, "stream_subprocess_turn", capture_for(second_wt))
    _ = [item async for item in runtime.query(second_query)]

    # Assert
    assert server_keys == [f"{MCP_SERVER_PREFIX}_dev-1", f"{MCP_SERVER_PREFIX}_dev-2"]


async def test_query_should_sanitize_unsafe_usernames_in_mcp_server_name_without_collision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Setup
    runtime = AntigravityAgentRuntime(
        "http://127.0.0.1:9000/mcp", extra_args=["--dangerously-skip-permissions"]
    )
    usernames = ["alice.dev", "alice_dev", "../escape", ""]
    observed: dict[str, str] = {}

    # Execute
    for idx, username in enumerate(usernames):
        worktree, _ = _setup_worktree(tmp_path / f"wt-{idx}")
        query = _make_query(worktree, username=username, role=Role.DEV)

        async def fake_stream(
            *,
            read_line: Callable[[bytes], list[AgentActivity]],
            wt: Path = worktree,
            user: str = username,
            **_: Any,
        ) -> AsyncIterator[AgentActivity]:
            servers = json.loads((wt / MCP_CONFIG).read_text())["mcpServers"]
            (server_name,) = servers.keys()
            observed[user] = server_name
            for raw in _success_lines():
                for activity in read_line(raw):
                    yield activity

        monkeypatch.setattr(runtime_mod, "stream_subprocess_turn", fake_stream)
        _ = [item async for item in runtime.query(query)]

    # Assert
    assert observed["alice_dev"] == f"{MCP_SERVER_PREFIX}_alice_dev"
    assert observed["alice.dev"] != observed["alice_dev"]
    assert observed["alice.dev"].startswith(f"{MCP_SERVER_PREFIX}_alice_dev_")
    assert "/" not in observed["../escape"] and ".." not in observed["../escape"]
    assert observed["../escape"].startswith(f"{MCP_SERVER_PREFIX}_escape_")
    assert observed[""].startswith(f"{MCP_SERVER_PREFIX}_")
    assert len(observed[""]) > len(f"{MCP_SERVER_PREFIX}_")
