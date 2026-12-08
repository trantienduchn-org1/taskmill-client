import json

import pytest

from taskmill_client.app.fa.api import JsonObject, TaskmillApi
from taskmill_client.app.fa.credentials import FrontAgentCredentials
from taskmill_client.app.fa.main import EXIT_OK, FrontAgentCli, build_fa_parser

SQUAD_LEAD: JsonObject = {"username": "lead", "role": "squad_lead", "off": False}


class ScriptedApi(TaskmillApi):
    def __init__(self, plans: list[JsonObject]) -> None:
        super().__init__("http://unused.test", None)
        self._plans = plans

    def get(self, path: str) -> JsonObject:
        return self._plans.pop(0)


def _comment(seq: int, author: str, body: str) -> JsonObject:
    return {"seq": seq, "author": author, "role": "squad_lead", "body": body, "created_at": "2026"}


def _poll(holder: JsonObject | None, comments: list[JsonObject]) -> JsonObject:
    return {
        "key": "TST-2",
        "title": "Orders",
        "status": "in_progress",
        "working": holder is not None,
        "children": [],
        "asks": [],
        "comments": comments,
        "holder": holder,
    }


def _wait(plans: list[JsonObject], *, since_seq: int | None = None, as_json: bool = False) -> int:
    cli = FrontAgentCli(ScriptedApi(plans), FrontAgentCredentials(), as_json=as_json)
    return cli.plan_wait("TST-2", 0, since_seq=since_seq)


def test_plan_wait_default_should_print_all_comments_even_after_waiting(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Setup: mimics re-running plan wait after an exit-10 ask when comments already existed
    existing: list[JsonObject] = [
        _comment(1, "lead", "round 1"),
        _comment(2, "critic", "CRITIQUE: 3 blockers"),
    ]

    # Execute
    code: int = _wait([_poll(SQUAD_LEAD, existing), _poll(None, existing)])

    # Assert
    assert code == EXIT_OK
    out: str = capsys.readouterr().out
    assert "\nComments:\n" in out
    assert "#1 lead (squad_lead) 2026" in out
    assert "#2 critic (squad_lead) 2026" in out
    assert "  CRITIQUE: 3 blockers" in out


def test_plan_wait_since_should_print_only_newer_comments_in_seq_order(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Setup: intentionally unsorted comments from the server
    comments: list[JsonObject] = [
        _comment(4, "critic", "critique 2"),
        _comment(1, "lead", "round 1"),
        _comment(3, "lead", "round 2"),
        _comment(2, "critic", "critique 1"),
    ]

    # Execute
    code: int = _wait([_poll(None, comments)], since_seq=2)

    # Assert
    assert code == EXIT_OK
    out: str = capsys.readouterr().out
    assert "Comments (since #2):" in out
    assert "#1 " not in out
    assert "#2 " not in out
    assert out.index("#3 ") < out.index("#4 ")


def test_plan_wait_since_should_note_latest_seq_when_no_newer_comments_exist(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Setup: unsorted to verify latest uses max(seq), not raw list tail
    comments: list[JsonObject] = [
        _comment(5, "critic", "critique 2"),
        _comment(2, "lead", "round 1"),
    ]

    # Execute
    code: int = _wait([_poll(SQUAD_LEAD, comments), _poll(None, comments)], since_seq=5)

    # Assert
    assert code == EXIT_OK
    out: str = capsys.readouterr().out
    assert "Comments: (no new comments; latest #5)" in out
    assert "#2 " not in out


def test_plan_wait_json_mode_should_keep_full_server_payload(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Setup
    comments: list[JsonObject] = [_comment(1, "lead", "c1"), _comment(2, "lead", "c2")]

    # Execute
    code: int = _wait([_poll(None, comments)], since_seq=2, as_json=True)

    # Assert
    assert code == EXIT_OK
    payload = json.loads(capsys.readouterr().out)
    assert len(payload["comments"]) == 2


def test_parser_should_accept_since_on_plan_wait() -> None:
    # Execute
    default_args = build_fa_parser().parse_args(["plan", "wait", "TH-43"])
    since_args = build_fa_parser().parse_args(["plan", "wait", "TH-43", "--since", "18"])

    # Assert
    assert default_args.since is None
    assert since_args.since == 18
