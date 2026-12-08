from typing import Any

import httpx

from taskmill_client.pkg.client_protocol import (
    UPGRADE_REQUIRED,
    protocol_headers,
    upgrade_message,
)

JsonObject = dict[str, Any]

REQUEST_TIMEOUT_SECONDS: float = 30.0
HTTP_CONFLICT: int = 409


class CliError(Exception):
    """A failure the user can read and act on: no server, a refused request, a missing login."""


class TransientCliError(CliError):
    """A failure that may pass by itself: the server is unreachable or answered with a 5xx."""


class ConflictCliError(CliError):
    """The server refused the request with 409 Conflict."""


class TaskmillApi:
    """The taskmill HTTP API as the front agent sees it: JSON in, JSON out, and a CliError
    carrying the server's own `detail` for any non-2xx answer."""

    def __init__(self, url: str, token: str | None) -> None:
        headers: dict[str, str] = protocol_headers()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        self._http = httpx.Client(
            base_url=url.rstrip("/"), headers=headers, timeout=REQUEST_TIMEOUT_SECONDS
        )

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> "TaskmillApi":
        return self

    def __exit__(self, exc_type: object, exc_val: object, exc_tb: object) -> None:
        self.close()

    def get(self, path: str) -> Any:
        return self._send("GET", path, None)

    def post(self, path: str, body: JsonObject | None = None) -> Any:
        return self._send("POST", path, body or {})

    def _send(self, method: str, path: str, body: JsonObject | None) -> Any:
        try:
            response: httpx.Response = self._http.request(method, path, json=body)
        except httpx.HTTPError as error:
            raise TransientCliError(
                f"{method} {path}: cannot reach {self._http.base_url}: {error}"
            ) from error
        if response.is_success:
            return response.json() if response.content else None
        if response.status_code == UPGRADE_REQUIRED:
            raise CliError(upgrade_message(response))
        failure: str = f"{method} {path}: {response.status_code} {self._detail(response)}"
        if response.is_server_error:
            raise TransientCliError(failure)
        if response.status_code == HTTP_CONFLICT:
            raise ConflictCliError(failure)
        raise CliError(failure)

    @staticmethod
    def _detail(response: httpx.Response) -> str:
        """The server's message: `error.message` today, `detail` for a framework error."""
        try:
            body: Any = response.json()
            error: Any = body.get("error")
            message: Any = error.get("message") if isinstance(error, dict) else body.get("detail")
        except (ValueError, AttributeError):
            return response.text
        return message if isinstance(message, str) else response.text
