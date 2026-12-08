"""That the agy and codex runtimes pass the agent's effort on to their CLI. A stub executable
first on PATH records its argv and exits; the real runtime spawns it. The turn fails after the
spawn (no answer), so only the recorded argv is asserted."""

import json
import stat
import sys
from pathlib import Path

import pytest

from taskmill_client.core.domain.actor import Actor, ActorKind, Role
from taskmill_client.core.domain.fleet import AgentProvider
from taskmill_client.core.domain.harness import (
    Agent,
    AgentQuery,
    AgentQueryStatus,
    AgentRunError,
)
from taskmill_client.core.domain.opening_prompt import default_opening_prompt
from taskmill_client.core.domain.ticket import TicketStatus
from taskmill_client.core.port.agent_runtime import AgentRuntime
from taskmill_client.infra.harness.antigravity_agent_runtime import AntigravityAgentRuntime
from taskmill_client.infra.harness.codex_agent_runtime import CodexAgentRuntime
from taskmill_client.pkg.runtime_args import (
    validate_agy_runtime_args,
    validate_codex_runtime_args,
)

ARGV_FILE: str = "argv.json"
STUB: str = """#!{python}
import json, sys
open({path!r}, "w").write(json.dumps(sys.argv[1:]))
sys.stdin.read()
"""


def _stub(directory: Path, command: str) -> Path:
    """An executable named `command` that writes its argv, as JSON, to a file in `directory`."""
    record: Path = directory / ARGV_FILE
    executable: Path = directory / command
    executable.write_text(STUB.format(python=sys.executable, path=str(record)))
    executable.chmod(executable.stat().st_mode | stat.S_IXUSR)
    return record


def _query(
    cwd: Path, provider: AgentProvider, model: str, effort: str, session: str | None
) -> AgentQuery:
    actor = Actor(id=7, username="wren", display_name="Wren", kind=ActorKind.AGENT, role="dev")
    agent = Agent(
        actor=actor, role=Role.DEV, cwd=cwd, provider=provider, model=model, effort=effort
    )
    return AgentQuery(
        agent=agent,
        ticket_id=2,
        ticket_key="TST-2",
        ticket_status=TicketStatus.IN_PROGRESS,
        prompt="Build it",
        allowed=[AgentQueryStatus.COMPLETED],
        board_token="tma_board-token-of-this-turn",
        session_id=session,
        opening_prompt=default_opening_prompt(AgentProvider.CLAUDE),
    )


async def _argv(runtime: AgentRuntime, query: AgentQuery, record: Path) -> list[str]:
    with pytest.raises(AgentRunError):
        async for _ in runtime.query(query):
            pass
    argv: list[str] = json.loads(record.read_text())
    return argv


@pytest.mark.parametrize("session", [None, "conversation-1"])
async def test_agy_should_pass_the_agents_effort_after_its_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, session: str | None
) -> None:
    # Setup
    bin_dir: Path = tmp_path / "bin"
    bin_dir.mkdir()
    cwd: Path = tmp_path / "work"
    cwd.mkdir()
    record: Path = _stub(bin_dir, "agy")
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    query: AgentQuery = _query(cwd, AgentProvider.ANTIGRAVITY, "gemini-3.8-flash", "high", session)

    # Execute
    argv: list[str] = await _argv(
        AntigravityAgentRuntime(
            "http://board.test/mcp", extra_args=["--dangerously-skip-permissions"]
        ),
        query,
        record,
    )

    # Assert
    at: int = argv.index("--model")
    assert argv[at : at + 4] == ["--model", "gemini-3.8-flash", "--effort", "high"]
    assert ("--conversation" in argv) == (session is not None)


async def test_codex_should_pass_the_agents_effort_as_its_reasoning_effort(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Setup
    bin_dir: Path = tmp_path / "bin"
    bin_dir.mkdir()
    cwd: Path = tmp_path / "work"
    cwd.mkdir()
    record: Path = _stub(bin_dir, "codex")
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    query: AgentQuery = _query(cwd, AgentProvider.CODEX, "gpt-5.6-terra", "ultra", None)

    # Execute
    argv: list[str] = await _argv(CodexAgentRuntime("http://board.test/mcp"), query, record)

    # Assert
    at: int = argv.index('model_reasoning_effort="ultra"')
    assert argv[at - 1] == "-c"
    assert argv[argv.index("--model") + 1] == "gpt-5.6-terra"


@pytest.mark.parametrize("extra_args", [[], ["--mode", "plan"], ["--mode", "auto"]])
async def test_agy_should_fail_fast_without_proven_unattended_permission_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extra_args: list[str]
) -> None:
    # Setup
    bin_dir: Path = tmp_path / "bin"
    bin_dir.mkdir()
    cwd: Path = tmp_path / "work"
    cwd.mkdir()
    record: Path = _stub(bin_dir, "agy")
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    query: AgentQuery = _query(cwd, AgentProvider.ANTIGRAVITY, "gemini-3.8-flash", "high", None)

    # Execute & Assert
    with pytest.raises(AgentRunError, match="--dangerously-skip-permissions"):
        async for _ in AntigravityAgentRuntime(
            "http://board.test/mcp", extra_args=extra_args
        ).query(query):
            pass
    assert not record.exists()


async def test_agy_should_forward_extra_args_verbatim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Setup
    bin_dir: Path = tmp_path / "bin"
    bin_dir.mkdir()
    cwd: Path = tmp_path / "work"
    cwd.mkdir()
    record: Path = _stub(bin_dir, "agy")
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    query: AgentQuery = _query(cwd, AgentProvider.ANTIGRAVITY, "gemini-3.8-flash", "high", None)
    extra: list[str] = ["--dangerously-skip-permissions", "--mode", "auto"]

    # Execute
    argv: list[str] = await _argv(
        AntigravityAgentRuntime("http://board.test/mcp", extra_args=extra), query, record
    )

    # Assert
    assert argv[-len(extra) :] == extra


async def test_codex_should_keep_restricted_sandbox_defaults_and_trailing_dash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Setup
    bin_dir: Path = tmp_path / "bin"
    bin_dir.mkdir()
    cwd: Path = tmp_path / "work"
    cwd.mkdir()
    record: Path = _stub(bin_dir, "codex")
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    query: AgentQuery = _query(cwd, AgentProvider.CODEX, "gpt-5.6-terra", "medium", None)

    # Execute
    argv: list[str] = await _argv(CodexAgentRuntime("http://board.test/mcp"), query, record)

    # Assert
    sandbox_idx: int = argv.index('sandbox_mode="workspace-write"')
    approval_idx: int = argv.index('approval_policy="never"')
    assert argv[sandbox_idx - 1] == "-c"
    assert argv[approval_idx - 1] == "-c"
    assert argv[-1] == "-"


@pytest.mark.parametrize("session", [None, "thread-1"])
async def test_codex_should_place_extra_args_after_default_config_and_before_dash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, session: str | None
) -> None:
    # Setup
    bin_dir: Path = tmp_path / "bin"
    bin_dir.mkdir()
    cwd: Path = tmp_path / "work"
    cwd.mkdir()
    record: Path = _stub(bin_dir, "codex")
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    query: AgentQuery = _query(cwd, AgentProvider.CODEX, "gpt-5.6-terra", "medium", session)
    extra: list[str] = [
        "-c",
        'sandbox_mode="danger-full-access"',
        "--dangerously-bypass-approvals-and-sandbox",
    ]

    # Execute
    argv: list[str] = await _argv(
        CodexAgentRuntime("http://board.test/mcp", extra_args=extra), query, record
    )

    # Assert
    last_default_idx: int = argv.index("features.memories=false")
    extra_start_idx: int = argv.index('sandbox_mode="danger-full-access"') - 1
    assert extra_start_idx > last_default_idx
    assert argv[extra_start_idx : extra_start_idx + len(extra)] == extra
    assert argv[-1] == "-"
    assert extra_start_idx + len(extra) == len(argv) - 1


@pytest.mark.parametrize("session", [None, "conversation-1"])
async def test_agy_default_spawn_flags_should_all_be_rejected_by_validator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, session: str | None
) -> None:
    # Setup
    bin_dir: Path = tmp_path / "bin"
    bin_dir.mkdir()
    cwd: Path = tmp_path / "work"
    cwd.mkdir()
    record: Path = _stub(bin_dir, "agy")
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    query: AgentQuery = _query(cwd, AgentProvider.ANTIGRAVITY, "gemini-3.8-flash", "high", session)

    # Execute
    extra: list[str] = ["--dangerously-skip-permissions"]
    argv: list[str] = await _argv(
        AntigravityAgentRuntime("http://board.test/mcp", extra_args=extra),
        query,
        record,
    )
    emitted_flags: list[str] = [arg for arg in argv if arg.startswith("--") and arg not in extra]

    # Assert
    assert emitted_flags
    for flag in emitted_flags:
        with pytest.raises(ValueError, match="reserved flag"):
            validate_agy_runtime_args([flag])


@pytest.mark.parametrize("session", [None, "thread-1"])
async def test_codex_default_spawn_flags_should_all_be_rejected_by_validator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, session: str | None
) -> None:
    # Setup
    bin_dir: Path = tmp_path / "bin"
    bin_dir.mkdir()
    cwd: Path = tmp_path / "work"
    cwd.mkdir()
    record: Path = _stub(bin_dir, "codex")
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    query: AgentQuery = _query(cwd, AgentProvider.CODEX, "gpt-5.6-terra", "medium", session)

    # Execute
    argv: list[str] = await _argv(CodexAgentRuntime("http://board.test/mcp"), query, record)
    emitted_flags: list[str] = [
        arg for arg in argv if arg.startswith("--") and arg != "--skip-git-repo-check"
    ]

    # Assert
    assert emitted_flags
    for flag in emitted_flags:
        with pytest.raises(ValueError, match="reserved flag"):
            validate_codex_runtime_args([flag])
    assert argv[-1] == "-"
    with pytest.raises(ValueError, match="stdin sentinel"):
        validate_codex_runtime_args(["-"])
