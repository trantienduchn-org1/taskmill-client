from claude_agent_sdk import (
    AssistantMessage,
    ResultError,
    ResultMessage,
    ToolResultBlock,
    ToolUseBlock,
)

from taskmill_client.core.domain.harness import AgentActivity, TurnFailure
from taskmill_client.infra.harness.claude_agent_runtime import _activities, _CliErrorInfo
from taskmill_client.pkg.activity_redactor import (
    SENSITIVE_PLACEHOLDER,
    UNCORRELATED_RESULT_PLACEHOLDER,
    ActivityRedactor,
)


def _result_message(
    *,
    is_error: bool = True,
    terminal_reason: str | None = None,
    api_error_status: int | None = None,
    errors: list[str] | None = None,
    result: str | None = None,
    total_cost_usd: float | None = 0.05,
) -> ResultMessage:
    return ResultMessage(
        subtype="error",
        duration_ms=100,
        duration_api_ms=80,
        is_error=is_error,
        num_turns=1,
        session_id="sess-1",
        total_cost_usd=total_cost_usd,
        result=result,
        terminal_reason=terminal_reason,
        api_error_status=api_error_status,
        errors=errors,
    )


def test_cli_error_info_from_result_classifies_session_lost() -> None:
    msg = _result_message(errors=["No conversation found with session ID abc"])
    info = _CliErrorInfo.from_result(msg)

    assert info.failure_kind(rejected=False) is TurnFailure.SESSION_LOST
    assert info.reason() == "No conversation found with session ID abc"
    assert info.cost(msg) == 0.05


def test_cli_error_info_from_result_classifies_usage_limit_and_api_errors() -> None:
    rejected_info = _CliErrorInfo.from_result(_result_message(result="rate limited"))
    assert rejected_info.failure_kind(rejected=True) is TurnFailure.USAGE_LIMIT

    api_status_info = _CliErrorInfo.from_result(_result_message(api_error_status=503))
    assert api_status_info.failure_kind(rejected=False) is TurnFailure.API_ERROR

    terminal_info = _CliErrorInfo.from_result(
        _result_message(terminal_reason="api_error", result="upstream 502\nmore details")
    )
    assert terminal_info.failure_kind(rejected=False) is TurnFailure.API_ERROR
    assert terminal_info.reason() == "api_error: upstream 502"


def test_cli_error_info_from_exception_handles_result_error_and_generic_error() -> None:
    err = ResultError(
        "failed",
        data={
            "terminal_reason": "api_error",
            "api_error_status": 429,
            "errors": ["too many requests"],
            "total_cost_usd": 0.12,
        },
    )
    info = _CliErrorInfo.from_exception(err)

    assert info.failure_kind(rejected=False) is TurnFailure.API_ERROR
    assert info.reason(err) == "api_error: too many requests"
    assert info.cost(None) == 0.12

    generic = RuntimeError("boom")
    generic_info = _CliErrorInfo.from_exception(generic)
    assert generic_info.failure_kind(rejected=False) is TurnFailure.AGENT_ERROR
    assert generic_info.reason(generic) == "RuntimeError: boom"
    assert generic_info.cost(None) == 0.0


def test_cli_error_info_classifies_oauth_and_401_as_auth_error() -> None:
    oauth = _CliErrorInfo.from_result(
        _result_message(
            terminal_reason="api_error",
            result="Failed to authenticate: OAuth session expired and could not be refreshed",
        )
    )
    assert oauth.failure_kind(rejected=False) is TurnFailure.AUTH_ERROR

    unauthorized = _CliErrorInfo.from_result(_result_message(api_error_status=401))
    assert unauthorized.failure_kind(rejected=False) is TurnFailure.AUTH_ERROR


def test_cli_error_info_does_not_misclassify_model_text_as_auth_or_session_lost() -> None:
    model_401 = _CliErrorInfo.from_result(
        _result_message(
            terminal_reason="max_turns",
            result=(
                "The endpoint returns 401 Unauthorized when the token expired; please run /login."
            ),
        )
    )
    assert model_401.failure_kind(rejected=False) is TurnFailure.AGENT_ERROR

    model_session_text = _CliErrorInfo.from_result(
        _result_message(
            result="No conversation found with session ID was printed in a test log",
        )
    )
    assert model_session_text.failure_kind(rejected=False) is TurnFailure.AGENT_ERROR


def test_activities_should_stamp_call_ids_and_redact_env_after_denied_tool() -> None:
    # Setup
    msg = AssistantMessage(
        content=[
            ToolUseBlock(id="toolu_1", name="Bash", input={"command": "rm -rf /"}),
            ToolUseBlock(id="toolu_2", name="Read", input={"file_path": ".env"}),
            ToolResultBlock(tool_use_id="toolu_2", content="DB_PASS=synthetic_val_999"),
            ToolUseBlock(id="toolu_3", name="Read", input={"file_path": "src/ok.py"}),
            ToolResultBlock(tool_use_id="toolu_3", content="ok file"),
        ],
        model="claude-sonnet-4-6",
    )

    # Execute
    activities = _activities(msg)
    stream = [activities[0], AgentActivity("denied", "refused"), *activities[1:]]
    redaction = ActivityRedactor(env={}).start_pass("full")
    redacted = [
        sent
        for a in stream
        if (sent := redaction.apply(a.type, a.content, tool_call_id=a.tool_call_id)) is not None
    ]

    # Assert
    assert [a.tool_call_id for a in activities] == [
        "toolu_1",
        "toolu_2",
        "toolu_2",
        "toolu_3",
        "toolu_3",
    ]
    tool_results = [content for kind, content in redacted if kind == "tool_result"]
    assert tool_results == [SENSITIVE_PLACEHOLDER, "ok file"]


def test_activities_should_keep_none_call_id_and_fail_closed_when_block_id_empty() -> None:
    # Setup
    msg = AssistantMessage(
        content=[
            ToolUseBlock(id="", name="Read", input={"file_path": "src/ok.py"}),
            ToolResultBlock(tool_use_id="", content="uncorrelated output"),
        ],
        model="claude-sonnet-4-6",
    )

    # Execute
    activities = _activities(msg)
    redaction = ActivityRedactor(env={}).start_pass("full")
    redacted = [
        sent
        for a in activities
        if (sent := redaction.apply(a.type, a.content, tool_call_id=a.tool_call_id)) is not None
    ]

    # Assert
    assert [a.tool_call_id for a in activities] == [None, None]
    assert ("tool_result", UNCORRELATED_RESULT_PLACEHOLDER) in redacted
