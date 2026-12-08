import json
from typing import Any

from taskmill_client.core.domain.harness import AgentActivity
from taskmill_client.infra.harness.antigravity_turn import AntigravityTurn
from taskmill_client.infra.harness.codex_turn import CodexTurn
from taskmill_client.pkg.activity_redactor import ActivityRedactor

COMMAND: str = 'git log --grep "fix: é" | head -n 3'
CLAUDE_STYLE_CALL: str = "Bash " + json.dumps({"command": COMMAND}, ensure_ascii=False)


def _line(event: dict[str, Any]) -> bytes:
    return json.dumps(event).encode()


def _agy_shell_step() -> bytes:
    step: dict[str, Any] = {
        "step_index": 3,
        "step_type": "tool",
        "state": "ACTIVE",
        "tool_info": {"name": "run_command", "parameters": {"CommandLine": COMMAND}},
    }
    return _line({"event": "step_update", "step_update": step})


def _codex_shell_item() -> bytes:
    item: dict[str, Any] = {"id": "item_1", "type": "command_execution", "command": COMMAND}
    return _line({"type": "item.started", "item": item})


def _agy_tool_use() -> str:
    return AntigravityTurn().read(_agy_shell_step())[0].content


def _codex_tool_use() -> str:
    return CodexTurn("taskmill").read(_codex_shell_item())[0].content


def _header_level(content: str) -> tuple[str, str] | None:
    return ActivityRedactor({}).start_pass("header").apply("tool_use", content)


def test_agy_shell_call_is_a_bash_json_command() -> None:
    assert _agy_tool_use() == CLAUDE_STYLE_CALL


def test_codex_shell_call_is_a_bash_json_command() -> None:
    assert _codex_tool_use() == CLAUDE_STYLE_CALL


def test_agy_shell_call_shows_its_command_at_header_level() -> None:
    assert _header_level(_agy_tool_use()) == ("tool_use", f"Bash {COMMAND}")


def test_codex_shell_call_shows_its_command_at_header_level() -> None:
    assert _header_level(_codex_tool_use()) == ("tool_use", f"Bash {COMMAND}")


def test_agy_skill_read_through_the_shell_is_still_detected() -> None:
    step: dict[str, Any] = {
        "step_index": 4,
        "step_type": "tool",
        "state": "DONE",
        "tool_info": {
            "name": "run_command",
            "parameters": {"CommandLine": "cat /skills/principle-tutorial/SKILL.md"},
        },
    }

    activities: list[AgentActivity] = AntigravityTurn().read(
        _line({"event": "step_update", "step_update": step})
    )

    assert ("skill", "principle-tutorial") in [(a.type, a.content) for a in activities]
