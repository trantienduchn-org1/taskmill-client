import pytest

from taskmill_client.app.fa.api import JsonObject, TaskmillApi
from taskmill_client.app.fa.credentials import FrontAgentCredentials
from taskmill_client.app.fa.main import EXIT_OK, FrontAgentCli

SQUAD_LEAD: JsonObject = {"username": "lead", "role": "squad_lead", "off": False}
CRITIC: JsonObject = {"username": "critic1", "role": "plan_critic", "off": False}


class ScriptedApi(TaskmillApi):
    """Answers each read of the plan with the next one of its script."""

    def __init__(self, plans: list[JsonObject]) -> None:
        super().__init__("http://unused.test", None)
        self._plans = plans

    def get(self, path: str) -> JsonObject:
        return self._plans.pop(0)


def _poll(holder: JsonObject | None) -> JsonObject:
    return {
        "key": "TST-2",
        "title": "Orders",
        "status": "todo",
        "working": holder is not None,
        "children": [],
        "asks": [],
        "comments": [],
        "holder": holder,
    }


def _wait(plans: list[JsonObject]) -> int:
    cli = FrontAgentCli(ScriptedApi(plans), FrontAgentCredentials(), as_json=False)
    return cli.plan_wait("TST-2", 0)


def test_plan_wait_should_note_each_change_of_holder_on_stderr(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Setup
    critic_off: JsonObject = {**CRITIC, "off": True}
    polls: list[JsonObject] = [
        _poll(SQUAD_LEAD),
        _poll(SQUAD_LEAD),
        _poll(CRITIC),
        _poll(critic_off),
        _poll(None),
    ]

    # Execute
    code: int = _wait(polls)

    # Assert
    assert code == EXIT_OK
    assert capsys.readouterr().err.splitlines() == [
        "now with lead (squad_lead)",
        "now with critic1 (plan_critic)",
        "now with critic1 (plan_critic) [off]",
        "no one holds the plan",
    ]


def test_plan_wait_should_note_nothing_when_nobody_holds_the_plan_at_the_first_poll(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Execute
    code: int = _wait([_poll(None)])

    # Assert
    assert code == EXIT_OK
    assert capsys.readouterr().err == ""
