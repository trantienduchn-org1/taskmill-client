import json
import re
from typing import Any

from taskmill_client.core.domain.harness import AgentActivity
from taskmill_client.infra.harness.stream_json_turn import (
    MCP_TOOL_PREFIX as MCP_TOOL_PREFIX,
)
from taskmill_client.infra.harness.stream_json_turn import (
    SKILL_FILE as SKILL_FILE,
)
from taskmill_client.infra.harness.stream_json_turn import (
    StreamJsonTurn,
)

# agy's tools that matter here: the shell and a call to an MCP server's tool.
SHELL_TOOL: str = "run_command"
MCP_CALL_TOOL: str = "call_mcp_tool"
# The step of a valid `finish` call, the tool the agent ends its turn with. It carries the
# structured answer; an invalid call shows as a `tool` step that failed.
FINISH_STEP: str = "finish"
# The steps that echo the prompt or carry agy's own bookkeeping, and so are not the agent's work.
QUIET_STEPS: set[str] = {"user_input", "system_message"}


class AntigravityTurn(StreamJsonTurn):
    """What one `agy --output-format stream-json` run has shown so far, read line by line. It
    turns each `step_update` into the activities of the turn, in order, and keeps the
    conversation (session) id and the final `result` for the runtime to act on.

    The agent gives its structured answer in a `finish` call, and agy shows the same JSON as the
    agent's message just before it. That message is held back until the next step shows whether
    `finish` followed; if so it is the answer, not an activity."""

    def __init__(self) -> None:
        super().__init__()
        self._deltas: dict[int, str] = {}
        self.conversation_id: str | None = None
        self.result: dict[str, Any] | None = None

    @property
    def answer(self) -> dict[str, Any] | None:
        """The structured output of a successful run, as agy checked it against the schema."""
        output: Any = (self.result or {}).get("structured_output")
        return output if isinstance(output, dict) else None

    @property
    def usage(self) -> dict[str, Any] | None:
        """The run's usage as the final `result` reports it. A `step_update` carries only its own
        step's."""
        usage: Any = (self.result or {}).get("usage")
        return usage if isinstance(usage, dict) else None

    @property
    def failure(self) -> str | None:
        """Why the run failed, as its `result` says; None for a run that succeeded or has not
        ended."""
        if self.result is None or self.result.get("status") == "SUCCESS":
            return None
        return str(self.result.get("error") or "the run failed")

    def _handle_event(self, event: dict[str, Any]) -> list[AgentActivity]:
        kind: Any = event.get("event")
        if kind == "init":
            self.conversation_id = event.get("conversation_id")
        elif kind == "step_update" and isinstance(event.get("step_update"), dict):
            return self._step(event["step_update"])
        elif kind == "result" and isinstance(event.get("result"), dict):
            return self._end(event["result"])
        return []

    def _end(self, result: dict[str, Any]) -> list[AgentActivity]:
        self.result = result
        activities: list[AgentActivity] = [] if self.answer is not None else self._flush()
        self._held = None
        if self.failure is not None:
            activities.append(AgentActivity("error", self.failure))
        return activities

    def _step(self, step: dict[str, Any]) -> list[AgentActivity]:
        kind: str = str(step.get("step_type"))
        if kind in QUIET_STEPS:
            return []
        if kind == FINISH_STEP:
            self._held = None
            return []
        if kind == "agent_response":
            return self._response(step)
        if kind == "tool":
            return self._tool(step)
        activities: list[AgentActivity] = self._flush()
        if step.get("state") != "ACTIVE":
            extra: dict[str, Any] = {
                key: value
                for key, value in step.items()
                if key not in ("conversation_id", "step_index", "state", "step_type", "usage")
                and key != "duration_seconds"
            }
            if extra:
                activities.append(AgentActivity(kind, json.dumps(extra, ensure_ascii=False)))
        return activities

    def _response(self, step: dict[str, Any]) -> list[AgentActivity]:
        index: int = int(step.get("step_index") or 0)
        self._deltas[index] = self._deltas.get(index, "") + str(step.get("text_delta") or "")
        if step.get("state") == "ACTIVE":
            return []
        flushed: list[AgentActivity] = self._flush()
        self._held = self._deltas.pop(index)
        return flushed

    def _tool(self, step: dict[str, Any]) -> list[AgentActivity]:
        info: dict[str, Any] = step.get("tool_info") or {}
        name: str = str(info.get("name") or step.get("tool_name"))
        completed: bool = step.get("state") != "ACTIVE"
        activities: list[AgentActivity] = self._flush()
        parameters: dict[str, Any] = info.get("parameters") or {}
        tool_call_id: str | None = self._normalize_call_id(step.get("step_index"))
        activities += self._record_call(tool_call_id, completed, self._describe(name, parameters))
        if completed:
            activities += self._skill(parameters)
            activities += self._result(info, tool_call_id)
        return [a for a in activities if a.content.strip()]

    @staticmethod
    def _describe(name: str, parameters: dict[str, Any]) -> str:
        if name == SHELL_TOOL:
            shell_input: dict[str, Any] = {"command": parameters.get("CommandLine")}
            return f"Bash {json.dumps(shell_input, ensure_ascii=False)}"
        if name == MCP_CALL_TOOL:
            arguments: str = json.dumps(parameters.get("Arguments") or {}, ensure_ascii=False)
            server: str = str(parameters.get("ServerName"))
            return f"{MCP_TOOL_PREFIX}{server}__{parameters.get('ToolName')} {arguments}"
        return f"{name} {json.dumps(parameters, ensure_ascii=False)}"

    @staticmethod
    def _skill(parameters: dict[str, Any]) -> list[AgentActivity]:
        target: str = str(parameters.get("Path") or parameters.get("CommandLine") or "")
        skill: re.Match[str] | None = SKILL_FILE.search(target)
        return [AgentActivity("skill", skill.group(1))] if skill else []

    @staticmethod
    def _result(info: dict[str, Any], tool_call_id: str | None) -> list[AgentActivity]:
        error: Any = info.get("error")
        said: str = str(error.get("message")) if isinstance(error, dict) else ""
        return [
            AgentActivity(
                "tool_result",
                said or str(info.get("output") or ""),
                tool_call_id=tool_call_id,
            )
        ]
