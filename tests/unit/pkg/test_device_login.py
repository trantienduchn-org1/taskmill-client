import json
import logging
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from taskmill_client.pkg.device_login import (
    SLOW_DOWN_SECONDS,
    DeviceLogin,
    DeviceLoginEffects,
    DeviceLoginError,
    DeviceToken,
)

Answer = tuple[int, dict[str, Any]]

AUTHORIZATION = {
    "device_code": "dev-code",
    "user_code": "ABCD-2345",
    "verification_uri": "https://board.test/app/device",
    "verification_uri_complete": "https://board.test/app/device?code=ABCD-2345",
    "expires_in": 30,
    "interval": 5,
}
TOKEN = {"token": "tmf_secret", "expires_at": "2030-01-01T00:00:00.000+00:00", "username": "duc"}


class FakeBoard:
    """The board's device routes: `answers` are what successive polls get."""

    def __init__(self, *answers: Answer, authorization: dict[str, Any] | None = None) -> None:
        self.answers = list(answers)
        self.authorization = authorization if authorization is not None else AUTHORIZATION
        self.requests: list[tuple[str, dict[str, object]]] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        body: dict[str, object] = json.loads(request.content)
        self.requests.append((request.url.path, body))
        if request.url.path == "/api/auth/device":
            return httpx.Response(200, json=self.authorization)
        status, answer = self.answers.pop(0)
        return httpx.Response(status, json=answer)


class Recorder:
    def __init__(self) -> None:
        self.slept: list[float] = []
        self.said: list[str] = []
        self.opened: list[str] = []

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)

    def effects(self, open_url: Callable[[str], None] | None = None) -> DeviceLoginEffects:
        return DeviceLoginEffects(
            sleep=self.sleep, open_url=open_url or self.opened.append, say=self.said.append
        )


def pending() -> Answer:
    return 400, {"error": "authorization_pending"}


async def log_in(
    board: FakeBoard,
    recorder: Recorder,
    open_url: Callable[[str], None] | None = None,
    *,
    open_browser: bool = False,
    base_url: str = "https://board.test",
) -> DeviceToken:
    transport = httpx.MockTransport(board.handle)
    async with httpx.AsyncClient(transport=transport, base_url=base_url) as http:
        return await DeviceLogin(
            http, "front_agent", recorder.effects(open_url), open_browser=open_browser
        ).run()


async def test_login_should_show_the_code_without_opening_browser_by_default() -> None:
    # Setup
    board = FakeBoard(pending(), pending(), (200, TOKEN))
    recorder = Recorder()

    # Execute
    granted = await log_in(board, recorder)

    # Assert
    assert granted == DeviceToken("tmf_secret", TOKEN["expires_at"], "duc")
    assert board.requests[0] == ("/api/auth/device", {"scope": "front_agent"})
    assert recorder.slept == [5, 5, 5]
    assert any("ABCD-2345" in line for line in recorder.said)
    assert recorder.opened == []


async def test_login_should_open_browser_when_opted_in() -> None:
    board = FakeBoard((200, TOKEN))
    recorder = Recorder()

    await log_in(board, recorder, open_browser=True)

    assert recorder.opened == [AUTHORIZATION["verification_uri_complete"]]


async def test_login_should_go_on_when_the_browser_cannot_be_opened() -> None:
    def no_browser(_: str) -> None:
        raise RuntimeError("no display")

    granted = await log_in(FakeBoard((200, TOKEN)), Recorder(), no_browser, open_browser=True)

    assert granted.token == "tmf_secret"


async def test_login_should_poll_slower_after_slow_down() -> None:
    board = FakeBoard((400, {"error": "slow_down"}), (200, TOKEN))
    recorder = Recorder()

    await log_in(board, recorder)

    assert recorder.slept == [5, 5 + SLOW_DOWN_SECONDS]


async def test_login_should_stop_when_the_board_says_the_code_expired() -> None:
    with pytest.raises(DeviceLoginError, match="expired"):
        await log_in(FakeBoard((400, {"error": "expired_token"})), Recorder())


async def test_login_should_stop_after_the_lifetime_of_the_code() -> None:
    board = FakeBoard(*[pending()] * 10)
    recorder = Recorder()

    with pytest.raises(DeviceLoginError, match="expired"):
        await log_in(board, recorder)

    assert sum(recorder.slept) == AUTHORIZATION["expires_in"]


async def test_login_should_stop_on_any_other_refusal() -> None:
    with pytest.raises(DeviceLoginError, match="refused"):
        await log_in(FakeBoard((400, {"error": "invalid_grant"})), Recorder())


async def test_login_should_say_when_the_board_cannot_be_reached() -> None:
    def unreachable(_: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(unreachable), base_url="https://board.test"
    ) as http:
        with pytest.raises(DeviceLoginError, match="cannot reach"):
            await DeviceLogin(http, "front_agent", Recorder().effects()).run()


async def test_login_should_send_the_client_protocol_and_stop_with_the_upgrade_message_on_426() -> (
    None
):
    seen: list[str | None] = []

    def refuse(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("X-Taskmill-Client-Protocol"))
        error = {"supported_min": 4, "supported_max": 5}
        return httpx.Response(426, json={"error": error})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(refuse), base_url="https://board.test"
    ) as http:
        with pytest.raises(DeviceLoginError, match="versions 4 to 5. Upgrade taskmill client"):
            await DeviceLogin(http, "front_agent", Recorder().effects()).run()

    assert seen == ["3"]


@pytest.mark.parametrize(
    "unsafe_uri",
    [
        "file:///etc/passwd",
        "javascript:alert(1)",
        "ftp://board.test/app/device",
        "http://board.test/app/device?code=ABCD-2345",
        "",
        "https://board.test:99999/app/device",
    ],
)
async def test_login_should_skip_open_url_when_scheme_is_disallowed_or_invalid(
    unsafe_uri: str, caplog: pytest.LogCaptureFixture
) -> None:
    # Setup
    authorization = {**AUTHORIZATION, "verification_uri_complete": unsafe_uri}
    board = FakeBoard((200, TOKEN), authorization=authorization)
    recorder = Recorder()

    # Execute
    with caplog.at_level(logging.WARNING):
        granted = await log_in(board, recorder, open_browser=True)

    # Assert
    assert granted == DeviceToken("tmf_secret", TOKEN["expires_at"], "duc")
    assert recorder.opened == []
    assert any("Refusing to open" in record.message for record in caplog.records)
    assert any("Warning:" in line for line in recorder.said)


@pytest.mark.parametrize(
    "mismatched_uri",
    [
        "https://evil.example/app/device?code=ABCD-2345",
        "https://board.test:8443/app/device?code=ABCD-2345",
        "https://board.test.evil.example/app/device?code=ABCD-2345",
        "https://evil.example\\@board.test/app/device",
        "https://evil.example@board.test/app/device",
        "https://evil.example\n@board.test/app/device",
    ],
)
async def test_login_should_skip_open_url_when_origin_does_not_match(
    mismatched_uri: str, caplog: pytest.LogCaptureFixture
) -> None:
    # Setup
    authorization = {**AUTHORIZATION, "verification_uri_complete": mismatched_uri}
    board = FakeBoard((200, TOKEN), authorization=authorization)
    recorder = Recorder()

    # Execute
    with caplog.at_level(logging.WARNING):
        granted = await log_in(board, recorder, open_browser=True)

    # Assert
    assert granted == DeviceToken("tmf_secret", TOKEN["expires_at"], "duc")
    assert recorder.opened == []
    assert any("Refusing to open" in record.message for record in caplog.records)
    assert any("Warning:" in line for line in recorder.said)


async def test_login_should_skip_open_url_when_non_loopback_http_matches_base_url(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Setup
    uri = "http://board.test/app/device?code=ABCD-2345"
    authorization = {**AUTHORIZATION, "verification_uri_complete": uri}
    board = FakeBoard((200, TOKEN), authorization=authorization)
    recorder = Recorder()

    # Execute
    with caplog.at_level(logging.WARNING):
        granted = await log_in(board, recorder, open_browser=True, base_url="http://board.test")

    # Assert
    assert granted == DeviceToken("tmf_secret", TOKEN["expires_at"], "duc")
    assert recorder.opened == []
    assert any("Refusing to open" in record.message for record in caplog.records)
    assert any("Warning:" in line for line in recorder.said)


@pytest.mark.parametrize(
    ("base_url", "uri"),
    [
        ("https://board.test", "https://board.test:443/app/device?code=ABCD-2345"),
        ("http://localhost:8000", "http://localhost:8000/app/device?code=ABCD-2345"),
        ("http://127.0.0.1:8000", "http://127.0.0.1:8000/app/device?code=ABCD-2345"),
        ("http://[::1]:8000", "http://[::1]:8000/app/device?code=ABCD-2345"),
    ],
)
async def test_login_should_open_browser_when_origin_and_scheme_are_valid(
    base_url: str, uri: str
) -> None:
    # Setup
    authorization = {**AUTHORIZATION, "verification_uri_complete": uri}
    board = FakeBoard((200, TOKEN), authorization=authorization)
    recorder = Recorder()

    # Execute
    granted = await log_in(board, recorder, open_browser=True, base_url=base_url)

    # Assert
    assert granted == DeviceToken("tmf_secret", TOKEN["expires_at"], "duc")
    assert recorder.opened == [uri]
