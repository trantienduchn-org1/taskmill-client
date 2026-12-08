import json

import httpx
import pytest

from taskmill_client.core.port.unattended import (
    UnattendedApiError,
    UnattendedRunConflictError,
)
from taskmill_client.infra.unattended.http_unattended_runs_client import (
    HttpUnattendedRunsClient,
)

SAMPLE_RUN = {
    "id": 12,
    "source_ref": "github:acme/widget#42",
    "title": "Fix widget",
    "source_url": "https://github.com/acme/widget/issues/42",
    "status": "running",
    "plan_id": 5,
    "plan_key": "TM-5",
    "session_id": "conv-12",
    "summary": None,
    "started_by": 1,
    "started_at": "2026-11-28T10:00:00+00:00",
    "lease_expires_at": "2026-11-28T10:10:00+00:00",
    "finished_at": None,
}


def test_active_claim_attach_and_finish_roundtrip() -> None:
    requests: list[httpx.Request] = []
    responses: list[httpx.Response] = [
        httpx.Response(200, json={"runs": [SAMPLE_RUN], "max_parallel": 2}),
        httpx.Response(201, json=SAMPLE_RUN),
        httpx.Response(200, json=SAMPLE_RUN),
        httpx.Response(200, json={**SAMPLE_RUN, "status": "crashed", "summary": "timed out"}),
    ]

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return responses.pop(0)

    http = httpx.Client(base_url="http://tms", transport=httpx.MockTransport(handle))
    client = HttpUnattendedRunsClient("http://tms", "tok", client=http)

    snapshot = client.active()
    assert snapshot.max_parallel == 2
    assert len(snapshot.runs) == 1
    assert snapshot.runs[0].id == 12
    assert snapshot.runs[0].plan_key == "TM-5"

    claimed = client.claim(
        "github:acme/widget#42",
        "Fix widget",
        source_url="https://github.com/acme/widget/issues/42",
        lease_seconds=900,
    )
    assert claimed.id == 12
    assert requests[1].method == "POST"
    assert requests[1].url.path == "/api/unattended/runs/claim"
    assert json.loads(requests[1].content) == {
        "source_ref": "github:acme/widget#42",
        "title": "Fix widget",
        "source_url": "https://github.com/acme/widget/issues/42",
        "lease_seconds": 900,
    }

    attached = client.attach_session(12, "conv-12")
    assert attached.session_id == "conv-12"
    assert requests[2].method == "PATCH"
    assert requests[2].url.path == "/api/unattended/runs/12"
    assert json.loads(requests[2].content) == {"session_id": "conv-12"}

    finished = client.finish(12, "crashed", "timed out")
    assert finished.status == "crashed"
    assert requests[3].method == "POST"
    assert requests[3].url.path == "/api/unattended/runs/12/finish"
    assert json.loads(requests[3].content) == {"status": "crashed", "summary": "timed out"}


def test_http_409_maps_to_conflict_error() -> None:
    http = httpx.Client(
        base_url="http://tms",
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(409, json={"detail": "at capacity"})
        ),
    )
    client = HttpUnattendedRunsClient("http://tms", "tok", client=http)

    with pytest.raises(UnattendedRunConflictError, match="at capacity"):
        client.claim("github:acme/widget#42", "Fix widget")


def test_http_500_and_transport_error_map_to_api_error() -> None:
    http_500 = httpx.Client(
        base_url="http://tms",
        transport=httpx.MockTransport(lambda _req: httpx.Response(500, text="boom")),
    )
    with pytest.raises(UnattendedApiError, match="500"):
        HttpUnattendedRunsClient("http://tms", "tok", client=http_500).active()

    def _boom(_req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    http_err = httpx.Client(base_url="http://tms", transport=httpx.MockTransport(_boom))
    with pytest.raises(UnattendedApiError, match="transport error"):
        HttpUnattendedRunsClient("http://tms", "tok", client=http_err).active()
