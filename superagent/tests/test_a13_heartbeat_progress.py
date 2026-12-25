"""A13: heartbeat and progress are three clocks that never impersonate.

Review §4.4 keeps ``last_contact_at`` (the bridge RPC returned),
``last_progress_at`` (something new happened) and ``last_beat_at`` (the worker
says it is alive, with an increasing sequence) apart.  A stall verdict may only
be based on progress; contact only says the bridge is reachable.

The bug this file pins down: the loop used to advance the heartbeat whenever a
probe returned ``report is None``.  A bridge that kept answering "nothing new"
therefore refreshed the single clock forever and an executor that had stopped
working was never surfaced.
"""

from __future__ import annotations

import pytest

from xys_superagent.app.loop import Loop
from xys_superagent.core.heartbeat import (
    DEFAULT_STALL_AFTER_S,
    HeartbeatPolicy,
    Liveness,
    beat_live,
    progress_overdue,
    progress_stalled,
)
from xys_superagent.core.ticket import Mandate, Ticket
from xys_superagent.core.types import (
    REPORT_PROGRESS,
    REPORT_WAITING,
    Delivery,
    Report,
    Stage,
)

from conftest import FakeExecutor, ScriptedSource, make_app, make_event


class Clock:
    """A mutable clock, so a 45-minute window is a few microseconds."""

    def __init__(self, now: float) -> None:
        self.now = float(now)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += float(seconds)
        return self.now


class ProbeFails(FakeExecutor):
    """Hand-off works; the probe RPC fails while ``fail`` is set."""

    def __init__(self) -> None:
        super().__init__()
        self.fail = False

    def deliver(self, assignment: str, message) -> Delivery:  # noqa: ANN001
        if message.intent == "probe" and self.fail:
            raise RuntimeError("bridge unreachable: connection refused")
        return super().deliver(assignment, message)


def _dispatched(store, clock, executor=None):
    """One ticket, already handed off, with a clock we control."""

    source = ScriptedSource([make_event("e1", workspace="demo", thread="thread-1")])
    executor = executor if executor is not None else FakeExecutor()
    app = make_app(store, {"s": source}, executor, clock=clock)
    loop = Loop(app)
    loop.pass_once()
    ticket = next(iter(loop.tickets.values()))
    assert ticket.assignment, "the fixture must reach hand_off"
    return loop, ticket, executor


def _records(store, kind: str):
    return [record for record in store.since(None) if record.kind == kind]


# -- the policy keeps its published number ----------------------------------


def test_ta13_stall_threshold_default_is_still_1800():
    """The bug was an empty reply refreshing the clock, not the number."""

    assert DEFAULT_STALL_AFTER_S == 1800.0
    assert HeartbeatPolicy().stall_after_s == 1800.0


def test_ta13_three_clocks_are_structurally_separate():
    empty = Liveness()
    assert empty.last_contact_at is None
    assert empty.last_progress_at is None
    assert empty.last_beat_at is None

    contacted = empty.contacted(100.0)
    assert contacted.last_contact_at == 100.0
    assert contacted.last_progress_at is None  # a reply is not progress
    assert contacted.last_beat_at is None  # nor a worker beat

    progressed = contacted.progressed(200.0)
    assert progressed.last_progress_at == 200.0
    assert progressed.last_contact_at == 100.0  # untouched

    beat = progressed.beat(300.0, 1)
    assert beat is not None
    assert beat.last_beat_at == 300.0
    assert beat.last_progress_at == 200.0  # a beat is not progress

    # Only a strictly increasing sequence is a new beat.
    assert beat.beat(301.0, 1) is None
    assert beat.beat(301.0, 0) is None
    with pytest.raises(ValueError):
        beat.beat(301.0, "second")


def test_ta13_a_live_beat_defers_the_verdict_but_an_old_one_does_not():
    now = 10_000.0
    policy = HeartbeatPolicy()  # beat window 30 s * 3 misses = 90 s
    old_progress = now - 40 * 60  # 40 minutes without progress
    assert progress_stalled(old_progress, now - 30, now, policy) is False
    assert progress_stalled(old_progress, now - 10_000, now, policy) is True
    assert beat_live(None, now, policy) is False  # no beats wired: unknown
    assert progress_overdue(old_progress, None, now, policy) is True
    assert progress_stalled(None, None, now, policy) is False  # not started


# -- T-A13-1 ---------------------------------------------------------------


def test_ta13_1_ten_identical_empty_replies_are_contact_only(store):
    """Ten probes answered with the same empty reply: contact only, one alarm."""

    clock = Clock(1_000.0)
    loop, ticket, _ = _dispatched(store, clock)
    progress_at_start = ticket.last_progress_at
    assert progress_at_start == 1_000.0

    for pass_number in range(1, 11):
        clock.advance(60.0)
        loop.pass_once()
        # The RPC came back every time: contact moves forward, every time.
        assert ticket.last_contact_at == 1_060.0 + (pass_number - 1) * 60.0

    assert ticket.last_contact_at == 1_600.0
    assert ticket.last_progress_at == progress_at_start  # never moved
    assert ticket.last_beat_at is None  # the probe is not a worker beat
    assert ticket.stalled is False  # 10 minutes < 30-minute stall threshold
    assert ticket.progress_alarm is True

    alarms = _records(store, "no_progress")
    assert len(alarms) == 1, [record.payload for record in alarms]
    # The alarm remembers the contact it saw at that moment (the 4th probe),
    # which is itself proof that contact had been moving all along.
    assert alarms[0].payload["last_contact_at"] == 1_240.0
    assert alarms[0].payload["last_progress_at"] == progress_at_start


def test_ta13_1_identical_non_empty_reports_are_contact_only(store):
    """Same trap with a report object: same words are not new progress."""

    clock = Clock(1_000.0)
    loop, ticket, executor = _dispatched(store, clock)
    # The first report is genuinely new information, so it earns one revision;
    # the five identical repeats after it must earn nothing.
    executor.reports[ticket.assignment] = [
        Report(status=REPORT_PROGRESS, summary="still compiling", at=clock.now)
        for _ in range(6)
    ]
    clock.advance(60.0)
    loop.pass_once()
    progress_at_start = ticket.last_progress_at
    seq_at_start = ticket.report_seq

    for _ in range(5):
        clock.advance(60.0)
        loop.pass_once()

    assert ticket.last_progress_at == progress_at_start
    assert ticket.report_seq == seq_at_start  # no new revision either
    assert len(_records(store, "no_progress")) == 1


# -- T-A13-2 ---------------------------------------------------------------


def test_ta13_2_a_state_change_moves_progress_and_recovers_once(store):
    clock = Clock(1_000.0)
    loop, ticket, executor = _dispatched(store, clock)
    for _ in range(4):  # 4 minutes of "nothing new" earns the reminder
        clock.advance(60.0)
        loop.pass_once()
    assert ticket.progress_alarm is True
    assert len(_records(store, "no_progress")) == 1

    new_report = Report(
        status=REPORT_PROGRESS,
        summary="block 3 committed",
        segments_done=3,
        at=clock.now,
    )
    executor.reports[ticket.assignment] = [new_report]
    clock.advance(5.0)
    loop.pass_once()

    assert ticket.last_progress_at == clock.now
    assert ticket.last_contact_at == clock.now
    assert ticket.last_report is not None
    assert ticket.last_report.segments_done == 3
    assert ticket.progress_alarm is False
    assert ticket.stalled is False
    recovered = _records(store, "progress_recovered")
    assert len(recovered) == 1
    assert recovered[0].payload["reason"] == "progress"


# -- T-A13-3 ---------------------------------------------------------------


def test_ta13_3_forty_minute_compile_with_beats_is_not_stalled(store):
    clock = Clock(1_000.0)
    loop, ticket, _ = _dispatched(store, clock)
    progress_at_start = ticket.last_progress_at

    seq = 0
    for _ in range(9):  # 9 * 300 s = 45 min, past the 1800 s threshold
        clock.advance(300.0)
        seq += 1
        assert loop.note_worker_beat(ticket.id, seq) is True
        loop.pass_once()  # the compile emits no report and no progress
        assert ticket.stalled is False
        assert ticket.stage is Stage.WORKING

    assert clock.now - progress_at_start > HeartbeatPolicy().stall_after_s
    assert ticket.last_beat_at == clock.now
    # The beats never faked progress, they only kept the worker alive.
    assert ticket.last_progress_at == progress_at_start
    assert _records(store, "no_progress") == []
    assert _records(store, "stall") == []


def test_ta13_3_a_stale_beat_sequence_does_not_extend_liveness(store):
    clock = Clock(1_000.0)
    loop, ticket, _ = _dispatched(store, clock)
    assert loop.note_worker_beat(ticket.id, 2) is True
    accepted_at = ticket.last_beat_at

    clock.advance(50.0)
    assert loop.note_worker_beat(ticket.id, 2) is False
    assert loop.note_worker_beat(ticket.id, 1) is False
    assert ticket.last_beat_at == accepted_at

    clock.advance(50.0)
    assert loop.note_worker_beat(ticket.id, 3) is True
    assert ticket.last_beat_at == clock.now


# -- T-A13-4 ---------------------------------------------------------------


def test_ta13_4_waiting_for_a_person_sixty_minutes_is_exempt(store):
    clock = Clock(1_000.0)
    loop, ticket, executor = _dispatched(store, clock)
    for _ in range(4):  # four minutes of "nothing new" earns one reminder
        clock.advance(60.0)
        loop.pass_once()
    assert len(_records(store, "no_progress")) == 1

    # The executor asks a question: a state change (progress) that closes the
    # reminder, and the progress clock then pauses while a person decides.
    executor.reports[ticket.assignment] = [
        Report(status=REPORT_WAITING, summary="apply the schema change?", at=clock.now)
    ]
    clock.advance(5.0)
    loop.pass_once()
    assert ticket.stage is Stage.WAITING_ANSWER
    assert ticket.pending_question
    assert ticket.progress_alarm is False
    recovered = _records(store, "progress_recovered")
    assert len(recovered) == 1
    assert recovered[0].payload["reason"] == "waiting_for_person"

    progress_mark = ticket.last_progress_at
    for _ in range(6):  # 6 * 600 s = 60 min with nobody answering
        clock.advance(600.0)
        loop.pass_once()
        assert ticket.stage is Stage.WAITING_ANSWER

    assert ticket.stalled is False
    assert ticket.progress_alarm is False
    assert ticket.last_progress_at == progress_mark
    assert len(_records(store, "no_progress")) == 1  # still the same one
    assert _records(store, "stall") == []
    # Contact still advanced: the bridge is fine, the person is the wait.
    assert ticket.last_contact_at == clock.now


def test_ta13_silence_past_the_threshold_escalates_exactly_once(store):
    clock = Clock(1_000.0)
    loop, ticket, _ = _dispatched(store, clock)
    progress_mark = ticket.last_progress_at

    for _ in range(40):  # 40 minutes of contact with no progress and no beat
        clock.advance(60.0)
        loop.pass_once()

    assert ticket.stalled is True
    assert ticket.stage is Stage.BLOCKED
    assert ticket.last_progress_at == progress_mark
    stalls = _records(store, "stall")
    assert len(stalls) == 1, [record.payload for record in stalls]
    assert len(_records(store, "no_progress")) == 1
    assert _records(store, "progress_recovered") == []  # escalation, not recovery


# -- alarms are idempotent, and one recovery line closes the episode --------


def test_ta13_bridge_alarm_fires_once_and_recovers_once(store):
    clock = Clock(1_000.0)
    executor = ProbeFails()
    loop, ticket, _ = _dispatched(store, clock, executor)
    progress_mark = ticket.last_progress_at

    executor.fail = True
    for _ in range(5):  # default policy alarms after 3 consecutive misses
        clock.advance(5.0)
        loop.pass_once()

    assert ticket.last_contact_at == 1_000.0  # a failed probe is not contact
    assert ticket.last_progress_at == progress_mark
    unreachable = _records(store, "bridge_unreachable")
    assert len(unreachable) == 1, [record.payload for record in unreachable]
    assert ticket.bridge_alarm is True

    executor.fail = False
    clock.advance(5.0)
    loop.pass_once()
    assert ticket.bridge_alarm is False
    assert len(_records(store, "bridge_recovered")) == 1
    assert ticket.last_contact_at == clock.now


def test_ta13_restart_does_not_repeat_the_reminder(store):
    clock = Clock(1_000.0)
    loop, ticket, _ = _dispatched(store, clock)
    for _ in range(5):
        clock.advance(60.0)
        loop.pass_once()
    assert len(_records(store, "no_progress")) == 1

    # A second Loop over the same ledger is the restart path.
    restarted_source = ScriptedSource([])
    restarted = Loop(
        make_app(store, {"s": restarted_source}, FakeExecutor(), clock=clock)
    )
    restored = restarted.tickets[ticket.id]
    assert restored.progress_alarm is True
    assert restored.last_progress_at == ticket.last_progress_at

    clock.advance(60.0)
    restarted.pass_once()
    assert len(_records(store, "no_progress")) == 1  # still one
    assert restored.stalled is False


# -- the old single clock keeps its old ledger working ----------------------


def test_ta13_old_ticket_payload_migrates_heartbeat_at_to_progress():
    ticket = Ticket(
        id="legacy",
        key="file:legacy",
        source_id="file",
        external_id="legacy",
        workspace="demo",
        mandate=Mandate(scope_paths=("src",)),
    )
    payload = ticket.to_dict()
    payload.pop("liveness")
    payload["heartbeat_at"] = 1234.0
    restored = Ticket.from_dict(payload)
    assert restored.last_progress_at == 1234.0
    assert restored.last_contact_at is None
    assert restored.last_beat_at is None
