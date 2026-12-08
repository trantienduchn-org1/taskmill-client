import json
from pathlib import Path

import pytest

from taskmill_client.core.domain.actor import Actor, ActorKind, Role
from taskmill_client.core.domain.fleet import AgentProvider
from taskmill_client.core.domain.harness import (
    Agent,
    AgentQuery,
    AgentQueryStatus,
    TurnFailure,
)
from taskmill_client.core.domain.ticket import TicketStatus
from taskmill_client.infra.harness.antigravity_agent_runtime import AntigravityAgentRuntime
from taskmill_client.infra.harness.codex_agent_runtime import CodexAgentRuntime


def _query(provider: AgentProvider) -> AgentQuery:
    agent = Agent(
        actor=Actor(id=1, username="dev-1", display_name="dev-1", kind=ActorKind.AGENT, role="dev"),
        role=Role.DEV,
        cwd=Path("."),
        provider=provider,
        model="test-model",
    )
    return AgentQuery(
        agent=agent,
        ticket_id=1,
        ticket_key="TM-1",
        ticket_status=TicketStatus.IN_PROGRESS,
        prompt="work",
        allowed=[AgentQueryStatus.COMPLETED],
        board_token="tok",
        opening_prompt="",
    )


@pytest.mark.parametrize(
    ("failure", "stderr", "expected_fragment"),
    [
        ("   \n  ", "  \t ", "codex exited with status 1"),
        (None, "   ", "codex exited with status 1"),
        ("", "", "codex exited with status 1"),
        (json.dumps({"error": {"message": "   \n  "}}), "", "error"),
    ],
)
def test_codex_error_handles_whitespace_and_empty_text_without_index_error(
    failure: str | None, stderr: str, expected_fragment: str
) -> None:
    err = CodexAgentRuntime._error(
        "dev-1 on ticket 1",
        _query(AgentProvider.CODEX),
        failure,
        stderr,
        1,
        [],
    )
    assert err.kind is TurnFailure.AGENT_ERROR
    assert expected_fragment in str(err)


@pytest.mark.parametrize(
    ("failure", "stderr", "expected_fragment"),
    [
        ("   \n  ", "  \t ", "agy exited with status 1"),
        (None, "   ", "agy exited with status 1"),
        ("", "", "agy exited with status 1"),
        (None, 'AGY_ERROR: {"short_error": "   "}', "AGY_ERROR:"),
    ],
)
def test_antigravity_error_handles_whitespace_and_empty_text_without_index_error(
    failure: str | None, stderr: str, expected_fragment: str
) -> None:
    err = AntigravityAgentRuntime._error(
        "dev-1 on ticket 1",
        failure,
        stderr,
        1,
        [],
    )
    assert err.kind is TurnFailure.AGENT_ERROR
    assert expected_fragment in str(err)


def test_codex_and_antigravity_classify_auth_errors_and_policy_gives_up_immediately() -> None:
    from taskmill_client.core.service.harness.turn_failure_policy import decide_turn_failure

    codex_err = CodexAgentRuntime._error(
        "dev-1 on ticket 1",
        _query(AgentProvider.CODEX),
        json.dumps({"status": 401, "error": {"code": "token_expired", "message": "Token expired"}}),
        "",
        1,
        [],
    )
    assert codex_err.kind is TurnFailure.AUTH_ERROR

    agy_err = AntigravityAgentRuntime._error(
        "dev-1 on ticket 1",
        None,
        'AGY_ERROR: {"status": "UNAUTHENTICATED", "short_error": "OAuth expired"}',
        1,
        [],
    )
    assert agy_err.kind is TurnFailure.AUTH_ERROR

    action = decide_turn_failure("dev-1", codex_err, strikes=1)
    assert action.give_up is True
    assert action.retry_delay is None
    assert action.forget is True


def test_codex_and_antigravity_do_not_misclassify_stderr_401_as_auth_error() -> None:
    codex_stderr = CodexAgentRuntime._error(
        "dev-1 on ticket 1",
        _query(AgentProvider.CODEX),
        None,
        "gh: HTTP 401 Unauthorized: token expired while viewing issue",
        1,
        [],
    )
    assert codex_stderr.kind is TurnFailure.AGENT_ERROR

    agy_stderr = AntigravityAgentRuntime._error(
        "dev-1 on ticket 1",
        None,
        "warning: tool returned 401 unauthorized (token expired)",
        1,
        [],
    )
    assert agy_stderr.kind is TurnFailure.AGENT_ERROR
