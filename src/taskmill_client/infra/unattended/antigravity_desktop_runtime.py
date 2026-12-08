import os
from typing import Any

import httpx

from taskmill_client.core.port.unattended import UnattendedRuntime

LS_ADDRESS_ENV: str = "ANTIGRAVITY_LS_ADDRESS"
CSRF_TOKEN_ENV: str = "ANTIGRAVITY_CSRF_TOKEN"
PROJECT_ID_ENV: str = "ANTIGRAVITY_PROJECT_ID"
CONVERSATION_SERVICE_PREFIX: str = "/product.v1.ConversationService"
DEFAULT_TIMEOUT_SECONDS: float = 30.0
RUN_STATE_RUNNING: str = "RUN_STATE_RUNNING"


class AntigravityDesktopRuntime(UnattendedRuntime):
    """Unattended runtime adapter talking to Antigravity Desktop's Connect HTTP+JSON API.

    Workspace selection is controlled by `project_id` (configured in `config.yaml` or via
    `ANTIGRAVITY_PROJECT_ID`), which is sent as `projectId` to `CreateConversation`.
    """

    def __init__(
        self,
        *,
        ls_address: str | None = None,
        csrf_token: str | None = None,
        project_id: str | None = None,
        model: str = "gemini-4-neon-medium",
        tags: tuple[str, ...] = ("unattended",),
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        client: httpx.Client | None = None,
    ) -> None:
        resolved_address: str = (ls_address or os.environ.get(LS_ADDRESS_ENV) or "").strip()
        resolved_csrf: str = (csrf_token or os.environ.get(CSRF_TOKEN_ENV) or "").strip()
        resolved_project: str | None = (
            project_id if project_id is not None else os.environ.get(PROJECT_ID_ENV)
        )
        normalized_project: str = (
            resolved_project.strip() if isinstance(resolved_project, str) else ""
        )
        if not normalized_project:
            raise RuntimeError(
                "Antigravity project_id is required to select the workspace: "
                f"set `project_id` in unattended config.yaml or {PROJECT_ID_ENV}"
            )
        self._project_id: str = normalized_project
        self._model = model
        self._tags = tags

        if client is not None:
            self._http = client
            self._owns_client = False
        else:
            if not resolved_address:
                raise RuntimeError(
                    f"Antigravity language server address not set ({LS_ADDRESS_ENV})"
                )
            if not resolved_csrf:
                raise RuntimeError(f"Antigravity CSRF token not set ({CSRF_TOKEN_ENV})")
            base_url: str = (
                resolved_address
                if resolved_address.startswith(("http://", "https://"))
                else f"http://{resolved_address}"
            )
            self._http = httpx.Client(
                base_url=base_url.rstrip("/"),
                headers={
                    "Content-Type": "application/json",
                    "Connect-Protocol-Version": "1",
                    "x-antigravity-csrf-token": resolved_csrf,
                },
                timeout=timeout_seconds,
            )
            self._owns_client = True

    def close(self) -> None:
        if self._owns_client:
            self._http.close()

    def __enter__(self) -> "AntigravityDesktopRuntime":
        return self

    def __exit__(self, exc_type: object, exc_val: object, exc_tb: object) -> None:
        self.close()

    def is_running(self, session_id: str) -> bool:
        """Return True iff `GetConversation` reports `state.runState == RUN_STATE_RUNNING`."""
        try:
            response: httpx.Response = self._http.post(
                f"{CONVERSATION_SERVICE_PREFIX}/GetConversation",
                json={"conversationId": session_id},
            )
        except httpx.HTTPError as error:
            raise RuntimeError(f"GetConversation transport error: {error}") from error

        if response.status_code == 404:
            return False
        if not response.is_success:
            raise RuntimeError(f"GetConversation failed with HTTP {response.status_code}")

        data: Any = response.json()
        if not isinstance(data, dict):
            return False
        conv: Any = data.get("conversation", data)
        if not isinstance(conv, dict):
            return False
        state: Any = conv.get("state")
        if not isinstance(state, dict):
            return False
        return state.get("runState") == RUN_STATE_RUNNING

    def start_session(self, prompt: str, *, title: str) -> str:
        """Spawn a new Antigravity Desktop conversation and return its `conversation.id`."""
        payload: dict[str, Any] = {
            "projectId": self._project_id,
            "title": title,
            "model": self._model,
            "tags": list(self._tags),
            "prompt": [{"text": prompt}],
        }

        try:
            response: httpx.Response = self._http.post(
                f"{CONVERSATION_SERVICE_PREFIX}/CreateConversation",
                json=payload,
            )
        except httpx.HTTPError as error:
            raise RuntimeError(f"CreateConversation transport error: {error}") from error

        if not response.is_success:
            raise RuntimeError(f"CreateConversation failed with HTTP {response.status_code}")

        data: Any = response.json()
        if not isinstance(data, dict):
            raise RuntimeError("CreateConversation returned non-object JSON")
        conv: Any = data.get("conversation")
        conv_id: Any = conv.get("id") if isinstance(conv, dict) else None
        if not isinstance(conv_id, str) or not conv_id:
            raise RuntimeError("CreateConversation response missing conversation.id")
        return conv_id

    def archive_session(self, session_id: str) -> None:
        """Archive an Antigravity Desktop conversation via `UpdateConversation`."""
        try:
            response: httpx.Response = self._http.post(
                f"{CONVERSATION_SERVICE_PREFIX}/UpdateConversation",
                json={
                    "conversationId": session_id,
                    "annotations": {"archived": True},
                },
            )
        except httpx.HTTPError as error:
            raise RuntimeError(f"UpdateConversation transport error: {error}") from error

        if response.status_code == 404:
            return
        if not response.is_success:
            raise RuntimeError(f"UpdateConversation failed with HTTP {response.status_code}")
