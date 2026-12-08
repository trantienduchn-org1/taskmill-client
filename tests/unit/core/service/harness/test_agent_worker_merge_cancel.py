import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

from taskmill_client.core.domain.actor import Actor, ActorKind, Role
from taskmill_client.core.domain.fleet import AgentProvider
from taskmill_client.core.domain.harness import (
    Agent,
    AgentActivity,
    AgentOutput,
    AgentQuery,
    AgentQueryStatus,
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
    PrCheck,
    PullRequestRef,
    PullRequestSnapshot,
)
from taskmill_client.core.service.harness.agent_worker import AgentWorker
from taskmill_client.core.service.harness.usage_pause import UsagePause

PR_URL = "https://github.com/org/repo/pull/12"
PR_REF = PullRequestRef(owner="org", repo="repo", number=12, url=PR_URL)


class _CompletedRuntime:
    async def query(self, _query: AgentQuery) -> AsyncIterator[AgentActivity | AgentOutput]:
        yield AgentOutput(
            session_id="sess-1",
            total_cost=0.1,
            status=AgentQueryStatus.COMPLETED,
            summary="merged",
            activities=[],
        )


def _make_worker(
    tmp_path: Path,
    complete_turn: AsyncMock,
) -> tuple[AgentWorker, AsyncMock, AsyncMock]:
    request = DaemonWorkRequest(id=10, ticket_id=42)
    turn = TurnBundle(
        request_id=10,
        ticket_id=42,
        ticket_key="TH-69",
        ticket_status=TicketStatus.IN_REVIEW,
        prompt="verify and merge",
        allowed_outputs=[AgentQueryStatus.COMPLETED],
        session_id="sess-1",
        turn_time_limit_min=5,
        contract=TurnContract(
            client_gates=(ClientGate.PR_GREEN,),
            client_actions=(ClientAction.MERGE_PR,),
        ),
    )

    control_plane = AsyncMock()
    control_plane.list_requests = AsyncMock(return_value=[request])
    control_plane.start_turn = AsyncMock(
        return_value=StartTurnResult(outcome=StartTurnOutcome.STARTED, turn=turn)
    )
    control_plane.get_ticket_pr_state = AsyncMock(
        return_value=TicketPrState(pr_url=PR_URL, auto_merge_permitted=True)
    )
    control_plane.complete_turn = complete_turn
    control_plane.fail_turn = AsyncMock()

    gateway = AsyncMock()
    gateway.fetch_pr = AsyncMock(
        return_value=PullRequestSnapshot(
            ref=PR_REF,
            state="OPEN",
            title="fix: merge cancel",
            mergeable="MERGEABLE",
            head_oid="abc123",
            reviews=(),
            checks=(PrCheck(name="ci", status="COMPLETED", conclusion="SUCCESS"),),
        )
    )
    gateway.merge = AsyncMock()

    agent = Agent(
        actor=Actor(
            id=1, username="lead", display_name="Lead", kind=ActorKind.AGENT, role="squad_lead"
        ),
        role=Role.SQUAD_LEAD,
        cwd=tmp_path,
        provider=AgentProvider.CLAUDE,
        model="claude-sonnet-4-6",
    )
    environment = MagicMock()
    environment.personal_mode = False
    environment.for_turn = AsyncMock(return_value=agent)
    environment.board_token = AsyncMock(return_value="tok")
    environment.env_for_role = AsyncMock(return_value={"GH_TOKEN": "tok"})
    environment.logins = AsyncMock(return_value=[])
    environment.require_skills = MagicMock()

    worker = AgentWorker(
        agent=agent,
        control_plane=control_plane,
        runtime=_CompletedRuntime(),
        environment=environment,
        usage_pause=UsagePause(),
        opening_prompt="hello",
        merge_gate=gateway,
    )
    return worker, control_plane, gateway


async def test_stop_should_finish_post_merge_complete_turn_without_fail_turn_interrupted(
    tmp_path: Path,
) -> None:
    # Setup
    complete_started = asyncio.Event()
    release_complete = asyncio.Event()
    complete_finished = False

    async def slow_complete(_request_id: int, _result: TurnResult) -> CompleteTurnResult:
        nonlocal complete_finished
        complete_started.set()
        await release_complete.wait()
        complete_finished = True
        return CompleteTurnResult(outcome=CompleteTurnOutcome.APPLIED)

    worker, control_plane, gateway = _make_worker(tmp_path, AsyncMock(side_effect=slow_complete))

    # Execute
    await worker.start()
    await asyncio.wait_for(complete_started.wait(), timeout=2.0)
    stop_task = asyncio.create_task(worker.stop())
    await asyncio.sleep(0)
    assert not stop_task.done()
    release_complete.set()
    await asyncio.wait_for(stop_task, timeout=2.0)

    # Assert
    assert complete_finished is True
    gateway.merge.assert_awaited_once()
    control_plane.complete_turn.assert_awaited_once()
    control_plane.fail_turn.assert_not_awaited()


async def test_stop_should_report_interrupted_when_post_merge_complete_turn_fails(
    tmp_path: Path,
) -> None:
    # Setup
    complete_started = asyncio.Event()
    release_complete = asyncio.Event()

    async def slow_failing_complete(_request_id: int, _result: TurnResult) -> CompleteTurnResult:
        complete_started.set()
        await release_complete.wait()
        raise RuntimeError("boom")

    worker, control_plane, gateway = _make_worker(
        tmp_path, AsyncMock(side_effect=slow_failing_complete)
    )

    # Execute
    await worker.start()
    await asyncio.wait_for(complete_started.wait(), timeout=2.0)
    stop_task = asyncio.create_task(worker.stop())
    await asyncio.sleep(0)
    assert not stop_task.done()
    release_complete.set()
    await asyncio.wait_for(stop_task, timeout=2.0)

    # Assert
    gateway.merge.assert_awaited_once()
    control_plane.complete_turn.assert_awaited_once()
    control_plane.fail_turn.assert_awaited_once()
    fail_call = control_plane.fail_turn.await_args
    assert fail_call is not None
    failed_request_id, report = fail_call.args
    assert failed_request_id == 10
    assert report.kind is TurnFailure.INTERRUPTED
