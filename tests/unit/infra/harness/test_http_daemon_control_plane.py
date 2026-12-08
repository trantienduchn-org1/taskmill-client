import json

import httpx
import pytest

from taskmill_client.core.domain.errors import (
    ConflictError,
    InvalidInputError,
    NotFoundError,
    TransientControlPlaneError,
)
from taskmill_client.core.domain.harness import (
    AgentQueryStatus,
    ClientGate,
    CompleteTurnOutcome,
    GateRefusal,
    TicketPrState,
    TurnResult,
)
from taskmill_client.infra.harness.http_daemon_control_plane import HttpDaemonControlPlane
from taskmill_client.pkg.client_protocol import protocol_headers


def _recording(requests: list[httpx.Request], answer: httpx.Response) -> httpx.MockTransport:
    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return answer

    return httpx.MockTransport(handle)


async def test_complete_turn_serializes_give_up_if_refused_false_by_default() -> None:
    requests: list[httpx.Request] = []
    transport = _recording(requests, httpx.Response(200, json={"outcome": "applied"}))
    plane = HttpDaemonControlPlane("http://tms", "t", client=httpx.AsyncClient(transport=transport))

    result = await plane.complete_turn(
        17,
        TurnResult(
            session_id="sess-1",
            total_cost_usd=0.25,
            status=AgentQueryStatus.ASK,
            summary="need help",
            ask_to="reviewer",
            question="is this right?",
        ),
    )

    assert result.outcome is CompleteTurnOutcome.APPLIED
    payload = json.loads(requests[0].content)
    assert payload["give_up_if_refused"] is False


async def test_complete_turn_serializes_give_up_if_refused_true() -> None:
    requests: list[httpx.Request] = []
    transport = _recording(
        requests,
        httpx.Response(200, json={"outcome": "ask_refused", "refused_reason": "unknown teammate"}),
    )
    plane = HttpDaemonControlPlane("http://tms", "t", client=httpx.AsyncClient(transport=transport))

    result = await plane.complete_turn(
        17,
        TurnResult(
            session_id="sess-1",
            total_cost_usd=0.25,
            status=AgentQueryStatus.ASK,
            summary="need help",
            ask_to="ghost",
            question="who are you?",
            give_up_if_refused=True,
        ),
    )

    assert result.outcome is CompleteTurnOutcome.ASK_REFUSED
    assert result.refused_reason == "unknown teammate"
    payload = json.loads(requests[0].content)
    assert payload["give_up_if_refused"] is True


@pytest.mark.parametrize("status_code", [429, 500, 502, 503])
async def test_http_control_plane_should_raise_transient_error_on_429_and_5xx(
    status_code: int,
) -> None:
    transport = httpx.MockTransport(lambda _req: httpx.Response(status_code, text="busy"))
    plane = HttpDaemonControlPlane("http://tms", "t", client=httpx.AsyncClient(transport=transport))

    with pytest.raises(TransientControlPlaneError, match=str(status_code)):
        await plane.list_requests()


@pytest.mark.parametrize(
    "transport_error",
    [httpx.ConnectError("connection reset"), httpx.ReadTimeout("timed out")],
)
async def test_http_control_plane_should_wrap_transport_errors_as_transient(
    transport_error: httpx.TransportError,
) -> None:
    def _fail(_req: httpx.Request) -> httpx.Response:
        raise transport_error

    plane = HttpDaemonControlPlane(
        "http://tms", "t", client=httpx.AsyncClient(transport=httpx.MockTransport(_fail))
    )

    with pytest.raises(TransientControlPlaneError):
        await plane.list_requests()


async def test_http_control_plane_should_keep_400_as_invalid_input_error() -> None:
    transport = httpx.MockTransport(lambda _req: httpx.Response(400, text="bad input"))
    plane = HttpDaemonControlPlane("http://tms", "t", client=httpx.AsyncClient(transport=transport))

    with pytest.raises(InvalidInputError, match="bad input"):
        await plane.list_requests()


def _start_turn_payload(contract: dict[str, object]) -> dict[str, object]:
    return {
        "outcome": "started",
        "turn": {
            "request_id": 10,
            "ticket_id": 42,
            "ticket_key": "TH-42",
            "ticket_status": "in_review",
            "prompt": "review",
            "allowed_outputs": ["completed", "request_change"],
            "session_id": "sess-1",
            "turn_time_limit_min": 30,
            "contract": contract,
        },
    }


async def test_start_turn_should_deserialize_gate_refusals_map() -> None:
    # Setup
    payload = _start_turn_payload(
        {
            "client_gates": ["pr_green", "pr_role_approved"],
            "on_refusal": "retry",
            "gate_refusals": {"pr_green": "send_back", "pr_role_approved": "retry"},
        }
    )
    transport = httpx.MockTransport(lambda _req: httpx.Response(200, json=payload))
    plane = HttpDaemonControlPlane("http://tms", "t", client=httpx.AsyncClient(transport=transport))

    # Execute
    result = await plane.start_turn(10)

    # Assert
    assert result.turn is not None
    assert dict(result.turn.contract.gate_refusals) == {
        ClientGate.PR_GREEN: GateRefusal.SEND_BACK,
        ClientGate.PR_ROLE_APPROVED: GateRefusal.RETRY,
    }


@pytest.mark.parametrize(
    "contract",
    [
        {"client_gates": ["pr_green"], "on_refusal": "retry"},
        {"client_gates": ["pr_green"], "on_refusal": "retry", "gate_refusals": None},
    ],
)
async def test_start_turn_should_default_gate_refusals_to_empty_when_omitted_or_null(
    contract: dict[str, object],
) -> None:
    # Setup
    payload = _start_turn_payload(contract)
    transport = httpx.MockTransport(lambda _req: httpx.Response(200, json=payload))
    plane = HttpDaemonControlPlane("http://tms", "t", client=httpx.AsyncClient(transport=transport))

    # Execute
    result = await plane.start_turn(10)

    # Assert
    assert result.turn is not None
    assert dict(result.turn.contract.gate_refusals) == {}


@pytest.mark.parametrize(
    "raw_gate_refusals",
    [
        {"unknown_gate": "send_back"},
        {"pr_green": "invalid_refusal"},
        ["pr_green"],
    ],
)
async def test_start_turn_should_raise_value_error_on_invalid_gate_refusals(
    raw_gate_refusals: object,
) -> None:
    # Setup
    payload = _start_turn_payload({"gate_refusals": raw_gate_refusals})
    transport = httpx.MockTransport(lambda _req: httpx.Response(200, json=payload))
    plane = HttpDaemonControlPlane("http://tms", "t", client=httpx.AsyncClient(transport=transport))

    # Execute & Assert
    with pytest.raises(ValueError):
        await plane.start_turn(10)


@pytest.mark.parametrize(
    "bad_skills",
    [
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
    ],
)
async def test_start_turn_should_raise_value_error_on_unsafe_or_malformed_skills(
    bad_skills: object,
) -> None:
    # Setup
    payload = _start_turn_payload({"client_gates": ["pr_green"], "on_refusal": "retry"})
    turn = payload["turn"]
    assert isinstance(turn, dict)
    turn["skills"] = bad_skills
    transport = httpx.MockTransport(lambda _req: httpx.Response(200, json=payload))
    plane = HttpDaemonControlPlane("http://tms", "t", client=httpx.AsyncClient(transport=transport))

    # Execute & Assert
    with pytest.raises(ValueError):
        await plane.start_turn(10)


@pytest.mark.parametrize(
    ("raw_skills", "expected"),
    [
        (["python", "principle-code-clean"], ["python", "principle-code-clean"]),
        (None, []),
    ],
)
async def test_start_turn_should_accept_valid_or_omitted_skills(
    raw_skills: list[str] | None, expected: list[str]
) -> None:
    # Setup
    payload = _start_turn_payload({"client_gates": ["pr_green"], "on_refusal": "retry"})
    turn = payload["turn"]
    assert isinstance(turn, dict)
    if raw_skills is not None:
        turn["skills"] = raw_skills
    transport = httpx.MockTransport(lambda _req: httpx.Response(200, json=payload))
    plane = HttpDaemonControlPlane("http://tms", "t", client=httpx.AsyncClient(transport=transport))

    # Execute
    result = await plane.start_turn(10)

    # Assert
    assert result.turn is not None
    assert result.turn.skills == expected


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        (
            {"pr_url": "https://github.com/org/repo/pull/1", "auto_merge_permitted": True},
            TicketPrState(pr_url="https://github.com/org/repo/pull/1", auto_merge_permitted=True),
        ),
        (
            {"pr_url": "https://github.com/org/repo/pull/1", "auto_merge_permitted": False},
            TicketPrState(pr_url="https://github.com/org/repo/pull/1", auto_merge_permitted=False),
        ),
        (
            {"pr_url": "https://github.com/org/repo/pull/1"},
            TicketPrState(pr_url="https://github.com/org/repo/pull/1", auto_merge_permitted=False),
        ),
        (
            {"pr_url": "https://github.com/org/repo/pull/1", "auto_merge_permitted": None},
            TicketPrState(pr_url="https://github.com/org/repo/pull/1", auto_merge_permitted=False),
        ),
        (
            {"pr_url": "https://github.com/org/repo/pull/1", "auto_merge_permitted": "true"},
            TicketPrState(pr_url="https://github.com/org/repo/pull/1", auto_merge_permitted=False),
        ),
        (
            {"pr_url": "https://github.com/org/repo/pull/1", "auto_merge_permitted": 1},
            TicketPrState(pr_url="https://github.com/org/repo/pull/1", auto_merge_permitted=False),
        ),
        (
            {"pr_url": None, "auto_merge_permitted": False},
            TicketPrState(pr_url=None, auto_merge_permitted=False),
        ),
        (
            {"pr_url": "", "auto_merge_permitted": False},
            TicketPrState(pr_url=None, auto_merge_permitted=False),
        ),
    ],
)
async def test_get_ticket_pr_state_should_parse_payload_and_fail_closed(
    payload: dict[str, object],
    expected: TicketPrState,
) -> None:
    # Setup
    requests: list[httpx.Request] = []
    transport = _recording(requests, httpx.Response(200, json=payload))
    plane = HttpDaemonControlPlane("http://tms", "t", client=httpx.AsyncClient(transport=transport))

    # Execute
    state = await plane.get_ticket_pr_state(42)

    # Assert
    assert state == expected
    assert requests[0].method == "GET"
    assert requests[0].url.path == "/api/agent-daemon/tickets/42/pr-url"


@pytest.mark.parametrize(
    ("payload", "expected_pr_url"),
    [
        (
            {"pr_url": "https://github.com/org/repo/pull/1", "auto_merge_permitted": True},
            "https://github.com/org/repo/pull/1",
        ),
        ({"pr_url": None, "auto_merge_permitted": False}, None),
    ],
)
async def test_get_ticket_pr_url_should_return_pr_url_from_pr_state_wrapper(
    payload: dict[str, object],
    expected_pr_url: str | None,
) -> None:
    # Setup
    transport = httpx.MockTransport(lambda _req: httpx.Response(200, json=payload))
    plane = HttpDaemonControlPlane("http://tms", "t", client=httpx.AsyncClient(transport=transport))

    # Execute
    pr_url = await plane.get_ticket_pr_url(42)

    # Assert
    assert pr_url == expected_pr_url


async def test_heartbeat_turn_should_post_with_auth_and_protocol_headers_on_200() -> None:
    # Setup
    requests: list[httpx.Request] = []
    transport = _recording(
        requests,
        httpx.Response(200, json={"lease_expires_at": "2026-12-04T01:00:00Z"}),
    )
    plane = HttpDaemonControlPlane(
        "http://tms", "secret-token", client=httpx.AsyncClient(transport=transport)
    )

    # Execute
    await plane.heartbeat_turn(42)

    # Assert
    assert len(requests) == 1
    assert requests[0].method == "POST"
    assert requests[0].url.path == "/api/agent-daemon/requests/42/heartbeat"
    assert requests[0].headers["Authorization"] == "Bearer secret-token"
    for header_name, header_value in protocol_headers().items():
        assert requests[0].headers[header_name] == header_value


@pytest.mark.parametrize(
    ("status_code", "expected_error"),
    [
        (409, ConflictError),
        (404, NotFoundError),
        (503, TransientControlPlaneError),
    ],
)
async def test_heartbeat_turn_should_map_error_status_codes(
    status_code: int,
    expected_error: type[Exception],
) -> None:
    # Setup
    transport = httpx.MockTransport(lambda _req: httpx.Response(status_code, text="err"))
    plane = HttpDaemonControlPlane("http://tms", "t", client=httpx.AsyncClient(transport=transport))

    # Execute & Assert
    with pytest.raises(expected_error):
        await plane.heartbeat_turn(42)


async def test_heartbeat_turn_should_raise_transient_error_on_transport_error() -> None:
    # Setup
    def _fail(_req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection reset")

    plane = HttpDaemonControlPlane(
        "http://tms", "t", client=httpx.AsyncClient(transport=httpx.MockTransport(_fail))
    )

    # Execute & Assert
    with pytest.raises(TransientControlPlaneError):
        await plane.heartbeat_turn(42)
