from typing import Any

import httpx

from taskmill_client.pkg.client_version import user_agent

CLIENT_PROTOCOL_HEADER = "X-Taskmill-Client-Protocol"
# The protocol version this client speaks. Raise it with a change the server's older routes cannot
# answer; the server lists the versions it still accepts.
CLIENT_PROTOCOL_VERSION = 3
UPGRADE_REQUIRED = 426


class UpgradeRequiredError(Exception):
    """The server refused this client's protocol version: the client must be upgraded, or the
    server must."""


def protocol_headers() -> dict[str, str]:
    """The headers every request to the server carries: the protocol version and who is calling."""
    return {CLIENT_PROTOCOL_HEADER: str(CLIENT_PROTOCOL_VERSION), "User-Agent": user_agent()}


def upgrade_message(response: httpx.Response) -> str:
    """What a 426 from the server means for the person running the client."""
    supported: tuple[int, int] | None = _supported_range(response)
    if supported is None:
        return (
            f"The server refused this client's protocol version {CLIENT_PROTOCOL_VERSION}"
            " (426 Upgrade Required). Upgrade taskmill client."
        )
    lowest, highest = supported
    speaks: str = f"This taskmill client speaks protocol version {CLIENT_PROTOCOL_VERSION}"
    if CLIENT_PROTOCOL_VERSION > highest:
        return (
            f"{speaks}, but the server supports versions {lowest} to {highest}."
            " The server is older than this client: wait for the server to be upgraded,"
            " or install an older taskmill client."
        )
    return (
        f"{speaks}, but the server supports versions {lowest} to {highest}."
        " Upgrade taskmill client."
    )


def _supported_range(response: httpx.Response) -> tuple[int, int] | None:
    try:
        body: Any = response.json()
        error: Any = body["error"]
        lowest, highest = error["supported_min"], error["supported_max"]
    except (ValueError, KeyError, TypeError):
        return None
    if isinstance(lowest, int) and isinstance(highest, int):
        return lowest, highest
    return None
