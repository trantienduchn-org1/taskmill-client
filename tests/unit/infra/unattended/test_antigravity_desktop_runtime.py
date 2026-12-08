import json

import httpx
import pytest

from taskmill_client.infra.unattended.antigravity_desktop_runtime import (
    AntigravityDesktopRuntime,
)


def test_is_running_handles_running_idle_404_and_wrapped_payload() -> None:
    responses: list[httpx.Response] = [
        httpx.Response(200, json={"id": "c1", "state": {"runState": "RUN_STATE_RUNNING"}}),
        httpx.Response(200, json={"id": "c2", "state": {"runState": "RUN_STATE_IDLE"}}),
        httpx.Response(404, json={"code": "not_found"}),
        httpx.Response(
            200, json={"conversation": {"id": "c4", "state": {"runState": "RUN_STATE_RUNNING"}}}
        ),
    ]
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return responses.pop(0)

    client = httpx.Client(base_url="http://127.0.0.1:1234", transport=httpx.MockTransport(handle))
    runtime = AntigravityDesktopRuntime(project_id="proj-1", client=client)

    assert runtime.is_running("c1") is True
    assert runtime.is_running("c2") is False
    assert runtime.is_running("c3") is False
    assert runtime.is_running("c4") is True
    assert requests[0].url.path == "/product.v1.ConversationService/GetConversation"
    assert json.loads(requests[0].content) == {"conversationId": "c1"}


def test_start_session_sends_expected_payload_and_returns_conversation_id() -> None:
    captured: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json={"conversation": {"id": "conv-abc"}})

    client = httpx.Client(base_url="http://127.0.0.1:1234", transport=httpx.MockTransport(handle))
    runtime = AntigravityDesktopRuntime(
        project_id="proj-1",
        model="gemini-4-neon-medium",
        client=client,
    )

    session_id = runtime.start_session("Do the work", title="Unattended: Fix bug")

    assert session_id == "conv-abc"
    assert captured[0].url.path == "/product.v1.ConversationService/CreateConversation"
    assert json.loads(captured[0].content) == {
        "projectId": "proj-1",
        "title": "Unattended: Fix bug",
        "model": "gemini-4-neon-medium",
        "tags": ["unattended"],
        "prompt": [{"text": "Do the work"}],
    }


def test_start_session_falls_back_to_env_project_id(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json={"conversation": {"id": "conv-env"}})

    monkeypatch.setenv("ANTIGRAVITY_PROJECT_ID", "proj-from-env")
    client = httpx.Client(base_url="http://127.0.0.1:1234", transport=httpx.MockTransport(handle))
    runtime = AntigravityDesktopRuntime(project_id=None, client=client)

    assert runtime.start_session("Prompt", title="Title") == "conv-env"
    assert json.loads(captured[0].content)["projectId"] == "proj-from-env"


def test_init_fails_loudly_before_tick_when_project_id_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ANTIGRAVITY_PROJECT_ID", raising=False)
    called: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        called.append(request)
        return httpx.Response(200, json={"conversation": {"id": "conv-never"}})

    client = httpx.Client(base_url="http://127.0.0.1:1234", transport=httpx.MockTransport(handle))
    with pytest.raises(RuntimeError, match="ANTIGRAVITY_PROJECT_ID"):
        AntigravityDesktopRuntime(project_id=None, client=client)
    assert called == []


def test_default_client_requires_ls_address_and_csrf_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ANTIGRAVITY_LS_ADDRESS", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_CSRF_TOKEN", raising=False)

    with pytest.raises(RuntimeError, match="ANTIGRAVITY_LS_ADDRESS"):
        AntigravityDesktopRuntime(project_id="proj-1")

    monkeypatch.setenv("ANTIGRAVITY_LS_ADDRESS", "127.0.0.1:9999")
    with pytest.raises(RuntimeError, match="ANTIGRAVITY_CSRF_TOKEN"):
        AntigravityDesktopRuntime(project_id="proj-1")


def test_default_client_sets_connect_and_csrf_headers() -> None:
    runtime = AntigravityDesktopRuntime(
        ls_address="127.0.0.1:9999", csrf_token="test-csrf", project_id="proj-1"
    )
    try:
        headers = runtime._http.headers
        assert headers["content-type"] == "application/json"
        assert headers["connect-protocol-version"] == "1"
        assert headers["x-antigravity-csrf-token"] == "test-csrf"
    finally:
        runtime.close()


def test_archive_session_sends_update_conversation_and_ignores_404() -> None:
    responses: list[httpx.Response] = [
        httpx.Response(200, json={"conversation": {"id": "c1", "annotations": {"archived": True}}}),
        httpx.Response(404, json={"code": "not_found"}),
    ]
    captured: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return responses.pop(0)

    client = httpx.Client(base_url="http://127.0.0.1:1234", transport=httpx.MockTransport(handle))
    runtime = AntigravityDesktopRuntime(project_id="proj-1", client=client)

    runtime.archive_session("c1")
    runtime.archive_session("c-missing")

    assert captured[0].url.path == "/product.v1.ConversationService/UpdateConversation"
    assert json.loads(captured[0].content) == {
        "conversationId": "c1",
        "annotations": {"archived": True},
    }
    assert json.loads(captured[1].content) == {
        "conversationId": "c-missing",
        "annotations": {"archived": True},
    }


def test_archive_session_raises_on_server_error() -> None:
    def handle(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"code": "internal"})

    client = httpx.Client(base_url="http://127.0.0.1:1234", transport=httpx.MockTransport(handle))
    runtime = AntigravityDesktopRuntime(project_id="proj-1", client=client)

    with pytest.raises(RuntimeError, match="HTTP 500"):
        runtime.archive_session("c1")
