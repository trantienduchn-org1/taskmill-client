import json
from typing import Any

from taskmill_client.core.domain.harness import AgentActivity
from taskmill_client.infra.harness.codex_turn import CodexTurn
from taskmill_client.pkg.activity_redactor import (
    SENSITIVE_PLACEHOLDER,
    UNCORRELATED_RESULT_PLACEHOLDER,
    ActivityRedactor,
)


def _line(event: dict[str, Any]) -> bytes:
    return json.dumps(event).encode()


def _redact_all(activities: list[AgentActivity]) -> list[tuple[str, str]]:
    redaction = ActivityRedactor(env={}).start_pass("full")
    out: list[tuple[str, str]] = []
    for activity in activities:
        sent = redaction.apply(activity.type, activity.content, tool_call_id=activity.tool_call_id)
        if sent is not None:
            out.append(sent)
    return out


def test_codex_turn_should_correlate_call_ids_and_redact_env_after_unpaired_events() -> None:
    # Setup
    turn = CodexTurn("taskmill")
    events: list[dict[str, Any]] = [
        {
            "type": "item.completed",
            "item": {
                "id": "fc_1",
                "type": "file_change",
                "changes": [{"kind": "update", "path": "src/a.py"}],
            },
        },
        {
            "type": "item.completed",
            "item": {"id": "ws_2", "type": "web_search", "query": "python docs"},
        },
        {
            "type": "item.started",
            "item": {"id": "cmd_3", "type": "command_execution", "command": "true"},
        },
        {
            "type": "item.completed",
            "item": {
                "id": "cmd_3",
                "type": "command_execution",
                "command": "true",
                "aggregated_output": "",
                "exit_code": 0,
            },
        },
        {
            "type": "item.started",
            "item": {"id": "cmd_4", "type": "command_execution", "command": "cat .env"},
        },
        {
            "type": "item.completed",
            "item": {
                "id": "cmd_4",
                "type": "command_execution",
                "command": "cat .env",
                "aggregated_output": "RAW_ENV_VALUE=synthetic_secret_123",
                "exit_code": 0,
            },
        },
        {
            "type": "item.completed",
            "item": {
                "id": "mcp_5",
                "type": "mcp_tool_call",
                "server": "taskmill",
                "tool": "read_ticket",
                "arguments": {"key": "TH-66"},
                "result": {"content": [{"text": "ticket body"}]},
            },
        },
    ]

    # Execute
    activities: list[AgentActivity] = []
    for event in events:
        activities.extend(turn.read(_line(event)))
    redacted = _redact_all(activities)

    # Assert
    by_type_id = [(a.type, a.tool_call_id) for a in activities]
    assert ("tool_use", "cmd_4") in by_type_id
    assert ("tool_result", "cmd_4") in by_type_id
    assert ("tool_use", "mcp_5") in by_type_id
    assert ("tool_result", "mcp_5") in by_type_id
    tool_results = [content for kind, content in redacted if kind == "tool_result"]
    assert tool_results == [SENSITIVE_PLACEHOLDER, "ticket body"]


def test_codex_turn_should_preserve_none_call_id_and_fail_closed_when_id_missing() -> None:
    # Setup
    turn = CodexTurn("taskmill")
    completed_event: dict[str, Any] = {
        "type": "item.completed",
        "item": {
            "type": "command_execution",
            "command": "echo safe",
            "aggregated_output": "safe output",
            "exit_code": 0,
        },
    }

    # Execute
    activities = turn.read(_line(completed_event))
    redacted = _redact_all(activities)

    # Assert
    assert [a.tool_call_id for a in activities] == [None, None]
    assert ("tool_result", UNCORRELATED_RESULT_PLACEHOLDER) in redacted
