from enum import StrEnum


class AgentStatus(StrEnum):
    """Whether an agent can take work. The worker sets busy and idle around each turn; a person
    deactivates an agent (deactivated): it gets no work and runs no worker."""

    IDLE = "idle"
    BUSY = "busy"
    DEACTIVATED = "deactivated"


class AgentProvider(StrEnum):
    """The CLI that runs an agent, not the vendor of its model."""

    CLAUDE = "claude"
    CODEX = "codex"
    ANTIGRAVITY = "antigravity"


# Where an agent's own rules sit in its working folder; every runtime reads it from there.
AGENTS_MD: str = "AGENTS.md"
# Reserved skill name served by the server for per-role worker board protocol.
PROTOCOL_SKILL_NAME: str = "taskmill-protocol"


def role_skill(role: str) -> str:
    """The skill of a role is named after it: `squad_lead` is `squad-lead`."""
    return role.replace("_", "-")
