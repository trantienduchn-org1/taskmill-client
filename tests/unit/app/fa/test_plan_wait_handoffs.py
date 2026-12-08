import pytest

from taskmill_client.app.fa.api import JsonObject, TaskmillApi
from taskmill_client.app.fa.credentials import FrontAgentCredentials
from taskmill_client.app.fa.main import EXIT_OK, EXIT_WAIT_ASKS, FrontAgentCli
from taskmill_client.app.fa.plan_text import Plan, is_settled, waiting_outside


class ScriptedApi(TaskmillApi):
    """Answers each read of the plan with the next one of its script."""

    def __init__(self, plans: list[JsonObject]) -> None:
        super().__init__("http://unused.test", None)
        self._plans = plans

    def get(self, path: str) -> JsonObject:
        return self._plans.pop(0)


def _plan_payload(
    *,
    working: bool = False,
    children: list[JsonObject] | None = None,
    asks: list[JsonObject] | None = None,
) -> JsonObject:
    return {
        "key": "THE-1",
        "title": "Plan",
        "status": "in_progress",
        "working": working,
        "children": children or [],
        "asks": asks or [],
        "comments": [],
        "holder": None,
    }


def _wait(plans: list[JsonObject]) -> int:
    cli = FrontAgentCli(ScriptedApi(plans), FrontAgentCredentials(), as_json=False)
    return cli.plan_wait("THE-1", 0)


def test_plan_wait_should_exit_10_on_planning_review_handoff_without_ask_answer_hint(
    capsys: pytest.CaptureFixture[str],
) -> None:
    payload = _plan_payload(
        children=[
            {
                "key": "THE-2",
                "title": "Plan: Test",
                "status": "in_review",
                "work_type": "planning",
                "story_points": None,
                "blocked_by": [],
                "outside_blockers": [],
            },
            {
                "key": "THE-3",
                "title": "Deliverable",
                "status": "backlog",
                "work_type": "task",
                "story_points": 1.0,
                "blocked_by": [],
                "outside_blockers": [],
            },
        ],
        asks=[
            {
                "ticket_key": "THE-2",
                "ticket_id": 2,
                "request_id": 272,
                "from": "harness",
                "question": "Plan draft ready for review: drafted THE-3",
                "answerable": False,
            }
        ],
    )

    code: int = _wait([payload])
    out: str = capsys.readouterr().out

    assert code == EXIT_WAIT_ASKS
    assert out.strip() == "HANDOFF THE-2 from harness: Plan draft ready for review: drafted THE-3"
    assert "ask answer" not in out


def test_plan_wait_should_format_answerable_question_and_handoff_distinctly(
    capsys: pytest.CaptureFixture[str],
) -> None:
    payload = _plan_payload(
        asks=[
            {
                "ticket_key": "THE-3",
                "ticket_id": 3,
                "request_id": 10,
                "from": "dev1",
                "question": "Which region?",
                "answerable": True,
            },
            {
                "ticket_key": "THE-4",
                "ticket_id": 4,
                "request_id": 11,
                "from": "harness",
                "question": "Ready for merge approval: PR #9",
                "answerable": False,
            },
        ],
    )

    code: int = _wait([payload])
    lines: list[str] = capsys.readouterr().out.splitlines()

    assert code == EXIT_WAIT_ASKS
    assert lines == [
        "ASK THE-3 from dev1: Which region?",
        "  answer with: taskmill-fa ask answer THE-3 10 --text ...",
        "HANDOFF THE-4 from harness: Ready for merge approval: PR #9",
    ]


def test_plan_wait_should_default_missing_answerable_field_to_true(
    capsys: pytest.CaptureFixture[str],
) -> None:
    payload = _plan_payload(
        asks=[
            {
                "ticket_key": "THE-3",
                "ticket_id": 3,
                "request_id": 10,
                "from": "lead",
                "question": "Legacy server ask?",
            }
        ],
    )

    code: int = _wait([payload])
    out: str = capsys.readouterr().out

    assert code == EXIT_WAIT_ASKS
    assert "ASK THE-3 from lead: Legacy server ask?" in out
    assert "taskmill-fa ask answer THE-3 10 --text ..." in out


def test_is_settled_and_waiting_outside_should_ignore_planning_children() -> None:
    plan: Plan = Plan.from_json(
        _plan_payload(
            working=False,
            children=[
                {
                    "key": "THE-2",
                    "title": "Plan: Test",
                    "status": "in_review",
                    "work_type": "planning",
                    "story_points": None,
                    "blocked_by": [],
                    "outside_blockers": [{"key": "EXT-1", "status": "todo"}],
                },
                {
                    "key": "THE-3",
                    "title": "Deliverable",
                    "status": "backlog",
                    "work_type": "task",
                    "story_points": 1.0,
                    "blocked_by": [],
                    "outside_blockers": [],
                },
            ],
        )
    )

    assert is_settled(plan) is True
    assert waiting_outside(plan) == []
    assert (
        _wait(
            [
                _plan_payload(
                    working=False,
                    children=[
                        {
                            "key": "THE-2",
                            "title": "Plan: Test",
                            "status": "in_review",
                            "work_type": "planning",
                            "story_points": None,
                            "blocked_by": [],
                            "outside_blockers": [],
                        }
                    ],
                )
            ]
        )
        == EXIT_OK
    )
