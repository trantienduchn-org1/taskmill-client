from taskmill_client.core.domain.harness import DaemonWorkRequest
from taskmill_client.core.service.harness.request_tracker import RequestTracker


def test_next_due_skips_backed_off_requests_until_due() -> None:
    tracker = RequestTracker()
    req1 = DaemonWorkRequest(id=1, ticket_id=10)
    req2 = DaemonWorkRequest(id=2, ticket_id=20)

    tracker.schedule_retry(1, retry_at=100.0)
    assert tracker.is_due(1, now=50.0) is False
    assert tracker.next_due([req1, req2], now=50.0) == req2
    assert tracker.next_due([req1], now=50.0) is None
    assert tracker.soonest_retry_at(default=999.0) == 100.0

    assert tracker.next_due([req1, req2], now=100.0) == req1


def test_waiting_announcement_strikes_nudges_and_forget() -> None:
    tracker = RequestTracker()
    assert tracker.should_announce_waiting(1) is True

    tracker.mark_waiting(1, retry_at=20.0)
    assert tracker.should_announce_waiting(1) is False
    assert tracker.is_due(1, now=10.0) is False

    assert tracker.record_strike(1) == 1
    assert tracker.record_strike(1) == 2
    assert tracker.strikes_for(1) == 2
    tracker.set_nudge(1, "finish up")
    assert tracker.nudge_for(1) == "finish up"

    tracker.clear_strikes(1)
    assert tracker.strikes_for(1) == 0
    assert tracker.nudge_for(1) == "finish up"

    tracker.forget(1)
    assert tracker.should_announce_waiting(1) is True
    assert tracker.nudge_for(1) is None
    assert tracker.soonest_retry_at(default=50.0) == 50.0


def test_retain_prunes_only_ended_requests() -> None:
    tracker = RequestTracker()
    tracker.record_strike(1)
    tracker.record_strike(2)
    tracker.set_nudge(2, "keep")

    tracker.retain([2])

    assert tracker.strikes_for(1) == 0
    assert tracker.strikes_for(2) == 1
    assert tracker.nudge_for(2) == "keep"
