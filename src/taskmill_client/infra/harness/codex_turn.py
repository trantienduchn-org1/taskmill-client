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


class CodexTurn(StreamJsonTurn):
    """What one `codex exec --json` run has shown so far, read line by line. It turns each event
    into the activities of the turn, in order, and keeps the session (thread) id, the answer and
    the failure for the runtime to act on.

    The answer is the last agent message: codex holds every message to the output schema, so the
    earlier ones are the agent talking to itself, and only the last is the answer. It is held back
    until another event shows it was not the last, and never becomes an activity."""

    def __init__(self, mcp_server: str) -> None:
        super().__init__()
        self._mcp_server = mcp_server
        self.thread_id: str | None = None
        self.failure: str | None = None
        self.usage: dict[str, Any] | None = None

    @property
    def answer(self) -> str | None:
        return self._held

    def _handle_event(self, event: dict[str, Any]) -> list[AgentActivity]:
        kind: Any = event.get("type")
        if kind == "thread.started":
            self.thread_id = event.get("thread_id")
        elif kind == "turn.completed":
            usage: Any = event.get("usage")
            self.usage = usage if isinstance(usage, dict) else None
        elif kind == "turn.failed":
            self.failure = str((event.get("error") or {}).get("message") or "turn failed")
        elif kind in ("item.started", "item.completed") and isinstance(event.get("item"), dict):
            return self._item(kind == "item.completed", event["item"])
        return []

    def _item(self, completed: bool, item: dict[str, Any]) -> list[AgentActivity]:
        kind: Any = item.get("type")
        if kind == "agent_message":
            return self._message(str(item.get("text") or "")) if completed else []
        activities: list[AgentActivity] = self._flush()
        if kind == "reasoning":
            if completed and str(item.get("text") or "").strip():
                activities.append(AgentActivity("thinking", str(item["text"])))
        elif kind == "command_execution":
            activities += self._command(completed, item)
        elif kind == "mcp_tool_call":
            activities += self._mcp_call(completed, item)
        elif kind == "file_change":
            if completed:
                changes: str = ", ".join(
                    f"{c.get('kind')} {c.get('path')}" for c in item.get("changes") or []
                )
                tool_call_id: str | None = self._normalize_call_id(item.get("id"))
                activities.append(
                    AgentActivity("tool_use", f"file_change {changes}", tool_call_id=tool_call_id)
                )
        elif kind == "web_search":
            if completed:
                tool_call_id = self._normalize_call_id(item.get("id"))
                activities.append(
                    AgentActivity(
                        "tool_use", f"web_search {item.get('query')}", tool_call_id=tool_call_id
                    )
                )
        elif kind == "error":
            if completed:
                activities.append(AgentActivity("error", str(item.get("message") or "")))
        elif completed:
            activities.append(AgentActivity(str(kind), json.dumps(item, ensure_ascii=False)))
        return activities

    def _message(self, text: str) -> list[AgentActivity]:
        flushed: list[AgentActivity] = self._flush()
        self._held = text
        return flushed

    def _command(self, completed: bool, item: dict[str, Any]) -> list[AgentActivity]:
        command: str = str(item.get("command") or "")
        call: str = f"Bash {json.dumps({'command': command}, ensure_ascii=False)}"
        tool_call_id: str | None = self._normalize_call_id(item.get("id"))
        activities: list[AgentActivity] = self._record_call(tool_call_id, completed, call)
        skill: re.Match[str] | None = SKILL_FILE.search(command)
        if skill and activities:
            activities.append(AgentActivity("skill", skill.group(1)))
        if completed:
            output: str = str(item.get("aggregated_output") or "")
            code: Any = item.get("exit_code")
            result: str = output if code in (0, None) else f"{output}\n(exit code {code})"
            activities.append(AgentActivity("tool_result", result, tool_call_id=tool_call_id))
        return [a for a in activities if a.content.strip()]

    def _mcp_call(self, completed: bool, item: dict[str, Any]) -> list[AgentActivity]:
        server: str = str(item.get("server") or self._mcp_server)
        arguments: str = json.dumps(item.get("arguments") or {}, ensure_ascii=False)
        tool_call_id: str | None = self._normalize_call_id(item.get("id"))
        activities: list[AgentActivity] = self._record_call(
            tool_call_id,
            completed,
            f"{MCP_TOOL_PREFIX}{server}__{item.get('tool')} {arguments}",
        )
        if completed:
            error: Any = item.get("error")
            result: Any = item.get("result") or {}
            parts: list[str] = [
                str(block.get("text") or block)
                for block in result.get("content") or []
                if isinstance(block, dict)
            ]
            said: str = str(error.get("message")) if error else "\n".join(parts)
            activities.append(AgentActivity("tool_result", said, tool_call_id=tool_call_id))
        return [a for a in activities if a.content.strip()]
