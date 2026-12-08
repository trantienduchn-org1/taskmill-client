from typing import Any

import httpx

from taskmill_client.core.domain.errors import (
    ConflictError,
    InvalidInputError,
    NotFoundError,
    RuleViolationError,
    TransientControlPlaneError,
    UnauthorizedError,
)
from taskmill_client.pkg.client_protocol import (
    UPGRADE_REQUIRED,
    UpgradeRequiredError,
    upgrade_message,
)


def raise_for_status(response: httpx.Response) -> None:
    """Raise the domain error a failed response stands for; read a streamed response first."""
    if response.is_success:
        return
    if response.status_code == UPGRADE_REQUIRED:
        raise UpgradeRequiredError(upgrade_message(response))
    message: str = response.text
    try:
        data: dict[str, Any] = response.json()
        if "error" in data and "message" in data["error"]:
            message = str(data["error"]["message"])
    except Exception:
        pass
    if response.status_code == 404:
        raise NotFoundError(message)
    if response.status_code == 409:
        raise ConflictError(message)
    if response.status_code == 403:
        raise RuleViolationError(message)
    if response.status_code == 401:
        raise UnauthorizedError(message)
    if response.status_code in (400, 422):
        raise InvalidInputError(message)
    if response.status_code == 429 or response.status_code >= 500:
        raise TransientControlPlaneError(f"HTTP {response.status_code}: {message}")
    response.raise_for_status()
