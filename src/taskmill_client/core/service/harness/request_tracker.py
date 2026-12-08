from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace

from taskmill_client.core.domain.harness import DaemonWorkRequest


@dataclass(frozen=True)
class RequestState:
    """Per-request scheduling and failure state tracked by a worker."""

    retry_at: float | None = None
    strikes: int = 0
    nudge: str | None = None
    waiting_announced: bool = False


class RequestTracker:
    """Tracks per-request backoff, strikes, nudges, and blocker announcements in a single
    mapping keyed by `request_id`."""

    def __init__(self) -> None:
        self._states: dict[int, RequestState] = {}

    def state_of(self, request_id: int) -> RequestState:
        return self._states.get(request_id, RequestState())

    def is_due(self, request_id: int, now: float) -> bool:
        retry_at = self.state_of(request_id).retry_at
        return retry_at is None or retry_at <= now

    def next_due(
        self, running: Sequence[DaemonWorkRequest], now: float
    ) -> DaemonWorkRequest | None:
        return next((req for req in running if self.is_due(req.id, now)), None)

    def soonest_retry_at(self, default: float) -> float:
        due_times = [s.retry_at for s in self._states.values() if s.retry_at is not None]
        return min(due_times, default=default)

    def should_announce_waiting(self, request_id: int) -> bool:
        return not self.state_of(request_id).waiting_announced

    def mark_waiting(self, request_id: int, retry_at: float) -> None:
        self._states[request_id] = replace(
            self.state_of(request_id), waiting_announced=True, retry_at=retry_at
        )

    def schedule_retry(self, request_id: int, retry_at: float) -> None:
        self._states[request_id] = replace(self.state_of(request_id), retry_at=retry_at)

    def record_strike(self, request_id: int) -> int:
        current = self.state_of(request_id)
        updated = replace(current, strikes=current.strikes + 1)
        self._states[request_id] = updated
        return updated.strikes

    def strikes_for(self, request_id: int) -> int:
        return self.state_of(request_id).strikes

    def clear_strikes(self, request_id: int) -> None:
        if request_id in self._states:
            self._states[request_id] = replace(self._states[request_id], strikes=0)

    def set_nudge(self, request_id: int, nudge: str) -> None:
        self._states[request_id] = replace(self.state_of(request_id), nudge=nudge)

    def nudge_for(self, request_id: int) -> str | None:
        return self.state_of(request_id).nudge

    def forget(self, request_id: int) -> None:
        self._states.pop(request_id, None)

    def retain(self, active_request_ids: Iterable[int]) -> None:
        alive = set(active_request_ids)
        for request_id in set(self._states) - alive:
            self._states.pop(request_id, None)
