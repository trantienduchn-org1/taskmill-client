import json
import logging
from collections.abc import AsyncIterator

import httpx

from taskmill_client.core.domain.actor import Role, is_safe_username
from taskmill_client.core.domain.fleet import AgentProvider, AgentStatus
from taskmill_client.core.domain.harness import (
    AgentManifest,
    ManagerEvent,
    ManagerEventKind,
    RegisterKeyResult,
)
from taskmill_client.core.domain.ticket import is_safe_ticket_key
from taskmill_client.core.port.manager_control_plane import ManagerControlPlane
from taskmill_client.infra.harness.http_control_plane import HttpControlPlane
from taskmill_client.infra.harness.http_status import raise_for_status
from taskmill_client.pkg.skills import validate_skill_names

logger = logging.getLogger(__name__)


class HttpManagerControlPlane(HttpControlPlane, ManagerControlPlane):
    """Remote HTTP adapter for `ManagerControlPlane` (M1..M4 of ADR 0016)."""

    def __init__(self, base_url: str, token: str, client: httpx.AsyncClient | None = None) -> None:
        super().__init__(base_url, token, client)

    async def stream(self) -> AsyncIterator[ManagerEvent]:
        url = f"{self._base_url}/api/agent-manager/stream"
        headers = await self._headers()
        client = self._client if self._client is not None else httpx.AsyncClient(timeout=None)
        try:
            async with client.stream("GET", url, headers=headers, timeout=None) as response:
                if not response.is_success:
                    await response.aread()
                raise_for_status(response)
                current_event: str | None = None
                async for line in response.aiter_lines():
                    line = line.strip()
                    if not line or line.startswith(":"):
                        continue
                    if line.startswith("event:"):
                        current_event = line[len("event:") :].strip()
                    elif line.startswith("data:"):
                        data_str = line[len("data:") :].strip()
                        if current_event == ManagerEventKind.FLEET_CHANGED:
                            yield ManagerEvent(kind=ManagerEventKind.FLEET_CHANGED)
                        elif current_event == ManagerEventKind.WORK_CHANGED:
                            try:
                                payload = json.loads(data_str)
                                actor_id = payload.get("actor_id")
                            except Exception:
                                actor_id = None
                            yield ManagerEvent(
                                kind=ManagerEventKind.WORK_CHANGED, actor_id=actor_id
                            )
                        elif current_event == ManagerEventKind.TICKET_CLOSED:
                            try:
                                payload = json.loads(data_str)
                                ticket_key = (
                                    payload.get("ticket_key") if isinstance(payload, dict) else None
                                )
                            except Exception:
                                ticket_key = None
                            if not isinstance(ticket_key, str) or not is_safe_ticket_key(
                                ticket_key
                            ):
                                logger.warning(
                                    "Ignoring ticket_closed event with unsafe ticket_key: %r",
                                    ticket_key,
                                )
                            else:
                                yield ManagerEvent(
                                    kind=ManagerEventKind.TICKET_CLOSED, ticket_key=ticket_key
                                )
                        current_event = None
        finally:
            if self._client is None:
                await client.aclose()

    async def get_agents(self) -> list[AgentManifest]:
        resp = await self._request("GET", "/api/agent-manager/agents")
        data = resp.json()
        manifests: list[AgentManifest] = []
        for a in data.get("agents", []):
            try:
                username = a["username"]
                if not isinstance(username, str) or not is_safe_username(username):
                    raise ValueError(f"unsafe username: {username!r}")
                core_skills = validate_skill_names(a.get("core_skills", []))
                manifests.append(
                    AgentManifest(
                        actor_id=a["actor_id"],
                        username=username,
                        role=Role(a["role"]),
                        provider=AgentProvider(a["provider"]),
                        model=a["model"],
                        permission_mode=a["permission_mode"],
                        effort=a["effort"],
                        allowed_tools=a["allowed_tools"],
                        disallowed_tools=a["disallowed_tools"],
                        core_skills=core_skills,
                        status=AgentStatus(a["status"]),
                        archived_at=a.get("archived_at"),
                        has_keys=a["has_keys"],
                        active_key_fingerprints=a.get("active_key_fingerprints", []),
                        agents_md=a.get("agents_md", ""),
                        protocol_skill=a.get("protocol_skill", ""),
                        opening_prompt=a["opening_prompt"],
                    )
                )
            except (KeyError, ValueError) as error:
                logger.warning(
                    "Skipping agent manifest %r (%s): %s",
                    a.get("username", "<unknown>"),
                    a.get("actor_id", "?"),
                    error,
                )
        return manifests

    async def register_key(
        self, actor_id: int, public_key: str, rotate: bool = False
    ) -> RegisterKeyResult:
        resp = await self._request(
            "POST",
            f"/api/agent-manager/agents/{actor_id}/keys",
            json={"public_key": public_key, "rotate": rotate},
        )
        data = resp.json()
        return RegisterKeyResult(
            id=data["id"],
            fingerprint=data["fingerprint"],
            created_at=data["created_at"],
            revoked_at=data.get("revoked_at"),
        )

    async def report_available_skills(self, available: list[str]) -> None:
        await self._request(
            "PUT",
            "/api/agent-manager/skills",
            json={"available": available},
        )
