from typing import Any

import httpx

from taskmill_client.core.domain.unattended import ActiveRunsSnapshot, UnattendedRun
from taskmill_client.core.port.unattended import (
    UnattendedApiError,
    UnattendedRunConflictError,
    UnattendedRunsClient,
)
from taskmill_client.pkg.client_protocol import (
    UPGRADE_REQUIRED,
    protocol_headers,
    upgrade_message,
)

DEFAULT_TIMEOUT_SECONDS: float = 30.0


class HttpUnattendedRunsClient(UnattendedRunsClient):
    """HTTP adapter for `/api/unattended/runs` using Front Agent credentials."""

    def __init__(
        self,
        server_url: str,
        token: str,
        *,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        client: httpx.Client | None = None,
    ) -> None:
        if client is not None:
            self._http = client
            self._owns_client = False
        else:
            headers: dict[str, str] = protocol_headers()
            headers["Authorization"] = f"Bearer {token}"
            self._http = httpx.Client(
                base_url=server_url.rstrip("/"),
                headers=headers,
                timeout=timeout_seconds,
            )
            self._owns_client = True

    def close(self) -> None:
        if self._owns_client:
            self._http.close()

    def __enter__(self) -> "HttpUnattendedRunsClient":
        return self

    def __exit__(self, exc_type: object, exc_val: object, exc_tb: object) -> None:
        self.close()

    def active(self) -> ActiveRunsSnapshot:
        data: Any = self._request("GET", "/api/unattended/runs/active")
        raw_runs: Any = data.get("runs", []) if isinstance(data, dict) else []
        max_parallel: int = int(data["max_parallel"])
        return ActiveRunsSnapshot(
            runs=tuple(self._parse_run(item) for item in raw_runs),
            max_parallel=max_parallel,
        )

    def claim(
        self,
        source_ref: str,
        title: str,
        source_url: str | None = None,
        lease_seconds: int = 600,
    ) -> UnattendedRun:
        payload: dict[str, Any] = {
            "source_ref": source_ref,
            "title": title,
            "lease_seconds": lease_seconds,
        }
        if source_url is not None:
            payload["source_url"] = source_url
        data: Any = self._request("POST", "/api/unattended/runs/claim", json=payload)
        return self._parse_run(data)

    def attach_session(self, run_id: int, session_id: str) -> UnattendedRun:
        data: Any = self._request(
            "PATCH",
            f"/api/unattended/runs/{run_id}",
            json={"session_id": session_id},
        )
        return self._parse_run(data)

    def finish(self, run_id: int, status: str, summary: str) -> UnattendedRun:
        data: Any = self._request(
            "POST",
            f"/api/unattended/runs/{run_id}/finish",
            json={"status": status, "summary": summary},
        )
        return self._parse_run(data)

    def _request(
        self,
        method: str,
        path: str,
        *,
        json: dict[str, Any] | None = None,
    ) -> Any:
        try:
            response: httpx.Response = self._http.request(method, path, json=json)
        except httpx.HTTPError as error:
            raise UnattendedApiError(f"{method} {path}: transport error: {error}") from error

        if response.is_success:
            return response.json() if response.content else None

        detail: str = self._detail(response)
        if response.status_code == 409:
            raise UnattendedRunConflictError(f"{method} {path}: 409 {detail}")
        if response.status_code == UPGRADE_REQUIRED:
            raise UnattendedApiError(upgrade_message(response))
        raise UnattendedApiError(f"{method} {path}: {response.status_code} {detail}")

    @staticmethod
    def _detail(response: httpx.Response) -> str:
        try:
            body: Any = response.json()
            error: Any = body.get("error")
            message: Any = error.get("message") if isinstance(error, dict) else body.get("detail")
        except (ValueError, AttributeError):
            return response.text
        return message if isinstance(message, str) else response.text

    @staticmethod
    def _parse_run(data: Any) -> UnattendedRun:
        if not isinstance(data, dict):
            raise UnattendedApiError("expected JSON object for unattended run")
        return UnattendedRun(
            id=int(data["id"]),
            source_ref=str(data["source_ref"]),
            title=str(data["title"]),
            status=str(data["status"]),
            started_at=str(data["started_at"]),
            lease_expires_at=str(data["lease_expires_at"]),
            source_url=data.get("source_url"),
            plan_key=data.get("plan_key"),
            session_id=data.get("session_id"),
            summary=data.get("summary"),
            finished_at=data.get("finished_at"),
        )
