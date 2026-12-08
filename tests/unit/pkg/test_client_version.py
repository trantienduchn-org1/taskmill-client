from importlib.metadata import version

import httpx

from taskmill_client.infra.harness.http_daemon_control_plane import HttpDaemonControlPlane
from taskmill_client.infra.harness.http_manager_control_plane import HttpManagerControlPlane
from taskmill_client.pkg.client_protocol import protocol_headers
from taskmill_client.pkg.client_version import user_agent


def _recording(requests: list[httpx.Request]) -> httpx.MockTransport:
    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"requests": [], "agents": []})

    return httpx.MockTransport(handle)


def test_user_agent_should_name_the_client_and_its_installed_version() -> None:
    assert user_agent() == f"taskmill-client/{version('taskmill-client')}"


def test_protocol_headers_should_carry_the_user_agent_and_the_protocol() -> None:
    headers = protocol_headers()

    assert headers["User-Agent"] == user_agent()
    assert headers["X-Taskmill-Client-Protocol"] == "3"


async def test_daemon_plane_should_send_the_user_agent() -> None:
    requests: list[httpx.Request] = []
    plane = HttpDaemonControlPlane(
        "http://tms", "t", client=httpx.AsyncClient(transport=_recording(requests))
    )

    await plane.list_requests()

    assert requests[0].headers["User-Agent"] == user_agent()


async def test_manager_plane_should_send_the_user_agent() -> None:
    requests: list[httpx.Request] = []
    plane = HttpManagerControlPlane(
        "http://tms", "t", client=httpx.AsyncClient(transport=_recording(requests))
    )

    await plane.get_agents()

    assert requests[0].headers["User-Agent"] == user_agent()
