import json
import logging
from typing import Any

import httpx
import pytest

from taskmill_client.core.domain.actor import Role
from taskmill_client.core.domain.fleet import AgentProvider, AgentStatus
from taskmill_client.core.domain.harness import ManagerEvent, ManagerEventKind
from taskmill_client.infra.harness.http_manager_control_plane import HttpManagerControlPlane


def _raw_agent(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "actor_id": 1,
        "username": "dev-1",
        "role": "dev",
        "provider": "claude",
        "model": "claude-sonnet-4-6",
        "permission_mode": "default",
        "effort": "medium",
        "allowed_tools": [],
        "disallowed_tools": [],
        "status": "idle",
        "archived_at": None,
        "has_keys": True,
        "active_key_fingerprints": [],
        "agents_md": "",
        "opening_prompt": "",
    }
    base.update(overrides)
    return base


async def test_get_agents_skips_manifest_with_unknown_enum_value(
    caplog: pytest.LogCaptureFixture,
) -> None:
    payload = {
        "agents": [
            _raw_agent(actor_id=1, username="dev-1", role="dev"),
            _raw_agent(actor_id=2, username="future-1", role="future_role"),
            _raw_agent(actor_id=3, username="archived-1", provider="future_provider"),
        ]
    }

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/agent-manager/agents"
        return httpx.Response(200, json=payload)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        cp = HttpManagerControlPlane("http://test", "tok", client=client)
        with caplog.at_level(logging.WARNING):
            manifests = await cp.get_agents()

    assert len(manifests) == 1
    assert manifests[0].username == "dev-1"
    assert manifests[0].role is Role.DEV
    assert manifests[0].provider is AgentProvider.CLAUDE
    assert manifests[0].status is AgentStatus.IDLE
    assert "Skipping agent manifest 'future-1' (2)" in caplog.text
    assert "Skipping agent manifest 'archived-1' (3)" in caplog.text


async def test_get_agents_should_skip_unsafe_or_non_string_usernames_with_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Setup
    unsafe_usernames: list[object] = [
        "",
        ".",
        "..",
        "../escape",
        "a/b",
        "a\\b",
        "../bad\nuser",
        None,
        123,
    ]
    payload = {
        "agents": [
            _raw_agent(actor_id=1, username="dev-1"),
            *[
                _raw_agent(actor_id=idx, username=bad_username)
                for idx, bad_username in enumerate(unsafe_usernames, start=2)
            ],
        ]
    }

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/agent-manager/agents"
        return httpx.Response(200, json=payload)

    # Execute
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        cp = HttpManagerControlPlane("http://test", "tok", client=client)
        with caplog.at_level(logging.WARNING):
            manifests = await cp.get_agents()

    # Assert
    assert len(manifests) == 1
    assert manifests[0].username == "dev-1"
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == len(unsafe_usernames)
    for idx, bad_username in enumerate(unsafe_usernames, start=2):
        assert f"Skipping agent manifest {bad_username!r} ({idx})" in caplog.text


async def test_stream_should_drop_unsafe_ticket_closed_events_with_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Setup
    invalid_keys: list[object] = [
        "../outside",
        "/tmp/other",
        "a/b",
        "a\\b",
        "TH-1\x00x",
        "",
        None,
        123,
    ]
    all_keys: list[object] = [*invalid_keys, "TH-42"]
    sse_lines = "".join(
        f"event: ticket_closed\ndata: {json.dumps({'ticket_key': key})}\n\n" for key in all_keys
    ).encode("utf-8")

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/agent-manager/stream"
        return httpx.Response(200, content=sse_lines)

    # Execute
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        cp = HttpManagerControlPlane("http://test", "tok", client=client)
        with caplog.at_level(logging.WARNING):
            events = [event async for event in cp.stream()]

    # Assert
    assert events == [ManagerEvent(kind=ManagerEventKind.TICKET_CLOSED, ticket_key="TH-42")]
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == len(invalid_keys)
    for bad_key in invalid_keys:
        assert repr(bad_key) in caplog.text


async def test_get_agents_should_skip_unsafe_or_malformed_core_skills_with_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Setup
    invalid_core_skills: list[object] = [
        ["../evil"],
        ["/abs/skill"],
        ["a/b"],
        ["a\\b"],
        ["bad\x00"],
        [""],
        ["."],
        [".."],
        [123],
        "python",
    ]
    payload = {
        "agents": [
            _raw_agent(actor_id=1, username="dev-1", core_skills=["python", "squad-lead"]),
            *[
                _raw_agent(actor_id=idx, username=f"bad-{idx}", core_skills=bad_skills)
                for idx, bad_skills in enumerate(invalid_core_skills, start=2)
            ],
        ]
    }

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/agent-manager/agents"
        return httpx.Response(200, json=payload)

    # Execute
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        cp = HttpManagerControlPlane("http://test", "tok", client=client)
        with caplog.at_level(logging.WARNING):
            manifests = await cp.get_agents()

    # Assert
    assert len(manifests) == 1
    assert manifests[0].username == "dev-1"
    assert manifests[0].core_skills == ["python", "squad-lead"]
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == len(invalid_core_skills)
    for idx in range(2, 2 + len(invalid_core_skills)):
        assert f"Skipping agent manifest 'bad-{idx}' ({idx})" in caplog.text


async def test_get_agents_parses_protocol_skill_and_defaults_to_empty() -> None:
    payload = {
        "agents": [
            _raw_agent(actor_id=1, username="dev-1", protocol_skill="# dev protocol"),
            _raw_agent(actor_id=2, username="dev-2"),
        ]
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=payload)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        cp = HttpManagerControlPlane("http://test", "tok", client=client)
        manifests = await cp.get_agents()

    assert manifests[0].protocol_skill == "# dev protocol"
    assert manifests[1].protocol_skill == ""
