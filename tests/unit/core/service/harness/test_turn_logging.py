import asyncio
import logging
import re
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from taskmill_client.core.domain.actor import Actor, ActorKind, Role
from taskmill_client.core.domain.fleet import AgentProvider
from taskmill_client.core.domain.harness import (
    Agent,
    AgentActivity,
    AgentOutput,
    AgentQuery,
    AgentQueryStatus,
    AgentRunError,
    ClientAction,
    ClientGate,
    CompleteTurnOutcome,
    CompleteTurnResult,
    DaemonWorkRequest,
    StartTurnOutcome,
    StartTurnResult,
    TicketPrState,
    TurnBundle,
    TurnContract,
    TurnFailure,
    TurnResult,
)
from taskmill_client.core.domain.ticket import TicketStatus
from taskmill_client.core.port.pull_request_gateway import (
    MergeOptions,
    PrCheck,
    PullRequestRef,
    PullRequestSnapshot,
)
from taskmill_client.core.service.harness.agent_worker import AgentWorker
from taskmill_client.core.service.harness.post_turn_merge import PostTurnGateRunner
from taskmill_client.core.service.harness.turn_executor import TurnExecutor
from taskmill_client.core.service.harness.usage_pause import UsagePause
from taskmill_client.pkg.activity_redactor import ActivityLevel

_TURN_EXECUTOR_LOGGER = "taskmill_client.core.service.harness.turn_executor"
_AGENT_WORKER_LOGGER = "taskmill_client.core.service.harness.agent_worker"
_PR_URL = "https://github.com/org/repo/pull/12"
_PR_REF = PullRequestRef(owner="org", repo="repo", number=12, url=_PR_URL)


class _ScriptedRuntime:
    def __init__(
        self,
        handler: Callable[[AgentQuery], AsyncIterator[AgentActivity | AgentOutput]],
    ) -> None:
        self._handler = handler

    async def query(self, query: AgentQuery) -> AsyncIterator[AgentActivity | AgentOutput]:
        async for item in self._handler(query):
            yield item


def _raising_runtime(error: Exception) -> _ScriptedRuntime:
    async def handler(_query: AgentQuery) -> AsyncIterator[AgentActivity | AgentOutput]:
        raise error
        if False:  # pragma: no cover
            yield AgentActivity("text", "")

    return _ScriptedRuntime(handler)


def _output(
    status: AgentQueryStatus = AgentQueryStatus.COMPLETED,
    *,
    summary: str = "done",
    ask_to: str | None = None,
    question: str | None = None,
) -> AgentOutput:
    return AgentOutput(
        session_id="sess-1",
        total_cost=0.1,
        status=status,
        summary=summary,
        activities=[],
        ask_to=ask_to,
        question=question,
    )


def _agent(tmp_path: Path) -> Agent:
    return Agent(
        actor=Actor(id=1, username="dev", display_name="Dev", kind=ActorKind.AGENT, role="dev"),
        role=Role.DEV,
        cwd=tmp_path,
        provider=AgentProvider.CLAUDE,
        model="claude-sonnet-4-6",
    )


def _turn(
    *,
    status: TicketStatus = TicketStatus.IN_PROGRESS,
    contract: TurnContract | None = None,
) -> TurnBundle:
    return TurnBundle(
        request_id=10,
        ticket_id=42,
        ticket_key="TM-42",
        ticket_status=status,
        prompt="do work",
        allowed_outputs=[AgentQueryStatus.COMPLETED, AgentQueryStatus.ASK],
        session_id="sess-1",
        turn_time_limit_min=5,
        contract=contract or TurnContract(),
    )


def _make_environment(agent: Agent) -> MagicMock:
    env = MagicMock()
    env.personal_mode = False
    env.for_turn = AsyncMock(return_value=agent)
    env.board_token = AsyncMock(return_value="tok")
    env.env_for_role = AsyncMock(return_value={"GH_TOKEN": "tok"})
    env.logins = AsyncMock(return_value=[])
    env.require_skills = MagicMock()
    return env


def _make_worker(
    tmp_path: Path,
    control_plane: AsyncMock,
    runtime: _ScriptedRuntime,
    *,
    merge_gate: AsyncMock | None = None,
) -> AgentWorker:
    agent = _agent(tmp_path)
    return AgentWorker(
        agent=agent,
        control_plane=control_plane,
        runtime=runtime,
        environment=_make_environment(agent),
        usage_pause=UsagePause(),
        opening_prompt="hello",
        merge_gate=merge_gate,
    )


def _info_messages(caplog: pytest.LogCaptureFixture, logger_name: str) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.name == logger_name and r.levelno == logging.INFO
    ]


async def test_turn_executor_should_log_redacted_single_line_actions_only_when_activity_off(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # Setup
    long_path = "src/" + ("nested/" * 40) + "file.py"

    async def handler(_query: AgentQuery) -> AsyncIterator[AgentActivity | AgentOutput]:
        yield AgentActivity("skill", "python")
        yield AgentActivity("tool_use", 'Read {"file_path": "src/app.py"}', tool_call_id="c1")
        yield AgentActivity("tool_result", "raw file contents should not appear", tool_call_id="c1")
        yield AgentActivity("tool_use", 'Read {"file_path": ".env"}', tool_call_id="c2")
        yield AgentActivity(
            "tool_use",
            'Bash {"command": "curl -H \'Authorization: Bearer ghp_1234567890abcdef\' '
            'https://example.com"}',
            tool_call_id="c3",
        )
        yield AgentActivity("skill", "multi\nline\r\n   skill   name")
        yield AgentActivity("tool_use", f'Read {{"file_path": "{long_path}"}}', tool_call_id="c4")
        yield AgentActivity("thinking", "long internal chain of thought")
        yield AgentActivity("text", "Assistant prose that should stay out of INFO")
        yield _output()

    completed_results: list[TurnResult] = []

    async def complete_turn(_request_id: int, result: TurnResult) -> CompleteTurnResult:
        completed_results.append(result)
        return CompleteTurnResult(outcome=CompleteTurnOutcome.APPLIED)

    control_plane = AsyncMock()
    control_plane.record_activity = AsyncMock()
    control_plane.complete_turn = AsyncMock(side_effect=complete_turn)
    agent = _agent(tmp_path)
    env = _make_environment(agent)
    executor = TurnExecutor(
        agent=agent,
        control_plane=control_plane,
        runtime=_ScriptedRuntime(handler),
        environment=env,
        post_turn_gates=PostTurnGateRunner(control_plane, None, env, MergeOptions(), tmp_path),
        activity_level=ActivityLevel.OFF,
    )

    # Execute
    with caplog.at_level(logging.INFO, logger=_TURN_EXECUTOR_LOGGER):
        await executor.execute(
            DaemonWorkRequest(id=10, ticket_id=42),
            _turn(),
            opening_prompt="hello",
            nudge=None,
            give_up_if_refused=False,
            turn_steps=[],
        )

    # Assert
    messages = _info_messages(caplog, _TURN_EXECUTOR_LOGGER)
    assert "[dev][TM-42] skill: python" in messages
    assert "[dev][TM-42] tool_use: Read src/app.py" in messages
    assert "[dev][TM-42] tool_use: Read [REDACTED: sensitive path]" in messages
    assert "[dev][TM-42] skill: multi line skill name" in messages
    assert any(
        m.startswith("[dev][TM-42] tool_use: Bash curl -H 'Authorization: Bearer [REDACTED]'")
        for m in messages
    )
    assert any(
        m.startswith("[dev][TM-42] tool_use: Read src/") and m.endswith("...") for m in messages
    )
    assert all("\n" not in m and "\r" not in m for m in messages)
    joined = "\n".join(messages)
    assert "ghp_1234567890abcdef" not in joined
    assert "raw file contents" not in joined
    assert "long internal chain of thought" not in joined
    assert "Assistant prose that should stay out of INFO" not in joined
    assert "Turn started" not in joined
    assert "Turn finished" not in joined
    assert "Turn failed" not in joined
    assert "Turn cancelled" not in joined
    control_plane.record_activity.assert_not_awaited()
    assert len(completed_results) == 1
    assert completed_results[0].activities == []


async def test_agent_worker_should_log_turn_started_and_finished_with_duration(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # Setup
    async def handler(_query: AgentQuery) -> AsyncIterator[AgentActivity | AgentOutput]:
        yield _output()

    control_plane = AsyncMock()
    control_plane.start_turn = AsyncMock(
        return_value=StartTurnResult(outcome=StartTurnOutcome.STARTED, turn=_turn())
    )
    control_plane.complete_turn = AsyncMock(
        return_value=CompleteTurnResult(outcome=CompleteTurnOutcome.APPLIED)
    )
    worker = _make_worker(tmp_path, control_plane, _ScriptedRuntime(handler))

    # Execute
    with caplog.at_level(logging.INFO, logger=_AGENT_WORKER_LOGGER):
        await worker._run_locked(DaemonWorkRequest(id=10, ticket_id=42), [])

    # Assert
    messages = _info_messages(caplog, _AGENT_WORKER_LOGGER)
    assert messages[0] == "[dev][TM-42] Turn started (status=in_progress, request=10)"
    assert re.fullmatch(
        r"\[dev\]\[TM-42\] Turn finished \(outcome=applied, duration=\d+\.\ds\)",
        messages[1],
    )


@pytest.mark.parametrize(
    "failure_kind",
    [TurnFailure.STOPPED, TurnFailure.TIMED_OUT, TurnFailure.API_ERROR],
)
async def test_agent_worker_should_log_agent_run_error_once_with_ticket_key_and_duration(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    failure_kind: TurnFailure,
) -> None:
    # Setup
    control_plane = AsyncMock()
    control_plane.start_turn = AsyncMock(
        return_value=StartTurnResult(outcome=StartTurnOutcome.STARTED, turn=_turn())
    )
    control_plane.fail_turn = AsyncMock()
    worker = _make_worker(
        tmp_path, control_plane, _raising_runtime(AgentRunError("boom", kind=failure_kind))
    )

    # Execute
    with caplog.at_level(logging.INFO, logger=_AGENT_WORKER_LOGGER):
        await worker._run_locked(DaemonWorkRequest(id=10, ticket_id=42), [])

    # Assert
    failure_records = [
        r
        for r in caplog.records
        if r.name == _AGENT_WORKER_LOGGER and "Turn failed" in r.getMessage()
    ]
    assert len(failure_records) == 1
    assert failure_records[0].levelno == logging.WARNING
    assert re.fullmatch(
        rf"\[dev\]\[TM-42\] Turn failed \(kind={failure_kind.value}, strike=1, request=10, "
        r"duration=\d+\.\ds\): boom",
        failure_records[0].getMessage(),
    )
    assert "[dev][42]" not in caplog.text


async def test_agent_worker_should_log_ask_refused_failure_once_with_ticket_key(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # Setup
    async def handler(_query: AgentQuery) -> AsyncIterator[AgentActivity | AgentOutput]:
        yield _output(AgentQueryStatus.ASK, summary="asking", ask_to="ghost", question="hello?")

    control_plane = AsyncMock()
    control_plane.start_turn = AsyncMock(
        return_value=StartTurnResult(outcome=StartTurnOutcome.STARTED, turn=_turn())
    )
    control_plane.complete_turn = AsyncMock(
        return_value=CompleteTurnResult(
            outcome=CompleteTurnOutcome.ASK_REFUSED, refused_reason="unknown teammate"
        )
    )
    worker = _make_worker(tmp_path, control_plane, _ScriptedRuntime(handler))

    # Execute
    with caplog.at_level(logging.INFO, logger=_AGENT_WORKER_LOGGER):
        await worker._run_locked(DaemonWorkRequest(id=10, ticket_id=42), [])

    # Assert
    failure_records = [
        r
        for r in caplog.records
        if r.name == _AGENT_WORKER_LOGGER and "Turn failed" in r.getMessage()
    ]
    assert len(failure_records) == 1
    assert failure_records[0].levelno == logging.WARNING
    assert re.fullmatch(
        r"\[dev\]\[TM-42\] Turn failed \(kind=agent_error, strike=1, request=10, "
        r"duration=\d+\.\ds\): unknown teammate",
        failure_records[0].getMessage(),
    )
    assert "Turn finished" not in caplog.text


@pytest.mark.parametrize(
    ("fail_in_start_turn", "expected_ticket_label"),
    [(False, "TM-42"), (True, "42")],
)
async def test_agent_worker_should_log_unexpected_error_once_with_expected_ticket_label(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    fail_in_start_turn: bool,
    expected_ticket_label: str,
) -> None:
    # Setup
    done = asyncio.Event()
    request = DaemonWorkRequest(id=10, ticket_id=42)

    async def fail_turn(_request_id: int, _report: object) -> None:
        done.set()

    control_plane = AsyncMock()
    control_plane.list_requests = AsyncMock(return_value=[request])
    if fail_in_start_turn:
        control_plane.start_turn = AsyncMock(side_effect=RuntimeError("start crash"))
    else:
        control_plane.start_turn = AsyncMock(
            return_value=StartTurnResult(outcome=StartTurnOutcome.STARTED, turn=_turn())
        )
    control_plane.fail_turn = AsyncMock(side_effect=fail_turn)
    worker = _make_worker(tmp_path, control_plane, _raising_runtime(RuntimeError("crash")))

    # Execute
    with caplog.at_level(logging.INFO, logger=_AGENT_WORKER_LOGGER):
        await worker.start()
        await asyncio.wait_for(done.wait(), timeout=2.0)
        await worker.stop()

    # Assert
    failure_records = [
        r
        for r in caplog.records
        if r.name == _AGENT_WORKER_LOGGER and "Turn failed" in r.getMessage()
    ]
    assert len(failure_records) == 1
    assert failure_records[0].levelno == logging.ERROR
    assert re.match(
        rf"\[dev\]\[{re.escape(expected_ticket_label)}\] Turn failed "
        r"\(kind=unexpected, request=10, duration=\d+\.\ds\): RuntimeError: ",
        failure_records[0].getMessage(),
    )


async def test_agent_worker_should_log_turn_cancelled_when_stopped_mid_turn(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # Setup
    turn_running = asyncio.Event()

    async def handler(_query: AgentQuery) -> AsyncIterator[AgentActivity | AgentOutput]:
        turn_running.set()
        await asyncio.Future()
        if False:  # pragma: no cover
            yield AgentActivity("text", "")

    request = DaemonWorkRequest(id=10, ticket_id=42)
    control_plane = AsyncMock()
    control_plane.list_requests = AsyncMock(return_value=[request])
    control_plane.start_turn = AsyncMock(
        return_value=StartTurnResult(outcome=StartTurnOutcome.STARTED, turn=_turn())
    )
    control_plane.fail_turn = AsyncMock()
    worker = _make_worker(tmp_path, control_plane, _ScriptedRuntime(handler))

    # Execute
    with caplog.at_level(logging.INFO, logger=_AGENT_WORKER_LOGGER):
        await worker.start()
        await asyncio.wait_for(turn_running.wait(), timeout=2.0)
        await worker.stop()

    # Assert
    messages = _info_messages(caplog, _AGENT_WORKER_LOGGER)
    assert any(
        re.fullmatch(r"\[dev\]\[TM-42\] Turn cancelled \(duration=\d+\.\ds\)", m) for m in messages
    )
    assert not any("Turn finished" in m for m in messages)
    control_plane.fail_turn.assert_awaited_once()


async def test_agent_worker_should_log_turn_finished_not_cancelled_after_post_merge_shield_cancel(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # Setup
    complete_started = asyncio.Event()
    release_complete = asyncio.Event()

    async def handler(_query: AgentQuery) -> AsyncIterator[AgentActivity | AgentOutput]:
        yield _output(summary="merged")

    async def slow_complete(_request_id: int, _result: TurnResult) -> CompleteTurnResult:
        complete_started.set()
        await release_complete.wait()
        return CompleteTurnResult(outcome=CompleteTurnOutcome.APPLIED)

    request = DaemonWorkRequest(id=10, ticket_id=42)
    turn = _turn(
        status=TicketStatus.IN_REVIEW,
        contract=TurnContract(
            client_gates=(ClientGate.PR_GREEN,), client_actions=(ClientAction.MERGE_PR,)
        ),
    )
    control_plane = AsyncMock()
    control_plane.list_requests = AsyncMock(return_value=[request])
    control_plane.start_turn = AsyncMock(
        return_value=StartTurnResult(outcome=StartTurnOutcome.STARTED, turn=turn)
    )
    control_plane.get_ticket_pr_state = AsyncMock(
        return_value=TicketPrState(pr_url=_PR_URL, auto_merge_permitted=True)
    )
    control_plane.complete_turn = AsyncMock(side_effect=slow_complete)
    control_plane.fail_turn = AsyncMock()

    gateway = AsyncMock()
    gateway.fetch_pr = AsyncMock(
        return_value=PullRequestSnapshot(
            ref=_PR_REF,
            state="OPEN",
            title="feat: merge test",
            mergeable="MERGEABLE",
            head_oid="abc123",
            reviews=(),
            checks=(PrCheck(name="ci", status="COMPLETED", conclusion="SUCCESS"),),
        )
    )
    gateway.merge = AsyncMock()
    worker = _make_worker(tmp_path, control_plane, _ScriptedRuntime(handler), merge_gate=gateway)

    # Execute
    with caplog.at_level(logging.INFO, logger=_AGENT_WORKER_LOGGER):
        await worker.start()
        await asyncio.wait_for(complete_started.wait(), timeout=2.0)
        stop_task = asyncio.create_task(worker.stop())
        await asyncio.sleep(0)
        release_complete.set()
        await asyncio.wait_for(stop_task, timeout=2.0)

    # Assert
    messages = _info_messages(caplog, _AGENT_WORKER_LOGGER)
    assert any(
        re.fullmatch(r"\[dev\]\[TM-42\] Turn finished \(duration=\d+\.\ds\)", m) for m in messages
    )
    assert not any("Turn cancelled" in m for m in messages)
    control_plane.fail_turn.assert_not_awaited()
