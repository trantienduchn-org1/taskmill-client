import unicodedata
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path


class Role(StrEnum):
    """What an actor does on the team. `Actor.role` holds the value as plain text."""

    MASTER = "master"  # the human stakeholder
    SQUAD_LEAD = "squad_lead"
    DEV = "dev"
    REVIEWER = "reviewer"
    QA = "qa"
    PLAN_CRITIC = "plan_critic"  # critiques the squad lead's plan drafts; works plans only
    HARNESS = "harness"  # the system actor: it holds no team seat and is never given a ticket


class ActorKind(StrEnum):
    HUMAN = "human"
    AGENT = "agent"
    SYSTEM = "system"  # the harness itself: it writes its own moves, never logs in or works


@dataclass(frozen=True)
class Actor:
    id: int
    username: str
    display_name: str
    kind: ActorKind
    role: str | None = None
    avatar: str | None = None


def is_safe_username(username: str) -> bool:
    if not username or username in (".", ".."):
        return False
    if "/" in username or "\\" in username:
        return False
    if any(unicodedata.category(c) == "Cc" for c in username):
        return False
    return Path(username).name == username
