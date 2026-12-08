from dataclasses import dataclass
from typing import Any

from taskmill_client.app.fa.api import JsonObject
from taskmill_client.core.domain.ticket import TicketStatus


@dataclass(frozen=True)
class PlanHolder:
    username: str
    role: str | None
    off: bool

    @classmethod
    def from_json(cls, raw: JsonObject) -> "PlanHolder":
        return cls(
            username=str(raw["username"]),
            role=str(raw["role"]) if raw.get("role") else None,
            off=bool(raw["off"]),
        )


@dataclass(frozen=True)
class PlanAsk:
    ticket_key: str
    request_id: int
    sender: str
    question: str
    answerable: bool = True
    kind: str | None = None

    @classmethod
    def from_json(cls, raw: JsonObject) -> "PlanAsk":
        raw_kind: Any = raw.get("kind")
        return cls(
            ticket_key=str(raw["ticket_key"]),
            request_id=int(raw["request_id"]),
            sender=str(raw["from"]),
            question=str(raw["question"]),
            answerable=bool(raw.get("answerable", True)),
            kind=str(raw_kind) if raw_kind else None,
        )


@dataclass(frozen=True)
class PlanComment:
    seq: int
    author: str
    role: str | None
    created_at: str
    body: str

    @classmethod
    def from_json(cls, raw: JsonObject) -> "PlanComment":
        return cls(
            seq=int(raw["seq"]),
            author=str(raw["author"]),
            role=str(raw["role"]) if raw.get("role") else None,
            created_at=str(raw["created_at"]),
            body=str(raw["body"]),
        )


@dataclass(frozen=True)
class PlanChild:
    key: str
    title: str
    status: str
    story_points: Any
    blocked_by: tuple[str, ...]
    outside_blockers: tuple[str, ...]
    work_type: str = ""

    @classmethod
    def from_json(cls, raw: JsonObject) -> "PlanChild":
        return cls(
            key=str(raw["key"]),
            title=str(raw["title"]),
            status=str(raw["status"]),
            story_points=raw["story_points"],
            blocked_by=tuple(str(b) for b in raw.get("blocked_by", ())),
            outside_blockers=tuple(str(b["key"]) for b in raw.get("outside_blockers", ())),
            work_type=str(raw.get("work_type", "")),
        )


@dataclass(frozen=True)
class Plan:
    key: str
    title: str
    status: str
    working: bool
    holder: PlanHolder | None
    children: tuple[PlanChild, ...]
    asks: tuple[PlanAsk, ...]
    comments: tuple[PlanComment, ...]

    @classmethod
    def from_json(cls, raw: JsonObject) -> "Plan":
        raw_holder: JsonObject | None = raw.get("holder")
        return cls(
            key=str(raw["key"]),
            title=str(raw["title"]),
            status=str(raw["status"]),
            working=bool(raw["working"]),
            holder=PlanHolder.from_json(raw_holder) if raw_holder is not None else None,
            children=tuple(PlanChild.from_json(c) for c in raw.get("children", ())),
            asks=tuple(PlanAsk.from_json(a) for a in raw.get("asks", ())),
            comments=tuple(PlanComment.from_json(c) for c in raw.get("comments", ())),
        )


def format_summary(plan: Plan, *, since_seq: int | None = None) -> str:
    """The short human reading of a plan."""
    working: str = f"working: {format_holder(plan.holder)}" if plan.holder else "idle"
    lines: list[str] = [f"{plan.key}  {plan.title}  [{plan.status}]  {working}"]
    lines += [_format_child(child) for child in plan.children]
    if not plan.children:
        lines.append("  (no tickets yet)")
    lines += [format_ask(ask) for ask in plan.asks]
    lines += _format_comments_section(plan.comments, since_seq=since_seq)
    return "\n".join(lines)


def _format_comments_section(
    comments: tuple[PlanComment, ...],
    *,
    since_seq: int | None,
) -> list[str]:
    if not comments:
        return []
    ordered: list[PlanComment] = sorted(comments, key=lambda c: c.seq)
    if since_seq is None:
        return ["Comments:", *[_format_comment(comment) for comment in ordered]]
    new_comments: list[PlanComment] = [c for c in ordered if c.seq > since_seq]
    if not new_comments:
        return [f"Comments: (no new comments; latest #{ordered[-1].seq})"]
    header: str = (
        f"Comments (since #{since_seq}):" if len(new_comments) < len(ordered) else "Comments:"
    )
    return [header, *[_format_comment(comment) for comment in new_comments]]


def format_holder(holder: PlanHolder) -> str:
    """Who holds the plan: `username (role)`, and `[off]` for an agent that is switched off."""
    role: str = f" ({holder.role})" if holder.role else ""
    return f"{holder.username}{role}{' [off]' if holder.off else ''}"


def _is_deliverable_open(child: PlanChild) -> bool:
    return child.work_type != "planning" and TicketStatus(child.status).is_workable()


def is_settled(plan: Plan) -> bool:
    """The squad lead is not working on the plan and no released deliverable ticket is open."""
    released_open: bool = any(_is_deliverable_open(child) for child in plan.children)
    return not plan.working and not released_open


def format_ask(ask: PlanAsk) -> str:
    tag: str = f" [{ask.kind}]" if ask.kind else ""
    if not ask.answerable:
        return f"HANDOFF{tag} {ask.ticket_key} from {ask.sender}: {ask.question}"
    return (
        f"ASK{tag} {ask.ticket_key} from {ask.sender}: {ask.question}\n"
        f"  answer with: taskmill-fa ask answer {ask.ticket_key} {ask.request_id} --text ..."
    )


HARNESS_SUPPORT_PREFIX: str = "HS-"


def waiting_outside(plan: Plan) -> list[PlanChild]:
    """The released deliverable children that wait on a ticket outside the plan: the same released
    test as `is_settled`, so a planning, Backlog or closed child never wakes the front agent."""
    return [
        child for child in plan.children if child.outside_blockers and _is_deliverable_open(child)
    ]


def has_harness_support_blocker(blocked: list[PlanChild]) -> bool:
    """True when any child in `blocked` waits on a harness-support (`HS-*`) ticket."""
    return any(
        blocker.upper().startswith(HARNESS_SUPPORT_PREFIX)
        for child in blocked
        for blocker in child.outside_blockers
    )


def format_blocked(child: PlanChild) -> str:
    """One line for a child from `waiting_outside`: the child and the blockers it waits on."""
    blockers: str = ", ".join(child.outside_blockers)
    return f"{child.key} blocked by {blockers}"


def _format_comment(comment: PlanComment) -> str:
    role: str = f" ({comment.role})" if comment.role else ""
    head: str = f"#{comment.seq} {comment.author}{role} {comment.created_at}"
    body: list[str] = [f"  {line}" for line in comment.body.splitlines()]
    return "\n".join([head, *body])


def _format_child(child: PlanChild) -> str:
    blockers: str = ", ".join(child.blocked_by)
    line: str = f"  {child.key}  {child.title}  [{child.status}]  points={child.story_points}"
    return f"{line}  blocked_by={blockers}" if blockers else line
