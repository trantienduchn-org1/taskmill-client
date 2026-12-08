from taskmill_client.core.domain.actor import Role
from taskmill_client.core.domain.harness import (
    AgentActivity,
    AgentQueryStatus,
    ClientAction,
    ClientGate,
    CompleteTurnOutcome,
    CompleteTurnResult,
    DaemonWorkRequest,
    GateRefusal,
    StartTurnOutcome,
    StartTurnResult,
    TicketPrState,
    TurnBundle,
    TurnContract,
    TurnFailureReport,
    TurnResult,
)
from taskmill_client.core.domain.ticket import TicketStatus
from taskmill_client.core.port.daemon_control_plane import DaemonControlPlane
from taskmill_client.infra.harness.http_control_plane import HttpControlPlane
from taskmill_client.pkg.skills import validate_skill_names


class HttpDaemonControlPlane(HttpControlPlane, DaemonControlPlane):
    """Remote HTTP adapter for `DaemonControlPlane` (D1..D5 of ADR 0016)."""

    async def list_requests(self) -> list[DaemonWorkRequest]:
        resp = await self._request("GET", "/api/agent-daemon/requests")
        data = resp.json()
        return [
            DaemonWorkRequest(
                id=r["id"],
                ticket_id=r["ticket_id"],
                stop_requested_by=r.get("stop_requested_by"),
                from_actor_id=r.get("from_actor_id"),
            )
            for r in data.get("requests", [])
        ]

    async def start_turn(self, request_id: int, announce_waiting: bool = False) -> StartTurnResult:
        resp = await self._request(
            "POST",
            f"/api/agent-daemon/requests/{request_id}/start",
            json={"announce_waiting": announce_waiting},
        )
        data = resp.json()
        turn_data = data.get("turn")
        turn_bundle: TurnBundle | None = None
        if turn_data is not None:
            raw_contract = turn_data.get("contract") or {}
            raw_gate_refusals = raw_contract.get("gate_refusals")
            if raw_gate_refusals is None:
                gate_refusals: dict[ClientGate, GateRefusal] = {}
            elif isinstance(raw_gate_refusals, dict):
                gate_refusals = {
                    ClientGate(k): GateRefusal(v) for k, v in raw_gate_refusals.items()
                }
            else:
                raise ValueError(
                    "gate_refusals must be a mapping or null, "
                    f"got {type(raw_gate_refusals).__name__}"
                )
            contract = TurnContract(
                client_gates=tuple(ClientGate(g) for g in raw_contract.get("client_gates", [])),
                client_actions=tuple(
                    ClientAction(a) for a in raw_contract.get("client_actions", [])
                ),
                approver_roles=tuple(Role(r) for r in raw_contract.get("approver_roles", [])),
                on_refusal=GateRefusal(raw_contract.get("on_refusal", GateRefusal.RETRY.value)),
                gate_refusals=gate_refusals,
            )
            skills = validate_skill_names(turn_data.get("skills", []))
            turn_bundle = TurnBundle(
                request_id=turn_data["request_id"],
                ticket_id=turn_data["ticket_id"],
                ticket_key=turn_data["ticket_key"],
                ticket_status=TicketStatus(turn_data["ticket_status"]),
                prompt=turn_data["prompt"],
                allowed_outputs=[AgentQueryStatus(s) for s in turn_data["allowed_outputs"]],
                session_id=turn_data.get("session_id"),
                turn_time_limit_min=turn_data.get("turn_time_limit_min", 30),
                contract=contract,
                skills=skills,
            )
        return StartTurnResult(
            outcome=StartTurnOutcome(data["outcome"]),
            turn=turn_bundle,
            retry_after_seconds=data.get("retry_after_seconds"),
        )

    async def record_activity(
        self, request_id: int, step_index: int, activity: AgentActivity
    ) -> None:
        await self._request(
            "POST",
            f"/api/agent-daemon/requests/{request_id}/activity",
            json={"steps": [{"type": activity.type, "text": activity.content}]},
        )

    @staticmethod
    def _activity_body(activity: AgentActivity) -> dict[str, str]:
        return {
            "type": activity.type,
            "content": activity.content,
            "created_at": activity.created_at,
        }

    async def complete_turn(self, request_id: int, result: TurnResult) -> CompleteTurnResult:
        body = {
            "session_id": result.session_id,
            "total_cost_usd": result.total_cost_usd,
            "status": result.status.value,
            "summary": result.summary,
            "ask_to": result.ask_to,
            "question": result.question,
            "activities": [self._activity_body(a) for a in result.activities],
            "give_up_if_refused": result.give_up_if_refused,
            "usage": result.usage,
        }
        resp = await self._request(
            "POST", f"/api/agent-daemon/requests/{request_id}/result", json=body
        )
        data = resp.json()
        return CompleteTurnResult(
            outcome=CompleteTurnOutcome(data["outcome"]),
            refused_reason=data.get("refused_reason"),
        )

    async def fail_turn(self, request_id: int, failure: TurnFailureReport) -> None:
        body = {
            "kind": failure.kind.value,
            "message": failure.message,
            "cost_usd": failure.cost_usd,
            "activities": [self._activity_body(a) for a in failure.activities],
            "clear_session": failure.clear_session,
            "give_up": failure.give_up,
            "give_up_reason": failure.give_up_reason,
            "usage": failure.usage,
        }
        await self._request("POST", f"/api/agent-daemon/requests/{request_id}/failure", json=body)

    async def heartbeat_turn(self, request_id: int) -> None:
        await self._request("POST", f"/api/agent-daemon/requests/{request_id}/heartbeat")

    async def get_ticket_pr_state(self, ticket_id: int) -> TicketPrState:
        resp = await self._request("GET", f"/api/agent-daemon/tickets/{ticket_id}/pr-url")
        data = resp.json()
        raw_pr_url = data.get("pr_url")
        pr_url: str | None = str(raw_pr_url) if isinstance(raw_pr_url, str) and raw_pr_url else None
        auto_merge_permitted: bool = data.get("auto_merge_permitted") is True
        return TicketPrState(pr_url=pr_url, auto_merge_permitted=auto_merge_permitted)

    async def get_ticket_pr_url(self, ticket_id: int) -> str | None:
        return (await self.get_ticket_pr_state(ticket_id)).pr_url
