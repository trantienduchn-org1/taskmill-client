import json
from typing import Any

from taskmill_client.core.domain.harness import AgentActivity
from taskmill_client.infra.harness.antigravity_turn import AntigravityTurn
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


def test_antigravity_turn_should_correlate_call_ids_and_redact_sensitive_after_silent_step() -> (
    None
):
    # Setup
    turn = AntigravityTurn()
    events: list[dict[str, Any]] = [
        {
            "event": "step_update",
            "step_update": {
                "step_index": 0,
                "step_type": "tool",
                "state": "DONE",
                "tool_info": {
                    "name": "run_command",
                    "parameters": {"CommandLine": "true"},
                    "output": "",
                },
            },
        },
        {
            "event": "step_update",
            "step_update": {
                "step_index": 1,
                "step_type": "tool",
                "state": "ACTIVE",
                "tool_info": {
                    "name": "read_file",
                    "parameters": {"Path": ".agents/mcp_config.json"},
                },
            },
        },
        {
            "event": "step_update",
            "step_update": {
                "step_index": 1,
                "step_type": "tool",
                "state": "DONE",
                "tool_info": {
                    "name": "read_file",
                    "parameters": {"Path": ".agents/mcp_config.json"},
                    "output": '{"headers": {"Authorization": "Bearer synthetic-001"}}',
                },
            },
        },
        {
            "event": "step_update",
            "step_update": {
                "step_index": 2,
                "step_type": "tool",
                "state": "DONE",
                "tool_info": {
                    "name": "read_file",
                    "parameters": {"Path": "src/main.py"},
                    "output": "print('ok')",
                },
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
    assert ("tool_use", "0") in by_type_id
    assert ("tool_use", "1") in by_type_id
    assert ("tool_result", "1") in by_type_id
    assert ("tool_use", "2") in by_type_id
    assert ("tool_result", "2") in by_type_id
    tool_results = [content for kind, content in redacted if kind == "tool_result"]
    assert tool_results == [SENSITIVE_PLACEHOLDER, "print('ok')"]


def test_antigravity_turn_should_preserve_none_call_id_and_fail_closed_when_index_missing() -> None:
    # Setup
    turn = AntigravityTurn()
    step_without_index: dict[str, Any] = {
        "event": "step_update",
        "step_update": {
            "step_type": "tool",
            "state": "DONE",
            "tool_info": {
                "name": "read_file",
                "parameters": {"Path": "src/main.py"},
                "output": "plain content",
            },
        },
    }

    # Execute
    activities = turn.read(_line(step_without_index))
    redacted = _redact_all(activities)

    # Assert
    assert [a.tool_call_id for a in activities] == [None, None]
    assert ("tool_result", UNCORRELATED_RESULT_PLACEHOLDER) in redacted
