import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from taskmill_client.core.domain.errors import TransientControlPlaneError
from taskmill_client.infra.harness.http_status import raise_for_status
from taskmill_client.pkg.client_protocol import protocol_headers


class HttpControlPlane:
    """Shared HTTP client boilerplate for remote control-plane adapters."""

    def __init__(
        self,
        base_url: str,
        token: str | Callable[[], str | Awaitable[str]],
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._token = token
        self._client = client

    async def _headers(self) -> dict[str, str]:
        if callable(self._token):
            val = self._token()
            if asyncio.iscoroutine(val) or hasattr(val, "__await__"):
                token_str = await val
            else:
                token_str = val
        else:
            token_str = self._token
        return {
            **protocol_headers(),
            "Authorization": f"Bearer {token_str}",
        }

    async def _request(self, method: str, path: str, json: Any = None) -> httpx.Response:
        url = f"{self._base_url}{path}"
        headers = await self._headers()
        try:
            if self._client is not None:
                resp = await self._client.request(method, url, json=json, headers=headers)
            else:
                async with httpx.AsyncClient() as client:
                    resp = await client.request(method, url, json=json, headers=headers)
        except httpx.TransportError as error:
            raise TransientControlPlaneError(str(error)) from error
        raise_for_status(resp)
        return resp
