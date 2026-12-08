import json

import pytest

from taskmill_client.app.fa.api import JsonObject, TaskmillApi
from taskmill_client.app.fa.credentials import FrontAgentCredentials
from taskmill_client.app.fa.main import EXIT_OK, EXIT_WAIT_ASKS, FrontAgentCli


class ScriptedApi(TaskmillApi):
    """Answers each read of the plan with the next one of its script."""

    def __init__(self, plans: list[JsonObject]) -> None:
        super().__init__("http://unused.test", None)
        self._plans = plans

    def get(self, path: str) -> JsonObject:
        return self._plans.pop(0)


def _child(
    key: str,
    *,
    status: str = "in_progress",
    work_type: str = "task",
    outside_blockers: list[str] | None = None,
) -> JsonObject:
    blockers: list[str] = outside_blockers or []
    return {
        "key": key,
        "title": f"Ticket {key}",
        "status": status,
        "work_type": work_type,
        "story_points": 1.0,
        "blocked_by": blockers,
        "outside_blockers": [{"key": b, "status": "todo"} for b in blockers],
    }


def _plan_payload(*, children: list[JsonObject]) -> JsonObject:
    return {
        "key": "THE-4",
        "title": "Plan",
        "status": "in_progress",
        "working": False,
        "children": children,
        "asks": [],
        "comments": [],
        "holder": None,
    }


def _wait(plans: list[JsonObject], *, as_json: bool = False) -> int:
    cli = FrontAgentCli(ScriptedApi(plans), FrontAgentCredentials(), as_json=as_json)
    return cli.plan_wait("THE-4", 0)


def test_plan_wait_should_exit_10_when_released_child_is_blocked_by_hs_ticket(
    capsys: pytest.CaptureFixture[str],
) -> None:
    payload: JsonObject = _plan_payload(children=[_child("THE-6", outside_blockers=["HS-7"])])

    code: int = _wait([payload])
    captured = capsys.readouterr()

    assert code == EXIT_WAIT_ASKS
    assert captured.out.strip() == "THE-6 blocked by HS-7"
    assert "waiting; outside the plan:" not in captured.err


def test_plan_wait_should_print_json_on_exit_10_when_blocked_by_hs_ticket(
    capsys: pytest.CaptureFixture[str],
) -> None:
    payload: JsonObject = _plan_payload(children=[_child("THE-6", outside_blockers=["HS-7"])])

    code: int = _wait([payload], as_json=True)
    out: str = capsys.readouterr().out

    assert code == EXIT_WAIT_ASKS
    assert json.loads(out)["key"] == "THE-4"


def test_plan_wait_should_keep_waiting_when_outside_blocker_is_not_hs_prefix(
    capsys: pytest.CaptureFixture[str],
) -> None:
    blocked_payload: JsonObject = _plan_payload(
        children=[_child("THE-6", outside_blockers=["EXT-1", "HSA-2"])]
    )
    settled_payload: JsonObject = _plan_payload(children=[_child("THE-6", status="done")])

    code: int = _wait([blocked_payload, settled_payload])
    captured = capsys.readouterr()

    assert code == EXIT_OK
    assert "THE-6 blocked by EXT-1, HSA-2" in captured.err


def test_plan_wait_should_not_exit_10_when_hs_blocker_is_on_backlog_or_planning_child() -> None:
    payload: JsonObject = _plan_payload(
        children=[
            _child("THE-5", status="in_review", work_type="planning", outside_blockers=["HS-7"]),
            _child("THE-6", status="backlog", work_type="task", outside_blockers=["HS-8"]),
        ]
    )

    code: int = _wait([payload])

    assert code == EXIT_OK
