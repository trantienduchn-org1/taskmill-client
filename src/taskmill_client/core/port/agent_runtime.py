from collections.abc import AsyncIterator
from typing import Protocol

from taskmill_client.core.domain.harness import (
    AgentActivity,
    AgentOutput,
    AgentQuery,
)


class AgentRuntime(Protocol):
    """Runs one turn of an agent. It yields each thing the agent does as it does it, then its
    answer, last, as a domain value. Raises AgentRunError when the turn ends without a usable
    output."""

    def query(self, query: AgentQuery) -> AsyncIterator[AgentActivity | AgentOutput]: ...
