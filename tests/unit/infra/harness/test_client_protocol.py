import httpx
import pytest

from taskmill_client.app.fa.api import CliError, TaskmillApi
from taskmill_client.infra.harness.http_daemon_control_plane import HttpDaemonControlPlane
from taskmill_client.infra.harness.http_manager_control_plane import HttpManagerControlPlane
from taskmill_client.pkg.client_protocol import UpgradeRequiredError

OLDER_SERVER = {"error": {"supported_min": 4, "supported_max": 5}}


def _recording(requests: list[httpx.Request], answer: httpx.Response) -> httpx.MockTransport:
    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return answer

    return httpx.MockTransport(handle)


async def test_daemon_plane_should_send_the_client_protocol() -> None:
    requests: list[httpx.Request] = []
    transport = _recording(requests, httpx.Response(200, json={"requests": []}))
    plane = HttpDaemonControlPlane("http://tms", "t", client=httpx.AsyncClient(transport=transport))

    await plane.list_requests()

    assert requests[0].headers["X-Taskmill-Client-Protocol"] == "3"


async def test_manager_plane_should_send_the_client_protocol() -> None:
    requests: list[httpx.Request] = []
    transport = _recording(requests, httpx.Response(200, json={"agents": []}))
    plane = HttpManagerControlPlane(
        "http://tms", "t", client=httpx.AsyncClient(transport=transport)
    )

    await plane.get_agents()

    assert requests[0].headers["X-Taskmill-Client-Protocol"] == "3"


async def test_manager_plane_should_name_both_versions_and_ask_for_an_upgrade_on_426() -> None:
    transport = _recording([], httpx.Response(426, json=OLDER_SERVER))
    plane = HttpManagerControlPlane(
        "http://tms", "t", client=httpx.AsyncClient(transport=transport)
    )

    with pytest.raises(UpgradeRequiredError) as raised:
        await plane.get_agents()

    message = str(raised.value)
    assert "speaks protocol version 3" in message
    assert "versions 4 to 5" in message
    assert "Upgrade taskmill client" in message


async def test_daemon_plane_should_raise_the_upgrade_error_on_426_without_a_body() -> None:
    transport = _recording([], httpx.Response(426, text="Upgrade Required"))
    plane = HttpDaemonControlPlane("http://tms", "t", client=httpx.AsyncClient(transport=transport))

    with pytest.raises(UpgradeRequiredError, match="Upgrade taskmill client"):
        await plane.list_requests()


def test_cli_should_send_the_client_protocol_and_report_426_as_a_cli_error() -> None:
    requests: list[httpx.Request] = []
    api = TaskmillApi("http://tms", "tok")
    api._http = httpx.Client(
        base_url="http://tms",
        headers={**api._http.headers},
        transport=_recording(requests, httpx.Response(426, json=OLDER_SERVER)),
    )

    with pytest.raises(CliError, match="Upgrade taskmill client"):
        api.get("/api/plans")

    assert requests[0].headers["X-Taskmill-Client-Protocol"] == "3"
    assert requests[0].headers["Authorization"] == "Bearer tok"
