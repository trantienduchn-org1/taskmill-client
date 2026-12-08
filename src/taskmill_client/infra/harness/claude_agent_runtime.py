import asyncio
import json
import re
import warnings
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from claude_agent_sdk import (
    AssistantMessage,
    CanUseToolShadowedWarning,
    ClaudeAgentOptions,
    RateLimitEvent,
    ResultError,
    ResultMessage,
    TextBlock,
    ThinkingBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)
from claude_agent_sdk import (
    query as sdk_query,
)

from taskmill_client.core.domain.fleet import role_skill
from taskmill_client.core.domain.harness import (
    AgentActivity,
    AgentOutput,
    AgentQuery,
    AgentRunError,
    TurnFailure,
)
from taskmill_client.core.port.agent_runtime import AgentRuntime
from taskmill_client.infra.harness.claude_policy import (
    SKILL_TOOL,
    build_claude_options,
)
from taskmill_client.infra.harness.session_prompt import session_prompt
from taskmill_client.infra.harness.subprocess_runtime import decode_agent_output

# The tool the SDK gives the model to return the answer that `output_format` asks for.
STRUCTURED_OUTPUT_TOOL: str = "StructuredOutput"
AUTH_ERROR_TEXT: re.Pattern[str] = re.compile(
    r"failed to authenticate|oauth.*expired|authentication_error|"
    r"invalid x-api-key|not logged in|please run /login",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class _CliErrorInfo:
    """Normalized CLI error from either `ResultMessage(is_error=True)` or `ResultError`."""

    terminal_reason: str | None = None
    api_error_status: int | None = None
    errors: tuple[str, ...] = ()
    result_text: str | None = None
    total_cost_usd: float | None = None

    @classmethod
    def from_result(cls, result: ResultMessage) -> "_CliErrorInfo":
        return cls(
            terminal_reason=result.terminal_reason,
            api_error_status=result.api_error_status,
            errors=tuple(result.errors or ()),
            result_text=result.result,
            total_cost_usd=result.total_cost_usd,
        )

    @classmethod
    def from_exception(cls, error: Exception) -> "_CliErrorInfo":
        if not isinstance(error, ResultError):
            return cls()
        data: dict[str, Any] = error.data
        raw_status: Any = data.get("api_error_status")
        raw_cost: Any = data.get("total_cost_usd")
        raw_terminal: Any = data.get("terminal_reason")
        raw_result: Any = data.get("result")
        return cls(
            terminal_reason=str(raw_terminal) if raw_terminal else None,
            api_error_status=raw_status if isinstance(raw_status, int) else None,
            errors=tuple(str(item) for item in (data.get("errors") or ())),
            result_text=str(raw_result) if raw_result else None,
            total_cost_usd=float(raw_cost) if isinstance(raw_cost, int | float) else None,
        )

    def failure_kind(self, rejected: bool) -> TurnFailure:
        """What went wrong, from the CLI's error result. A resume of a session the CLI no longer
        has fails at once with "No conversation found with session ID"."""
        errors_text: str = " ".join(self.errors)
        if "No conversation found with session ID" in errors_text:
            return TurnFailure.SESSION_LOST
        if rejected:
            return TurnFailure.USAGE_LIMIT
        if (
            self.api_error_status == 401
            or AUTH_ERROR_TEXT.search(errors_text)
            or (
                self.terminal_reason == "api_error"
                and AUTH_ERROR_TEXT.search(self.result_text or "")
            )
        ):
            return TurnFailure.AUTH_ERROR
        if self.terminal_reason == "api_error" or (
            self.api_error_status is not None
            and (self.api_error_status == 429 or self.api_error_status >= 500)
        ):
            return TurnFailure.API_ERROR
        return TurnFailure.AGENT_ERROR

    def reason(self, error: Exception | None = None) -> str:
        """The failure in one line: what the CLI reported, else the exception itself."""
        said: str = " ".join(self.errors) or (self.result_text or "")
        if not said and error is not None:
            said = f"{type(error).__name__}: {error}"
        prefix: str = f"{self.terminal_reason}: " if self.terminal_reason else ""
        return prefix + (said.strip().splitlines() or ["failed"])[0]

    def cost(self, result: ResultMessage | None) -> float:
        if result is not None and result.total_cost_usd:
            return result.total_cost_usd
        return self.total_cost_usd or 0.0


class ClaudeAgentRuntime(AgentRuntime):
    """Implements AgentRuntime on the Claude Agent SDK, the way v2's ClaudeSDK.query did: one
    query() per turn, its final answer held to the turn's schema by `output_format`.

    The agent's tools are the board's, served over MCP at `mcp_url`, which the agent signs in to
    with the turn's `board_token`."""

    def __init__(self, mcp_url: str) -> None:
        self._mcp_url = mcp_url
        # TaskStop and the board's tools are allowed whole on purpose: the SDK warns that such a
        # rule makes can_use_tool unreachable for them, which is the intent.
        warnings.filterwarnings("ignore", category=CanUseToolShadowedWarning)

    async def query(self, query: AgentQuery) -> AsyncIterator[AgentActivity | AgentOutput]:
        denied: asyncio.Queue[AgentActivity] = asyncio.Queue()
        options: ClaudeAgentOptions = build_claude_options(self._mcp_url, query, denied)
        result: ResultMessage | None = None
        limit: str | None = None  # when a rejected rate limit lifts, once the CLI has said so
        rejected: bool = False
        text: list[str] = []
        activities: list[AgentActivity] = []
        who: str = f"{query.agent.actor.username} on ticket {query.ticket_id}"
        try:
            if query.session_id is None:
                # The opening prompt every new session gets loads the role skill: record it so.
                opened = AgentActivity("skill", role_skill(query.agent.role.value))
                activities.append(opened)
                yield opened
            async for message in sdk_query(
                prompt=session_prompt(query, mcp_url=self._mcp_url), options=options
            ):
                # A refusal comes after the tool_use it refuses and before the next message.
                while not denied.empty():
                    refusal = denied.get_nowait()
                    activities.append(refusal)
                    yield refusal
                if isinstance(message, AssistantMessage):
                    text.extend(b.text for b in message.content if isinstance(b, TextBlock))
                    for activity in _activities(message):
                        activities.append(activity)
                        yield activity
                elif isinstance(message, UserMessage):
                    for activity in _user_activities(message):
                        activities.append(activity)
                        yield activity
                elif isinstance(message, RateLimitEvent):
                    if message.rate_limit_info.status == "rejected":
                        rejected = True
                        limit = _iso(message.rate_limit_info.resets_at)
                elif isinstance(message, ResultMessage):
                    # A session's opening command can end in a result of its own, before the work
                    # message gets one. The CLI reports total_cost_usd cumulatively over the run,
                    # so the last result's cost covers both.
                    result = message
            while not denied.empty():
                refusal = denied.get_nowait()
                activities.append(refusal)
                yield refusal
        except Exception as error:
            info = _CliErrorInfo.from_exception(error)
            raise _build_run_error(who, info, result, rejected, limit, activities, error) from error
        if result is None:
            raise AgentRunError(f"{who}: the query ended without a result", cost=0.0)
        if result.is_error:
            info = _CliErrorInfo.from_result(result)
            raise _build_run_error(who, info, result, rejected, limit, activities)
        yield _output(query, result, text, activities)


def _build_run_error(
    who: str,
    info: _CliErrorInfo,
    result: ResultMessage | None,
    rejected: bool,
    limit: str | None,
    activities: list[AgentActivity],
    error: Exception | None = None,
) -> AgentRunError:
    usage = result.model_usage if result is not None else None
    return AgentRunError(
        f"{who}: {info.reason(error)}",
        info.failure_kind(rejected),
        limit,
        info.cost(result),
        activities,
        usage,
    )


def _iso(unix_seconds: int | None) -> str | None:
    if unix_seconds is None:
        return None
    return datetime.fromtimestamp(unix_seconds, UTC).isoformat(timespec="seconds")


def _activities(message: AssistantMessage) -> list[AgentActivity]:
    """One activity per content block of the assistant message, in order. A call of the Skill
    tool is a `skill` activity holding the skill's name: the record of what an agent loaded.
    Left out: empty blocks, and the call that hands in the final answer, which the summary
    comment already shows."""
    activities: list[AgentActivity] = []
    for block in message.content:
        if isinstance(block, TextBlock):
            activities.append(AgentActivity("text", block.text))
        elif isinstance(block, ThinkingBlock):
            activities.append(AgentActivity("thinking", block.thinking))
        elif isinstance(block, ToolUseBlock):
            if block.name == SKILL_TOOL and isinstance(block.input.get("skill"), str):
                activities.append(AgentActivity("skill", block.input["skill"]))
            elif block.name != STRUCTURED_OUTPUT_TOOL:
                call: str = f"{block.name} {json.dumps(block.input, ensure_ascii=False)}"
                activities.append(AgentActivity("tool_use", call, tool_call_id=block.id or None))
        elif isinstance(block, ToolResultBlock):
            activities.append(
                AgentActivity(
                    "tool_result",
                    str(block.content or ""),
                    tool_call_id=block.tool_use_id or None,
                )
            )
        else:
            activities.append(AgentActivity(type(block).__name__, str(block)))
    return [a for a in activities if a.content.strip()]


def _user_activities(message: UserMessage) -> list[AgentActivity]:
    """Extract tool_result blocks from a UserMessage while ignoring user prompt text."""
    if not isinstance(message.content, list):
        return []
    activities: list[AgentActivity] = []
    for block in message.content:
        if isinstance(block, ToolResultBlock):
            formatted: str = _format_tool_result(block.content)
            if formatted.strip():
                activities.append(
                    AgentActivity(
                        "tool_result",
                        formatted,
                        tool_call_id=block.tool_use_id or None,
                    )
                )
    return activities


def _format_tool_result(content: str | list[dict[str, Any]] | None) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    parts: list[str] = []
    for item in content:
        if (
            isinstance(item, dict)
            and item.get("type") == "text"
            and isinstance(item.get("text"), str)
        ):
            parts.append(item["text"])
        elif isinstance(item, dict):
            parts.append(json.dumps(item, ensure_ascii=False))
        else:
            parts.append(str(item))
    return "\n".join(part for part in parts if part)


def _output(
    query: AgentQuery,
    result: ResultMessage,
    text: list[str],
    activities: list[AgentActivity],
) -> AgentOutput:
    who: str = f"{query.agent.actor.username} on ticket {query.ticket_id}"
    cost: float = result.total_cost_usd or 0.0
    usage = result.model_usage
    if result.subtype != "success" or not isinstance(result.structured_output, dict):
        last: str = text[-1][:200] if text else "(no text)"
        raise AgentRunError(
            f"{who}: no structured output (subtype {result.subtype}); last text: {last}",
            cost=cost,
            activities=activities,
            usage=usage,
        )
    return decode_agent_output(
        who,
        result.structured_output,
        query,
        result.session_id,
        cost,
        activities,
        usage,
        report_error_usage=True,
    )
