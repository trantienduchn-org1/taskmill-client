import pytest

from taskmill_client.app.fa.api import JsonObject
from taskmill_client.app.fa.plan_text import Plan, PlanAsk, format_ask, format_summary


def _plan(**fields: object) -> Plan:
    plan: JsonObject = {
        "key": "TST-2",
        "title": "Orders",
        "status": "todo",
        "working": False,
        "children": [],
        "asks": [],
        "comments": [],
        "holder": None,
    }
    plan.update(fields)
    return Plan.from_json(plan)


def _comment(seq: int, author: str, role: str | None, body: str) -> JsonObject:
    return {"seq": seq, "author": author, "role": role, "body": body, "created_at": "2026-11-13"}


def test_summary_should_name_the_holder_in_the_header() -> None:
    # Setup
    holder: JsonObject = {"username": "critic1", "role": "plan_critic", "off": False}

    # Execute
    text: str = format_summary(_plan(working=True, holder=holder))

    # Assert
    assert text.splitlines()[0] == "TST-2  Orders  [todo]  working: critic1 (plan_critic)"


def test_summary_should_mark_a_holder_that_is_off() -> None:
    # Setup
    holder: JsonObject = {"username": "critic1", "role": "plan_critic", "off": True}

    # Execute
    text: str = format_summary(_plan(working=True, holder=holder))

    # Assert
    assert text.splitlines()[0].endswith("working: critic1 (plan_critic) [off]")


def test_summary_should_say_idle_when_nobody_holds_the_plan() -> None:
    # Execute
    text: str = format_summary(_plan())

    # Assert
    assert text.splitlines()[0] == "TST-2  Orders  [todo]  idle"


def test_summary_should_list_the_comments_after_the_asks_with_the_body_indented() -> None:
    # Setup
    ask: JsonObject = {"ticket_key": "TST-2", "request_id": 7, "from": "lead", "question": "Q?"}
    comments: list[JsonObject] = [
        _comment(1, "duc", "master", "Revise: split the UI"),
        _comment(2, "critic1", "plan_critic", "1. TST-3\n2. TST-4"),
    ]

    # Execute
    lines: list[str] = format_summary(_plan(asks=[ask], comments=comments)).splitlines()

    # Assert
    assert (
        lines[lines.index("Comments:") - 1]
        == "  answer with: taskmill-fa ask answer TST-2 7 --text ..."
    )
    assert lines[lines.index("Comments:") + 1 :] == [
        "#1 duc (master) 2026-11-13",
        "  Revise: split the UI",
        "#2 critic1 (plan_critic) 2026-11-13",
        "  1. TST-3",
        "  2. TST-4",
    ]


def test_summary_should_leave_out_the_comments_section_when_there_are_none() -> None:
    # Execute
    text: str = format_summary(_plan())

    # Assert
    assert "Comments:" not in text


def test_summary_should_name_a_comment_author_without_a_role() -> None:
    # Execute
    text: str = format_summary(_plan(comments=[_comment(1, "ghost", None, "hi")]))

    # Assert
    assert text.splitlines()[-2:] == ["#1 ghost 2026-11-13", "  hi"]


@pytest.mark.parametrize(
    ("kind", "answerable", "expected_first_line"),
    [
        ("question", True, "ASK [question] TST-3 from dev1: Which region?"),
        ("plan_review", False, "HANDOFF [plan_review] TST-3 from dev1: Which region?"),
        ("merge_approval", False, "HANDOFF [merge_approval] TST-3 from dev1: Which region?"),
        ("escalation", True, "ASK [escalation] TST-3 from dev1: Which region?"),
    ],
)
def test_format_ask_should_display_kind_while_preserving_ask_and_handoff_format(
    kind: str,
    answerable: bool,
    expected_first_line: str,
) -> None:
    # Setup
    ask: PlanAsk = PlanAsk.from_json(
        {
            "ticket_key": "TST-3",
            "request_id": 19,
            "from": "dev1",
            "question": "Which region?",
            "answerable": answerable,
            "kind": kind,
        }
    )

    # Execute
    lines: list[str] = format_ask(ask).splitlines()

    # Assert
    assert lines[0] == expected_first_line
    if answerable:
        assert lines[1:] == ["  answer with: taskmill-fa ask answer TST-3 19 --text ..."]
    else:
        assert lines[1:] == []


def test_format_ask_should_omit_kind_tag_when_absent_on_older_servers() -> None:
    # Setup
    ask: PlanAsk = PlanAsk.from_json(
        {
            "ticket_key": "TST-3",
            "request_id": 19,
            "from": "lead",
            "question": "Legacy ask?",
        }
    )

    # Execute
    lines: list[str] = format_ask(ask).splitlines()

    # Assert
    assert ask.kind is None
    assert lines == [
        "ASK TST-3 from lead: Legacy ask?",
        "  answer with: taskmill-fa ask answer TST-3 19 --text ...",
    ]
