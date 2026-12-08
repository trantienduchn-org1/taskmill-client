from collections.abc import AsyncIterator
from typing import Protocol

from taskmill_client.core.domain.harness import AgentManifest, ManagerEvent, RegisterKeyResult


class ManagerControlPlane(Protocol):
    """The port through which agent-manager communicates with the server."""

    def stream(self) -> AsyncIterator[ManagerEvent]:
        """M1: stream fleet_changed and work_changed events."""
        ...

    async def get_agents(self) -> list[AgentManifest]:
        """M2: fetch runtime provisioning manifests and key status for all agents."""
        ...

    async def register_key(
        self, actor_id: int, public_key: str, rotate: bool = False
    ) -> RegisterKeyResult:
        """M3: register (or rotate) the locally generated public key for an agent."""
        ...

    async def report_available_skills(self, available: list[str]) -> None:
        """M4: report the skills available on this client machine for the tenant."""
        ...
