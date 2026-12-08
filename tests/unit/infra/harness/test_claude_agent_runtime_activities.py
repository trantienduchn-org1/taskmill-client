from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from claude_agent_sdk import (
    AssistantMessage,
    ResultMessage,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)

from taskmill_client.core.domain.actor import Actor, ActorKind, Role
from taskmill_client.core.domain.fleet import AgentProvider
from taskmill_client.core.domain.harness import (
    Agent,
    AgentActivity,
    AgentOutput,
    AgentQuery,
    AgentQueryStatus,
)
from taskmill_client.core.domain.ticket import TicketStatus
from taskmill_client.infra.harness import claude_agent_runtime as runtime_mod
from taskmill_client.infra.harness.claude_agent_runtime import ClaudeAgentRuntime
from taskmill_client.pkg.activity_redactor import (
    SENSITIVE_PLACEHOLDER,
    UNCORRELATED_RESULT_PLACEHOLDER,
    ActivityRedactor,
)


def _make_query(tmp_path: Path) -> AgentQuery:
    actor = Actor(id=1, username="dev", display_name="Dev", kind=ActorKind.AGENT, role="dev")
    agent = Agent(
        actor=actor,
        role=Role.DEV,
        cwd=tmp_path,
        provider=AgentProvider.CLAUDE,
        model="claude-sonnet-4-6",
        allowed_tools=["Read", "Bash"],
    )
    return AgentQuery(
        agent=agent,
        ticket_id=42,
        ticket_key="TM-42",
        ticket_status=TicketStatus.IN_PROGRESS,
        prompt="check files",
        allowed=[AgentQueryStatus.COMPLETED],
        board_token="tok",
        opening_prompt="",
        session_id="sess-1",
    )


def _success_result() -> ResultMessage:
    return ResultMessage(
        subtype="success",
        duration_ms=100,
        duration_api_ms=80,
        is_error=False,
        num_turns=1,
        session_id="sess-1",
        total_cost_usd=0.05,
        structured_output={"status": "completed", "summary": "done"},
    )


async def _run_with_messages(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, messages: list[Any]
) -> tuple[list[AgentActivity], AgentOutput]:
    async def fake_sdk_query(**_: Any) -> AsyncIterator[Any]:
        for msg in messages:
            yield msg

    monkeypatch.setattr(runtime_mod, "sdk_query", fake_sdk_query)
    runtime = ClaudeAgentRuntime(mcp_url="http://localhost:8000/mcp")
    streamed: list[AgentActivity] = []
    output: AgentOutput | None = None
    async for item in runtime.query(_make_query(tmp_path)):
        if isinstance(item, AgentOutput):
            output = item
        else:
            streamed.append(item)
    assert output is not None
    return streamed, output


async def test_user_message_tool_result_blocks_emit_activities_with_call_ids(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    messages: list[Any] = [
        UserMessage(
            content=[
                ToolResultBlock(tool_use_id="t1", content="plain string output"),
                ToolResultBlock(
                    tool_use_id="t2",
                    content=[
                        {"type": "text", "text": "first line"},
                        {"type": "text", "text": "second line"},
                    ],
                ),
                ToolResultBlock(
                    tool_use_id="t3",
                    content=[{"type": "json", "value": 42}],
                ),
            ]
        ),
        _success_result(),
    ]

    streamed, output = await _run_with_messages(monkeypatch, tmp_path, messages)

    assert [(a.type, a.content, a.tool_call_id) for a in streamed] == [
        ("tool_result", "plain string output", "t1"),
        ("tool_result", "first line\nsecond line", "t2"),
        ("tool_result", '{"type": "json", "value": 42}', "t3"),
    ]
    assert output.activities == streamed


async def test_user_message_prompts_do_not_emit_activities(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    messages: list[Any] = [
        UserMessage(content="user prompt string"),
        UserMessage(content=[TextBlock(text="user prompt block")]),
        _success_result(),
    ]

    streamed, output = await _run_with_messages(monkeypatch, tmp_path, messages)

    assert streamed == []
    assert output.activities == []


async def test_empty_and_whitespace_tool_result_blocks_are_ignored(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    messages: list[Any] = [
        UserMessage(
            content=[
                ToolResultBlock(tool_use_id="t1", content=None),
                ToolResultBlock(tool_use_id="t2", content=""),
                ToolResultBlock(tool_use_id="t3", content="   \n\t  "),
                ToolResultBlock(
                    tool_use_id="t4",
                    content=[{"type": "text", "text": "  \n "}],
                ),
            ]
        ),
        _success_result(),
    ]

    streamed, output = await _run_with_messages(monkeypatch, tmp_path, messages)

    assert streamed == []
    assert output.activities == []


async def test_empty_tool_result_before_sensitive_read_still_redacts_by_call_id(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    messages: list[Any] = [
        AssistantMessage(
            content=[
                ToolUseBlock(id="t1", name="Bash", input={"command": "mkdir -p build"}),
                ToolUseBlock(id="t2", name="Read", input={"file_path": "/repo/.env"}),
                ToolUseBlock(id="t3", name="Read", input={"file_path": "src/ok.py"}),
            ],
            model="claude-sonnet-4-6",
        ),
        UserMessage(
            content=[
                ToolResultBlock(tool_use_id="t1", content=""),
                ToolResultBlock(
                    tool_use_id="t2",
                    content="DB_HOST=prod-db.internal\nDB_PASS=example",
                ),
                ToolResultBlock(tool_use_id="t3", content="ok file"),
            ]
        ),
        _success_result(),
    ]

    streamed, output = await _run_with_messages(monkeypatch, tmp_path, messages)
    assert [(a.type, a.tool_call_id) for a in streamed] == [
        ("tool_use", "t1"),
        ("tool_use", "t2"),
        ("tool_use", "t3"),
        ("tool_result", "t2"),
        ("tool_result", "t3"),
    ]
    assert output.activities == streamed

    redactor = ActivityRedactor(env={})
    redaction_pass = redactor.start_pass("full")
    redacted = [
        redaction_pass.apply(a.type, a.content, tool_call_id=a.tool_call_id)
        for a in output.activities
    ]

    assert redacted == [
        ("tool_use", 'Bash {"command": "mkdir -p build"}'),
        ("tool_use", f"Read {SENSITIVE_PLACEHOLDER}"),
        ("tool_use", 'Read {"file_path": "src/ok.py"}'),
        ("tool_result", SENSITIVE_PLACEHOLDER),
        ("tool_result", "ok file"),
    ]


async def test_user_message_tool_result_without_call_id_fails_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    messages: list[Any] = [
        UserMessage(content=[ToolResultBlock(tool_use_id="", content="uncorrelated output")]),
        _success_result(),
    ]

    streamed, output = await _run_with_messages(monkeypatch, tmp_path, messages)
    assert [(a.type, a.tool_call_id) for a in streamed] == [("tool_result", None)]

    redaction_pass = ActivityRedactor(env={}).start_pass("full")
    redacted = [
        redaction_pass.apply(a.type, a.content, tool_call_id=a.tool_call_id)
        for a in output.activities
    ]
    assert redacted == [("tool_result", UNCORRELATED_RESULT_PLACEHOLDER)]
