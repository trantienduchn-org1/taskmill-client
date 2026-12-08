import time
from collections.abc import Iterator
from typing import Any

import httpx
import pytest

from taskmill_client.app.fa.api import (
    CliError,
    ConflictCliError,
    JsonObject,
    TaskmillApi,
    TransientCliError,
)
from taskmill_client.app.fa.credentials import FrontAgentCredentials
from taskmill_client.app.fa.main import (
    EXIT_OK,
    EXIT_RUN_CLOSED,
    EXIT_WAIT_ASKS,
    HEARTBEAT_LEASE_SECONDS,
    FrontAgentCli,
    build_fa_parser,
)


class ScriptedHeartbeatApi(TaskmillApi):
    """Serves scripted GET plan responses and records/simulates POST heartbeat calls."""

    def __init__(
        self,
        plans: list[JsonObject],
        heartbeat_outcomes: list[Exception | None] | None = None,
    ) -> None:
        super().__init__("http://unused.test", None)
        self._plans = list(plans)
        self._heartbeat_outcomes = list(heartbeat_outcomes or [])
        self.heartbeats: list[tuple[str, JsonObject | None]] = []

    def get(self, path: str) -> JsonObject:
        return self._plans.pop(0)

    def post(self, path: str, body: JsonObject | None = None) -> Any:
        self.heartbeats.append((path, body))
        if self._heartbeat_outcomes:
            outcome: Exception | None = self._heartbeat_outcomes.pop(0)
            if outcome is not None:
                raise outcome
        return {"ok": True}


def _plan(*, working: bool, asks: list[JsonObject] | None = None) -> JsonObject:
    return {
        "key": "TM-10",
        "title": "Unattended plan",
        "status": "in_progress",
        "working": working,
        "children": [],
        "asks": asks or [],
        "comments": [],
        "holder": None,
    }


def _fake_clock(times: list[float]) -> Iterator[float]:
    return iter(times)


def test_parser_should_accept_optional_run_id_on_plan_wait() -> None:
    # Setup
    parser = build_fa_parser()

    # Execute
    without_flag = parser.parse_args(["plan", "wait", "TM-10"])
    with_flag = parser.parse_args(["plan", "wait", "TM-10", "--run-id", "42"])

    # Assert
    assert without_flag.run_id is None
    assert with_flag.run_id == 42


def test_api_should_raise_conflict_cli_error_on_409() -> None:
    # Setup
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(409, json={"detail": "run already closed"})

    api = TaskmillApi("http://unused.test", "tok")
    api._http = httpx.Client(base_url="http://unused.test", transport=httpx.MockTransport(handler))

    # Execute & Assert
    with pytest.raises(ConflictCliError, match="409 run already closed"):
        api.post("/api/unattended/runs/42/heartbeat", {"lease_seconds": 600})


def test_plan_wait_should_heartbeat_every_60s_while_waiting_and_continue_on_200(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Setup
    clock = _fake_clock([0.0, 30.0, 60.0, 90.0, 120.0])
    monkeypatch.setattr(time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)
    api = ScriptedHeartbeatApi(
        [
            _plan(working=True),
            _plan(working=True),
            _plan(working=True),
            _plan(working=True),
            _plan(working=True),
            _plan(working=False),
        ]
    )
    cli = FrontAgentCli(api, FrontAgentCredentials(), as_json=False)

    # Execute
    code: int = cli.plan_wait("TM-10", 10.0, run_id=42)

    # Assert
    assert code == EXIT_OK
    assert api.heartbeats == [
        ("/api/unattended/runs/42/heartbeat", {"lease_seconds": HEARTBEAT_LEASE_SECONDS}),
        ("/api/unattended/runs/42/heartbeat", {"lease_seconds": HEARTBEAT_LEASE_SECONDS}),
        ("/api/unattended/runs/42/heartbeat", {"lease_seconds": HEARTBEAT_LEASE_SECONDS}),
        ("/api/unattended/runs/42/heartbeat", {"lease_seconds": HEARTBEAT_LEASE_SECONDS}),
    ]


def test_plan_wait_should_exit_11_immediately_on_409_conflict_heartbeat(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Setup
    clock = _fake_clock([0.0, 60.0])
    sleeps: list[float] = []
    monkeypatch.setattr(time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(time, "sleep", sleeps.append)
    api = ScriptedHeartbeatApi(
        [_plan(working=True), _plan(working=True), _plan(working=False)],
        heartbeat_outcomes=[None, ConflictCliError("POST .../heartbeat: 409 run closed")],
    )
    cli = FrontAgentCli(api, FrontAgentCredentials(), as_json=False)

    # Execute
    code: int = cli.plan_wait("TM-10", 10.0, run_id=99)
    err: str = capsys.readouterr().err

    # Assert
    assert code == EXIT_RUN_CLOSED == 11
    assert len(api.heartbeats) == 2
    assert sleeps == [10.0]
    assert "99" in err


def test_plan_wait_should_survive_transient_heartbeat_error_and_retry_next_poll(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Setup
    clock = _fake_clock([0.0, 10.0])
    monkeypatch.setattr(time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)
    api = ScriptedHeartbeatApi(
        [_plan(working=True), _plan(working=True), _plan(working=False)],
        heartbeat_outcomes=[TransientCliError("POST .../heartbeat: 503 unavailable"), None],
    )
    cli = FrontAgentCli(api, FrontAgentCredentials(), as_json=False)

    # Execute
    code: int = cli.plan_wait("TM-10", 10.0, run_id=7)
    err: str = capsys.readouterr().err

    # Assert
    assert code == EXIT_OK
    assert len(api.heartbeats) == 3
    assert "heartbeat warning" in err


def test_plan_wait_should_send_no_heartbeats_when_run_id_is_omitted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Setup
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)
    settled_api = ScriptedHeartbeatApi(
        [_plan(working=True), _plan(working=True), _plan(working=False)]
    )
    ask_api = ScriptedHeartbeatApi(
        [
            _plan(
                working=True,
                asks=[
                    {
                        "ticket_key": "TM-11",
                        "request_id": 5,
                        "from": "lead",
                        "question": "Ready?",
                        "kind": "question",
                    }
                ],
            )
        ]
    )

    # Execute
    settled_code: int = FrontAgentCli(
        settled_api, FrontAgentCredentials(), as_json=False
    ).plan_wait("TM-10", 10.0)
    ask_code: int = FrontAgentCli(ask_api, FrontAgentCredentials(), as_json=False).plan_wait(
        "TM-10", 10.0
    )

    # Assert
    assert settled_code == EXIT_OK
    assert ask_code == EXIT_WAIT_ASKS
    assert settled_api.heartbeats == []
    assert ask_api.heartbeats == []


def test_plan_wait_should_heartbeat_before_returning_settled_and_exit_0_on_200(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Setup
    api = ScriptedHeartbeatApi([_plan(working=False)])
    cli = FrontAgentCli(api, FrontAgentCredentials(), as_json=False)

    # Execute
    code: int = cli.plan_wait("TM-10", 10.0, run_id=42)
    out: str = capsys.readouterr().out

    # Assert
    assert code == EXIT_OK
    assert api.heartbeats == [
        ("/api/unattended/runs/42/heartbeat", {"lease_seconds": HEARTBEAT_LEASE_SECONDS})
    ]
    assert "TM-10" in out


def test_plan_wait_should_exit_11_without_printing_summary_when_pre_return_heartbeat_409_on_settled(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Setup
    api = ScriptedHeartbeatApi(
        [_plan(working=False)],
        heartbeat_outcomes=[ConflictCliError("POST .../heartbeat: 409 run closed")],
    )
    cli = FrontAgentCli(api, FrontAgentCredentials(), as_json=False)

    # Execute
    code: int = cli.plan_wait("TM-10", 10.0, run_id=42)
    captured = capsys.readouterr()

    # Assert
    assert code == EXIT_RUN_CLOSED == 11
    assert len(api.heartbeats) == 1
    assert captured.out == ""
    assert "42" in captured.err


def test_plan_wait_should_heartbeat_before_returning_asks_and_exit_10_on_200(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Setup
    api = ScriptedHeartbeatApi(
        [
            _plan(
                working=True,
                asks=[
                    {
                        "ticket_key": "TM-11",
                        "request_id": 5,
                        "from": "lead",
                        "question": "Ready?",
                        "kind": "question",
                    }
                ],
            )
        ]
    )
    cli = FrontAgentCli(api, FrontAgentCredentials(), as_json=False)

    # Execute
    code: int = cli.plan_wait("TM-10", 10.0, run_id=42)
    out: str = capsys.readouterr().out

    # Assert
    assert code == EXIT_WAIT_ASKS
    assert api.heartbeats == [
        ("/api/unattended/runs/42/heartbeat", {"lease_seconds": HEARTBEAT_LEASE_SECONDS})
    ]
    assert "Ready?" in out


def test_plan_wait_should_exit_11_without_printing_asks_when_pre_return_heartbeat_409_on_asks(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Setup
    api = ScriptedHeartbeatApi(
        [
            _plan(
                working=True,
                asks=[
                    {
                        "ticket_key": "TM-11",
                        "request_id": 5,
                        "from": "lead",
                        "question": "Ready?",
                        "kind": "question",
                    }
                ],
            )
        ],
        heartbeat_outcomes=[ConflictCliError("POST .../heartbeat: 409 run closed")],
    )
    cli = FrontAgentCli(api, FrontAgentCredentials(), as_json=False)

    # Execute
    code: int = cli.plan_wait("TM-10", 10.0, run_id=42)
    captured = capsys.readouterr()

    # Assert
    assert code == EXIT_RUN_CLOSED == 11
    assert len(api.heartbeats) == 1
    assert captured.out == ""
    assert "42" in captured.err


def test_plan_wait_should_warn_and_proceed_on_transient_error_during_pre_return_heartbeat(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Setup
    api = ScriptedHeartbeatApi(
        [_plan(working=False)],
        heartbeat_outcomes=[TransientCliError("POST .../heartbeat: 503 unavailable")],
    )
    cli = FrontAgentCli(api, FrontAgentCredentials(), as_json=False)

    # Execute
    code: int = cli.plan_wait("TM-10", 10.0, run_id=42)
    captured = capsys.readouterr()

    # Assert
    assert code == EXIT_OK
    assert len(api.heartbeats) == 1
    assert "TM-10" in captured.out
    assert "heartbeat warning" in captured.err


def test_plan_wait_should_propagate_non_conflict_cli_error_on_heartbeat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Setup
    clock = _fake_clock([0.0])
    monkeypatch.setattr(time, "monotonic", lambda: next(clock))
    api = ScriptedHeartbeatApi(
        [_plan(working=True)],
        heartbeat_outcomes=[CliError("POST .../heartbeat: 404 not found")],
    )
    cli = FrontAgentCli(api, FrontAgentCredentials(), as_json=False)

    # Execute & Assert
    with pytest.raises(CliError, match="404 not found"):
        cli.plan_wait("TM-10", 10.0, run_id=42)
