"""CU-43: abstract-check fixes -- queued liveness, structured errors, lease.

Three gaps from the abstract check:

* a ticket waiting in the executor's queue (``raw_status == "submitted"``) must
  not be judged stalled; the progress clock starts when execution is first
  observed (``working``);
* ``Report`` carries structured ``code``/``retryable`` and the ledger records
  them next to the free-text summary;
* the ledger has a single-writer loop lease in ``meta`` so a second loop is
  refused loudly instead of silently racing the first.
"""

from __future__ import annotations

import json

import pytest

from xys_superagent.adapters.exec_contactor import ContactorExecutor
from xys_superagent.app.loop import Loop
from xys_superagent.core.lease import LeaseHeld, LEASE_META_NAME
from xys_superagent.core.types import (
    REPORT_FAILED,
    REPORT_PROGRESS,
    Delivery,
    Report,
    Stage,
)

from conftest import FakeExecutor, ScriptedSource, make_app, make_event


class Clock:
    def __init__(self, now: float) -> None:
        self.now = float(now)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += float(seconds)
        return self.now


class RepeatingExecutor(FakeExecutor):
    """Probe always answers one report; ``state`` lets a test change it."""

    def __init__(self, report_factory) -> None:
        super().__init__()
        self.report_factory = report_factory

    def deliver(self, assignment: str, message) -> Delivery:
        if message.intent == "probe":
            return Delivery(True, "probe", self.report_factory())
        return super().deliver(assignment, message)


def _records(store, kind: str):
    return [record for record in store.since(None) if record.kind == kind]


def _dispatched(store, clock, executor, *, stall_after_s: float = 3000.0):
    source = ScriptedSource([make_event("e1", workspace="demo", thread="thread-1")])
    app = make_app(
        store,
        {"s": source},
        executor,
        clock=clock,
        stall_after_s=stall_after_s,
    )
    loop = Loop(app)
    loop.pass_once()
    ticket = next(iter(loop.tickets.values()))
    assert ticket.assignment, "the fixture must reach hand_off"
    return loop, ticket


# -- 1) liveness: queue time is not stall ------------------------------------


def test_cu43_submitted_queued_eighty_eight_minutes_is_not_stalled(store):
    clock = Clock(1_000.0)
    executor = RepeatingExecutor(
        lambda: Report(
            status=REPORT_PROGRESS,
            raw_status="submitted",
            summary="waiting in queue",
        )
    )
    loop, ticket = _dispatched(store, clock, executor, stall_after_s=3000.0)
    assert ticket.queued_at == 1_000.0
    assert ticket.started_at == 0.0
    assert ticket.has_started is False

    for _ in range(88):  # 88 * 60 s = 5280 s, well past stall_after_s
        clock.advance(60.0)
        loop.pass_once()

    assert clock.now - 1_000.0 == 5_280.0
    assert ticket.stalled is False
    assert ticket.stage is Stage.WORKING
    assert _records(store, "stall") == []
    assert _records(store, "no_progress") == []


def test_cu43_working_starts_the_clock_and_silence_past_threshold_stalls(store):
    clock = Clock(1_000.0)
    state = {"raw": "submitted"}

    def report() -> Report:
        return Report(
            status=REPORT_PROGRESS,
            raw_status=state["raw"],
            summary="same finding",  # deliberately unchanged across states
        )

    executor = RepeatingExecutor(report)
    loop, ticket = _dispatched(store, clock, executor, stall_after_s=3000.0)
    clock.advance(600.0)
    loop.pass_once()
    assert ticket.stalled is False

    state["raw"] = "working"
    clock.advance(10.0)
    loop.pass_once()
    started_at = clock.now
    assert ticket.started_at == started_at
    assert ticket.last_progress_at == started_at
    assert ticket.has_started is True

    # No further reports at all: silent past the threshold.
    executor.report_factory = lambda: None  # probe returns no report (contact)
    clock.advance(3_001.0)
    loop.pass_once()

    assert ticket.stalled is True
    assert ticket.stage is Stage.BLOCKED
    assert ticket.last_progress_at == started_at
    assert len(_records(store, "stall")) == 1


def test_cu43_identical_working_contact_does_not_change_stall_conclusion(store):
    clock = Clock(1_000.0)
    state = {"raw": "working"}
    executor = RepeatingExecutor(
        lambda: Report(
            status=REPORT_PROGRESS,
            raw_status=state["raw"],
            summary="still working",
        )
    )
    loop, ticket = _dispatched(store, clock, executor, stall_after_s=3000.0)
    progress_mark = ticket.last_progress_at
    assert progress_mark == 1_000.0

    for _ in range(51):  # 51 * 60 s = 3060 s > 3000 s threshold
        clock.advance(60.0)
        loop.pass_once()

    assert ticket.last_contact_at == clock.now  # contact advanced
    assert ticket.last_progress_at == progress_mark  # progress did not
    assert ticket.stalled is True
    assert len(_records(store, "stall")) == 1


def test_cu43_live_beat_still_defers_the_stall_after_working(store):
    clock = Clock(1_000.0)
    executor = RepeatingExecutor(
        lambda: Report(
            status=REPORT_PROGRESS,
            raw_status="working",
            summary="long compile",
        )
    )
    loop, ticket = _dispatched(store, clock, executor, stall_after_s=3000.0)
    progress_mark = ticket.last_progress_at

    seq = 0
    for _ in range(15):  # 15 * 300 s = 4500 s, past the 3000 s threshold
        clock.advance(300.0)
        seq += 1
        assert loop.note_worker_beat(ticket.id, seq) is True
        loop.pass_once()
        assert ticket.stalled is False

    assert clock.now - progress_mark > 3_000.0
    assert ticket.last_progress_at == progress_mark
    assert _records(store, "stall") == []

    # Beats stop; once the beat window lapses the stall fires.
    clock.advance(3_001.0)
    loop.pass_once()
    assert ticket.stalled is True


# -- 2) Report structured error model ----------------------------------------


def test_cu43_report_defaults_are_unchanged():
    report = Report()
    assert report.code == ""
    assert report.retryable is False


def test_cu43_contactor_maps_structured_error_into_report():
    executor = ContactorExecutor()
    report = executor._to_report(
        {
            "taskId": "t1",
            "state": "failed",
            "error": {
                "code": "backend_error",
                "message": "model endpoint failed",
                "retryable": True,
            },
        }
    )
    assert report.status == REPORT_FAILED
    assert report.summary == "model endpoint failed"
    assert report.code == "backend_error"
    assert report.retryable is True

    plain = executor._to_report({"taskId": "t2", "state": "working"})
    assert plain.code == ""
    assert plain.retryable is False

    as_string = executor._to_report(
        {
            "taskId": "t3",
            "state": "failed",
            "error": json.dumps(
                {"code": "timeout", "message": "slow", "retryable": False}
            ),
        }
    )
    assert as_string.code == "timeout"
    assert as_string.retryable is False


def test_cu43_failed_report_code_and_retryable_are_persisted(store):
    executor = FakeExecutor(
        {
            "A1": [
                Report(
                    status=REPORT_FAILED,
                    summary="backend exploded",
                    code="backend_error",
                    retryable=True,
                )
            ]
        }
    )
    source = ScriptedSource([make_event("e1")])
    loop = Loop(make_app(store, {"s": source}, executor))
    loop.pass_once()

    reports = _records(store, "report")
    assert len(reports) == 1
    payload = reports[0].payload
    assert payload["code"] == "backend_error"
    assert payload["retryable"] is True

    blocked = _records(store, "blocked_report")
    assert len(blocked) == 1
    assert blocked[0].payload["code"] == "backend_error"
    assert blocked[0].payload["retryable"] is True

    ticket = next(iter(loop.tickets.values()))
    assert ticket.blocked_reason == "backend exploded"
    assert ticket.last_report is not None
    assert ticket.last_report.code == "backend_error"
    assert ticket.last_report.retryable is True


# -- 3) single-writer loop lease ---------------------------------------------


def _lease_app(store, clock):
    app = make_app(store, {}, FakeExecutor(), clock=clock)
    app.config = {"app": {"single_writer": True}}
    return app


def test_cu43_second_loop_is_refused_while_lease_is_fresh(store):
    clock = Clock(1_000.0)
    app = _lease_app(store, clock)
    first = Loop(app, lease_owner="host:111")
    assert first is not None
    lease = json.loads(store.get_meta(LEASE_META_NAME))
    assert lease["owner"] == "host:111"
    assert lease["acquired_at"] == 1_000.0
    assert lease["heartbeat_at"] == 1_000.0

    with pytest.raises(LeaseHeld) as caught:
        Loop(app, lease_owner="host:222")
    assert "host:111" in str(caught.value)
    # The first owner's lease was not silently stolen.
    assert json.loads(store.get_meta(LEASE_META_NAME))["owner"] == "host:111"


def test_cu43_expired_lease_can_be_taken_over(store):
    clock = Clock(1_000.0)
    app = _lease_app(store, clock)
    first = Loop(app, lease_owner="host:111")

    clock.advance(61.0)  # heartbeat is 61 s old > 60 s ttl
    second = Loop(app, lease_owner="host:222")
    lease = json.loads(store.get_meta(LEASE_META_NAME))
    assert lease["owner"] == "host:222"
    assert lease["acquired_at"] == clock.now
    assert lease["heartbeat_at"] == clock.now

    # The displaced owner may no longer write: its next pass refuses.
    with pytest.raises(LeaseHeld):
        first.pass_once()
    assert second._writer_lease is not None


def test_cu43_released_lease_can_be_acquired_again(store):
    clock = Clock(1_000.0)
    app = _lease_app(store, clock)
    first = Loop(app, lease_owner="host:111")
    assert first.release_writer_lease() is True
    assert store.get_meta(LEASE_META_NAME) is None

    second = Loop(app, lease_owner="host:222")
    assert json.loads(store.get_meta(LEASE_META_NAME))["owner"] == "host:222"
    # Same owner re-entering is a refresh, not a refusal.
    third = Loop(app, lease_owner="host:222")
    assert third._writer_lease is not None


def test_cu43_heartbeat_refreshes_each_pass(store):
    clock = Clock(1_000.0)
    app = _lease_app(store, clock)
    loop = Loop(app, lease_owner="host:111")
    clock.advance(10.0)
    loop.pass_once()
    lease = json.loads(store.get_meta(LEASE_META_NAME))
    assert lease["heartbeat_at"] == clock.now
    assert lease["acquired_at"] == 1_000.0


def test_cu43_single_writer_can_be_disabled_by_config(store):
    clock = Clock(1_000.0)
    app = make_app(store, {}, FakeExecutor(), clock=clock)
    app.config = {"app": {"single_writer": False}}
    Loop(app, lease_owner="host:111")
    Loop(app, lease_owner="host:222")
    assert store.get_meta(LEASE_META_NAME) is None
