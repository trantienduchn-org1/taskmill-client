import json
import re
from abc import ABC, abstractmethod
from typing import Any

from taskmill_client.core.domain.harness import AgentActivity

# What the agent reads to load a skill: its SKILL.md, by the link in its folder or the real path
# behind it.
SKILL_FILE: re.Pattern[str] = re.compile(r"/([\w.-]+)/SKILL\.md")
MCP_TOOL_PREFIX: str = "mcp__"


class StreamJsonTurn(ABC):
    """Base parser for line-delimited JSON CLI streams (`agy` and `codex`).

    Holds back the latest agent text message until another event proves it is not the final
    structured answer, and deduplicates `tool_use` emissions across start/complete events."""

    def __init__(self) -> None:
        self._held: str | None = None
        self._started: set[str] = set()

    def read(self, line: bytes) -> list[AgentActivity]:
        """Return the activities produced by one line of stdout. Non-JSON lines are kept as
        `stdout` activities so nothing the CLI prints goes unseen."""
        text: str = line.decode(errors="replace").strip()
        if not text:
            return []
        try:
            event: Any = json.loads(text)
        except ValueError:
            return self._flush() + [AgentActivity("stdout", text)]
        if not isinstance(event, dict):
            return self._flush() + [AgentActivity("stdout", text)]
        return self._handle_event(event)

    @abstractmethod
    def _handle_event(self, event: dict[str, Any]) -> list[AgentActivity]:
        """Parse one decoded JSON event object."""

    def _flush(self) -> list[AgentActivity]:
        held: str | None = self._held
        self._held = None
        return [AgentActivity("text", held)] if held and held.strip() else []

    @staticmethod
    def _normalize_call_id(raw_id: Any) -> str | None:
        if raw_id is None:
            return None
        text: str = str(raw_id)
        return text if text != "" else None

    def _record_call(
        self, call_id: int | str | None, completed: bool, call: str
    ) -> list[AgentActivity]:
        """Emit `tool_use` once for a call: on its start, or on its end if no start was seen."""
        tool_call_id: str | None = self._normalize_call_id(call_id)
        if not completed:
            if tool_call_id is not None:
                self._started.add(tool_call_id)
            return [AgentActivity("tool_use", call, tool_call_id=tool_call_id)]
        if tool_call_id is not None and tool_call_id in self._started:
            self._started.discard(tool_call_id)
            return []
        return [AgentActivity("tool_use", call, tool_call_id=tool_call_id)]
