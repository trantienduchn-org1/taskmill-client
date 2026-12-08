import asyncio
import os
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import httpx

from taskmill_client.pkg.agent_jwt import AgentJwt
from taskmill_client.pkg.client_protocol import (
    UPGRADE_REQUIRED,
    UpgradeRequiredError,
    protocol_headers,
    upgrade_message,
)

# A token is renewed when less than this is left of its life.
RENEW_BEFORE_SECONDS: float = 300.0
# The signed token only has to live until the board has read it.
ASSERTION_SECONDS: int = 300
REQUEST_TIMEOUT_SECONDS: float = 30.0


class AgentTokenError(Exception):
    """An agent's access token couldn't be minted."""


@dataclass(frozen=True)
class AgentToken:
    token: str
    expires_at: float


class AgentTokens:
    """Mints an agent's access tokens from its private key by asking the board to exchange a
    signed JWT, and keeps each until it is close to expiring. The key is read from the path it
    is given, used to sign, and never stored or logged."""

    def __init__(self, base_url: str) -> None:
        self._base_url = base_url
        self._cache: dict[tuple[str, str, int], AgentToken] = {}
        self._lock: asyncio.Lock = asyncio.Lock()

    async def token(self, username: str, key_path: str) -> AgentToken:
        async with self._lock:
            # A rotated key replaces the file, so its modification time keys the cache too: the
            # token of a revoked key is not reused.
            cache_key: tuple[str, str, int] = (username, key_path, self._key_stamp(key_path))
            cached: AgentToken | None = self._cache.get(cache_key)
            if cached is not None and cached.expires_at - time.time() > RENEW_BEFORE_SECONDS:
                return cached
            try:
                assertion: str = await asyncio.to_thread(self._sign, username, key_path)
                fresh: AgentToken = await self._exchange(assertion)
            except UpgradeRequiredError:
                raise
            except Exception as error:
                raise AgentTokenError(
                    f"couldn't mint a token for agent {username} from {key_path}:"
                    f" {type(error).__name__}: {error}"
                ) from error
            self._cache[cache_key] = fresh
            return fresh

    @staticmethod
    def _key_stamp(key_path: str) -> int:
        try:
            return os.stat(key_path).st_mtime_ns
        except OSError:
            return 0

    @staticmethod
    def _sign(username: str, key_path: str) -> str:
        """Blocking: reads the key and signs a short-lived JWT with it."""
        return AgentJwt.sign(
            username, Path(key_path).read_text(), int(time.time()), ASSERTION_SECONDS
        )

    async def _exchange(self, assertion: str) -> AgentToken:
        async with httpx.AsyncClient(
            base_url=self._base_url, timeout=REQUEST_TIMEOUT_SECONDS
        ) as board:
            response: httpx.Response = await board.post(
                "/api/agent-auth/token",
                headers={**protocol_headers(), "Authorization": f"Bearer {assertion}"},
            )
        if response.status_code == UPGRADE_REQUIRED:
            raise UpgradeRequiredError(upgrade_message(response))
        response.raise_for_status()
        body: dict[str, str] = response.json()
        return AgentToken(
            token=body["token"], expires_at=datetime.fromisoformat(body["expires_at"]).timestamp()
        )
