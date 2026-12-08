from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import Any

from taskmill_client.core.domain.actor import Actor, Role
from taskmill_client.core.domain.fleet import AgentProvider, AgentStatus, role_skill
from taskmill_client.core.domain.ticket import TicketStatus
from taskmill_client.pkg.clock import utc_now


class ClientGate(StrEnum):
    """Post-turn GitHub checks run by the client on COMPLETED outputs."""

    PR_SET = "pr_set"
    PR_GREEN = "pr_green"
    PR_ROLE_APPROVED = "pr_role_approved"
    PR_ALL_APPROVERS_APPROVED = "pr_all_approvers_approved"


# The gates that judge a GitHub review, so they need the reviewer's GitHub login.
APPROVAL_GATES: frozenset[ClientGate] = frozenset(
    {ClientGate.PR_ROLE_APPROVED, ClientGate.PR_ALL_APPROVERS_APPROVED}
)


class GateRefusal(StrEnum):
    """What a refused ClientGate does to the turn, declared per TransitionRow."""

    # The same holder retries the turn with the reason (an AgentRunError).
    RETRY = "retry"
    # The turn ends REQUEST_CHANGE, sending the ticket back to its builder.
    SEND_BACK = "send_back"


class ClientAction(StrEnum):
    """Post-turn GitHub actions executed by the client after all gates pass."""

    MERGE_PR = "merge_pr"


class AgentQueryStatus(StrEnum):
    """The one question a turn answers: is my turn done, so the ticket can move, or do I need an
    answer first?"""

    COMPLETED = "completed"
    REQUEST_CHANGE = "request_change"
    # The turn ends with a question to a teammate: the turn waits for the answer.
    ASK = "ask"


class InvalidAgentOutput(ValueError):
    """The agent's structured output doesn't match the schema its query asked for."""


@dataclass(frozen=True)
class Agent:
    """An agent actor, with what it takes to run it. `permission_mode` and `effort` are the
    SDK's values as plain text, so the Domain imports no SDK type."""

    actor: Actor
    role: Role
    # The agent works here: its clone of the target repository.
    cwd: Path
    provider: AgentProvider
    model: str
    permission_mode: str = "default"
    effort: str = "medium"
    # Where its skills live.
    skills_roots: list[Path] = field(default_factory=list)
    # Folders outside its own the agent may read, from the settings, set for each turn.
    read_dirs: list[Path] = field(default_factory=list)
    # Its skills, loaded at the start of every session, its role's among them. The ticket names
    # the others for each turn (AgentQuery.ticket_skills).
    core_skills: list[str] = field(default_factory=list)
    allowed_tools: list[str] = field(default_factory=list)
    disallowed_tools: list[str] = field(default_factory=list)
    # The shell environment of its runs: the bot's git identity and token (hard rule 6).
    env: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class AgentQuery:
    """One turn of `agent` on `ticket_id`."""

    agent: Agent
    ticket_id: int
    ticket_key: str
    # The ticket's status as the turn starts.
    ticket_status: TicketStatus
    prompt: str
    # The statuses this turn may answer with; the workflow table decides which.
    allowed: list[AgentQueryStatus]
    # The access token that signs the agent in to the board's tools, minted for this turn.
    board_token: str = field(repr=False)
    # The owner's opening prompt for this agent, as written (see opening_prompt.py).
    opening_prompt: str
    # The ticket's session to resume, if this agent has worked on it before.
    session_id: str | None = None
    # The skills the ticket names for the agent's role: loaded at the start of a session like the
    # core ones.
    ticket_skills: list[str] = field(default_factory=list)
    # True when running in personal `gh` mode (`vsc_impersonate_mode: false`): all roles share one
    # GitHub login, so formal self-approval / request-changes on the same account's PR are blocked.
    personal_mode: bool = False

    def opening_skills(self) -> list[str]:
        """What a new session must load: the agent's core skills, then the ticket's."""
        return list(dict.fromkeys([*self.agent.core_skills, *self.ticket_skills]))

    def opening_prompt_values(self, skills_dir: str | None = None) -> dict[str, str]:
        """What each variable of the opening prompt stands for in this turn. The skills are
        named, or, for a runtime that reads skills from disk, the path of each `SKILL.md`
        under `skills_dir`."""
        role: str = role_skill(self.agent.role.value)
        others: list[str] = [s for s in self.opening_skills() if s != role]
        if skills_dir is not None:
            role = f"{skills_dir}/{role}/SKILL.md"
            others = [f"{skills_dir}/{s}/SKILL.md" for s in others]
        return {
            "role_skill": role,
            "skills": ", ".join(others),
            "ticket_key": self.ticket_key,
            "ticket_status": self.ticket_status.value,
            "role": self.agent.role.value,
            "username": self.agent.actor.username,
        }

    def output_schema(self) -> dict[str, object]:
        """The JSON schema the SDK holds the final answer to. The fields of an ask are there only
        when this turn may ask."""
        properties: dict[str, object] = {
            "status": {"type": "string", "enum": [s.value for s in self.allowed]},
            "summary": {"type": "string"},
        }
        if AgentQueryStatus.ASK in self.allowed:
            properties["ask_to"] = {
                "type": "string",
                "description": "username, or master, for status ask",
            }
            properties["question"] = {"type": "string", "description": "for status ask"}
        return {"type": "object", "properties": properties, "required": ["status", "summary"]}


@dataclass(frozen=True)
class AgentActivity:
    """One thing an agent did in a turn: a content block of an assistant message, as its kind
    (text, thinking, tool_use, tool_result, ...) and text. `created_at` is when the runtime
    produced it, stamped on construction and carried unchanged to the stored row."""

    type: str
    content: str
    created_at: str = field(default_factory=utc_now)
    tool_call_id: str | None = None


class TurnFailure(StrEnum):
    """Why a turn ended without a usable output; the worker's policy depends on it."""

    # The account's usage limit is hit; every agent is blocked until it resets.
    USAGE_LIMIT = "usage_limit"
    # The API failed (overloaded, 5xx, 429): worth trying again shortly.
    API_ERROR = "api_error"
    # The agent ran but gave no valid answer (out of turns, bad structured output, crash).
    AGENT_ERROR = "agent_error"
    # The session to resume is gone.
    SESSION_LOST = "session_lost"
    TIMED_OUT = "timed_out"
    # Anything else went wrong around the turn (a database error, a write that conflicted twice).
    UNEXPECTED = "unexpected"
    STOPPED = "stopped"
    # The worker's task was cancelled externally (daemon draining or shutting down).
    INTERRUPTED = "interrupted"
    # A skill the turn must load is not under this runner's skill path; trying again changes
    # nothing, so the ticket is escalated at once.
    MISSING_SKILL = "missing_skill"
    # The provider CLI's credentials or OAuth session expired/failed; retrying changes nothing,
    # so the ticket is escalated at once.
    AUTH_ERROR = "auth_error"


class AgentRunError(Exception):
    """A turn ended without a usable output. Immutable value-carrying error: `kind` classifies
    the failure, `cost` and `activities` record what the turn spent and did before failing,
    `usage` holds raw CLI usage if any, `resets_at` (an ISO timestamp) says when a usage limit
    lifts, and `clear_session` marks the saved session as dead."""

    def __init__(
        self,
        message: str,
        kind: TurnFailure = TurnFailure.AGENT_ERROR,
        resets_at: str | None = None,
        cost: float = 0.0,
        activities: Sequence[AgentActivity] | None = None,
        usage: dict[str, Any] | None = None,
        clear_session: bool = False,
    ) -> None:
        super().__init__(message)
        self._kind: TurnFailure = kind
        self._resets_at: str | None = resets_at
        self._cost: float = cost
        self._usage: dict[str, Any] | None = usage
        self._activities: tuple[AgentActivity, ...] = (
            tuple(activities) if activities is not None else ()
        )
        self._clear_session: bool = clear_session

    @property
    def kind(self) -> TurnFailure:
        return self._kind

    @property
    def resets_at(self) -> str | None:
        return self._resets_at

    @property
    def cost(self) -> float:
        return self._cost

    @property
    def usage(self) -> dict[str, Any] | None:
        return self._usage

    @property
    def activities(self) -> tuple[AgentActivity, ...]:
        return self._activities

    @property
    def clear_session(self) -> bool:
        return self._clear_session

    def with_context(
        self,
        *,
        extra_cost: float = 0.0,
        prefix_activities: Sequence[AgentActivity] = (),
        clear_session: bool | None = None,
    ) -> "AgentRunError":
        """Return a new `AgentRunError` carrying accumulated cost/activities or `clear_session`."""
        return AgentRunError(
            str(self),
            kind=self._kind,
            resets_at=self._resets_at,
            cost=self._cost + extra_cost,
            activities=(*prefix_activities, *self._activities),
            usage=self._usage,
            clear_session=self._clear_session if clear_session is None else clear_session,
        )


@dataclass(frozen=True)
class AgentOutput:
    total_cost: float
    session_id: str
    status: AgentQueryStatus
    summary: str
    activities: list[AgentActivity] = field(default_factory=list)
    # The username to ask and what to ask, when the status is ASK.
    ask_to: str | None = None
    question: str | None = None
    usage: dict[str, Any] | None = None

    @classmethod
    def decode(
        cls,
        output: dict[str, object],
        query: AgentQuery,
        session_id: str,
        total_cost: float,
        activities: list[AgentActivity],
        usage: dict[str, Any] | None = None,
    ) -> "AgentOutput":
        """The structured output as a domain value; InvalidAgentOutput when it isn't one."""
        raw_status: object = output.get("status")
        raw_summary: object = output.get("summary")
        if not isinstance(raw_summary, str) or not raw_summary.strip():
            raise InvalidAgentOutput(f"summary must be a non-empty string, got {raw_summary!r}")
        status: AgentQueryStatus | None = next(
            (s for s in query.allowed if s.value == raw_status), None
        )
        if status is None:
            allowed: str = ", ".join(s.value for s in query.allowed)
            raise InvalidAgentOutput(f"status must be one of {allowed}, got {raw_status!r}")
        ask_to: str | None = None
        question: str | None = None
        if status is AgentQueryStatus.ASK:
            raw_to: object = output.get("ask_to")
            raw_question: object = output.get("question")
            if not isinstance(raw_to, str) or not raw_to.strip():
                raise InvalidAgentOutput("an ask needs ask_to, the username to ask")
            if not isinstance(raw_question, str) or not raw_question.strip():
                raise InvalidAgentOutput("an ask needs a question")
            ask_to, question = raw_to.strip(), raw_question.strip()
        return cls(
            total_cost=total_cost,
            session_id=session_id,
            status=status,
            summary=raw_summary.strip(),
            activities=activities,
            ask_to=ask_to,
            question=question,
            usage=usage,
        )


@dataclass(frozen=True)
class DaemonWorkRequest:
    """A running work request addressed to an agent, as seen through the daemon control plane."""

    id: int
    ticket_id: int
    stop_requested_by: str | None = None
    from_actor_id: int | None = None


@dataclass(frozen=True)
class CurrentTurn:
    """The request an agent's worker is serving right now, and since when. Held in memory by
    the worker only while the turn runs."""

    request: DaemonWorkRequest
    started_at: str
    ticket_key: str | None = None


_EMPTY_GATE_REFUSALS: Mapping[ClientGate, GateRefusal] = MappingProxyType({})


@dataclass(frozen=True)
class TurnContract:
    """Post-turn client gates and actions for one turn, derived from its TransitionRow."""

    client_gates: tuple[ClientGate, ...] = ()
    client_actions: tuple[ClientAction, ...] = ()
    on_refusal: GateRefusal = GateRefusal.RETRY
    approver_roles: tuple[Role, ...] = ()
    gate_refusals: Mapping[ClientGate, GateRefusal] = _EMPTY_GATE_REFUSALS

    def __post_init__(self) -> None:
        object.__setattr__(self, "gate_refusals", MappingProxyType(dict(self.gate_refusals)))

    def refusal_for(self, gate: ClientGate | None) -> GateRefusal:
        """Return the refusal action for `gate`, falling back to `on_refusal`."""
        if gate is None:
            return self.on_refusal
        return self.gate_refusals.get(gate, self.on_refusal)


@dataclass(frozen=True)
class TurnBundle:
    """Everything the worker needs to run one turn after the control plane has claimed it."""

    request_id: int
    ticket_id: int
    ticket_key: str
    ticket_status: TicketStatus
    prompt: str
    allowed_outputs: list[AgentQueryStatus]
    session_id: str | None
    turn_time_limit_min: int
    contract: TurnContract = field(default_factory=TurnContract)
    # The ticket's on-demand skills for the role of the agent the turn belongs to.
    skills: list[str] = field(default_factory=list)


class StartTurnOutcome(StrEnum):
    """What happened when the worker asked the control plane to start a turn."""

    STARTED = "started"
    # The work request was already closed before this turn started.
    CLOSED = "closed"
    # Another request on this ticket's stack is currently running; wait for it to finish.
    BLOCKED = "blocked"
    # The ticket's spend or turn limit is reached; the control plane escalated it to MasterDesk.
    OVER_BUDGET = "over_budget"
    # The ticket's workflow stage gives this role no allowed output; the request was closed.
    NO_ALLOWED_OUTPUTS = "no_allowed_outputs"
    # The agent is already busy on another work request; retry after `retry_after_seconds`.
    AGENT_BUSY = "agent_busy"


@dataclass(frozen=True)
class StartTurnResult:
    outcome: StartTurnOutcome
    turn: TurnBundle | None = None
    retry_after_seconds: float | None = None


@dataclass(frozen=True)
class TurnResult:
    """What a finished turn sends back to the control plane to apply to the board."""

    session_id: str
    total_cost_usd: float
    status: AgentQueryStatus
    summary: str
    activities: list[AgentActivity] = field(default_factory=list)
    ask_to: str | None = None
    question: str | None = None
    give_up_if_refused: bool = False
    usage: dict[str, Any] | None = None


class CompleteTurnOutcome(StrEnum):
    """What the control plane did with a finished turn."""

    APPLIED = "applied"
    # The request was already closed when the worker retried D4; no duplicate transition.
    ALREADY_APPLIED = "already_applied"
    # The request was stopped/cancelled while the turn was in flight; cost and session still saved.
    DISCARDED = "discarded"
    # The agent asked a question the board refused (unknown teammate, self-ask, round limit).
    ASK_REFUSED = "ask_refused"


@dataclass(frozen=True)
class CompleteTurnResult:
    outcome: CompleteTurnOutcome
    refused_reason: str | None = None


@dataclass(frozen=True)
class TurnFailureReport:
    """Why a turn failed, reported by the worker to the control plane so the board can record the
    cost, clear a dead session, release the agent from busy, and escalate when retries are spent."""

    kind: TurnFailure
    message: str
    cost_usd: float = 0.0
    activities: list[AgentActivity] = field(default_factory=list)
    clear_session: bool = False
    give_up: bool = False
    give_up_reason: str | None = None
    usage: dict[str, Any] | None = None


@dataclass(frozen=True)
class AgentManifest:
    """Runtime configuration and key status of an agent for agent-manager provisioning."""

    actor_id: int
    username: str
    role: Role
    provider: AgentProvider
    model: str
    permission_mode: str
    effort: str
    allowed_tools: list[str]
    disallowed_tools: list[str]
    status: AgentStatus
    archived_at: str | None
    has_keys: bool
    active_key_fingerprints: list[str]
    # The agent's opening prompt template, never empty.
    opening_prompt: str
    core_skills: list[str] = field(default_factory=list)  # loaded every session after role skill
    agents_md: str = ""  # text of the agent's AGENTS.md; empty when none
    protocol_skill: str = ""  # server-served per-role taskmill-protocol SKILL.md; empty when none


@dataclass(frozen=True)
class RegisterKeyResult:
    """Result of registering an agent key through the manager control plane."""

    id: int
    fingerprint: str
    created_at: str
    revoked_at: str | None = None


class ManagerEventKind(StrEnum):
    FLEET_CHANGED = "fleet_changed"
    WORK_CHANGED = "work_changed"
    TICKET_CLOSED = "ticket_closed"


@dataclass(frozen=True)
class ManagerEvent:
    """An event emitted over the agent-manager SSE stream."""

    kind: ManagerEventKind
    actor_id: int | None = None
    ticket_key: str | None = None


@dataclass(frozen=True)
class GithubApp:
    """The GitHub App an agent role acts as: its id and where its private key is."""

    app_id: int
    key_path: str


@dataclass(frozen=True)
class TicketPrState:
    pr_url: str | None = None
    auto_merge_permitted: bool = False
