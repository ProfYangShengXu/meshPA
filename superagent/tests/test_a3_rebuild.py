"""A3: ``rebuild(events) -> Snapshot`` and the four section-4.3 crash windows.

Source: the architecture review's section 4.3 ("四个关键故障窗口", especially
windows 1 and 2) and section 9 ("观察 / 影子计算").  The old replay rebuilt only
the ticket snapshots; these tests pin the state function that also reconstructs
attempts, pending dispatch intents, held workspaces and cancellations.

The four assertions from the work order, one test each:

1. 未发意图仍待发  -- a committed ticket whose dispatch never happened is still
   pending, and the restart hands off exactly once.
2. 已发 attempt 不重复派 -- a dispatched attempt is in ``attempts`` and is never
   handed off a second time.
3. 取消不复活 -- a cancelled key stays cancelled even when a late snapshot of
   the old state is replayed.
4. 重建幂等 -- the same events rebuild an equal snapshot, and rebuilding writes
   nothing (no clock, no I/O).
"""

from __future__ import annotations

import json

import pytest

from xys_superagent.app.loop import Loop
from xys_superagent.core.rebuild import (
    ATTEMPT_DISPATCHED,
    ATTEMPT_DONE,
    Attempt,
    Snapshot,
    rebuild,
)
from xys_superagent.core.types import Record, Report, Stage

from conftest import FakeExecutor, ScriptedSource, make_app, make_event, ticket_fixture


def _canon(snapshot: Snapshot) -> str:
    return json.dumps(
        {
            "tickets": {
                ticket_id: ticket.to_dict()
                for ticket_id, ticket in snapshot.tickets.items()
            },
            "attempts": {
                key: [
                    attempt.ticket_id,
                    attempt.round,
                    attempt.dispatch_key,
                    attempt.assignment,
                    attempt.status,
                ]
                for key, attempt in snapshot.attempts.items()
            },
            "pending_dispatch": list(snapshot.pending_dispatch),
            "held_resources": dict(snapshot.held_resources),
            "cancelled_keys": sorted(snapshot.cancelled_keys),
        },
        sort_keys=True,
        ensure_ascii=False,
    )


# -- 1. window 1: ticket committed, dispatch not sent -------------------------


def test_a3_committed_but_undispatched_intent_is_still_pending(store):
    event = make_event("e1", thread="t1")
    executor = FakeExecutor()

    class CrashBeforeDispatch(Loop):
        def _dispatch(self, now, stats):
            raise RuntimeError("injected crash: pass committed, dispatch not sent")

    crashed = CrashBeforeDispatch(
        make_app(
            store,
            {"s": ScriptedSource([event])},
            executor,
            clock=lambda: 1000.0,
        )
    )
    with pytest.raises(RuntimeError):
        crashed.pass_once()

    snapshot = rebuild(store.since(None))
    assert len(snapshot.tickets) == 1
    ticket = next(iter(snapshot.tickets.values()))

    assert snapshot.attempts == {}, "nothing was handed to an executor"
    assert snapshot.pending_dispatch == (ticket.id,), (
        "the committed intent must survive the crash; otherwise the request is "
        "consumed and never dispatched"
    )

    # The intent is not merely reported: the restart still sends it, once.
    restarted = Loop(
        make_app(
            store,
            {"s": ScriptedSource([])},
            executor,
            clock=lambda: 1000.0,
        )
    )
    restarted.pass_once()
    assert len(executor.handed) == 1


# -- 2. window 2: attempt already dispatched ---------------------------------


def test_a3_dispatched_attempt_is_rebuilt_and_not_sent_again(store):
    waiting = ticket_fixture(
        id="t1",
        key="file:e1",
        workspace="demo",
        stage=Stage.WORKING,
        rounds=1,
        assignment="A1",
    )
    store.append(Record(key=waiting.key, kind="ticket", payload=waiting.to_dict()))

    snapshot = rebuild(store.since(None))
    assert snapshot.attempts["t1:r1"] == Attempt(
        ticket_id="t1",
        round=1,
        dispatch_key="t1:r1",
        assignment="A1",
        status=ATTEMPT_DISPATCHED,
    )
    assert snapshot.pending_dispatch == (), (
        "an attempt already in the ledger is not a pending dispatch; handing it "
        "off again is the duplicate the window describes"
    )
    assert snapshot.held_resources == {"demo": "t1"}, (
        "a working attempt holds its workspace across a restart"
    )

    executor = FakeExecutor()
    loop = Loop(
        make_app(
            store,
            {"s": ScriptedSource([])},
            executor,
            clock=lambda: 1000.0,
        )
    )
    loop.pass_once()

    assert executor.handed == [], "the rebuilt attempt must not be dispatched twice"
    assert loop.attempts["t1:r1"].assignment == "A1"
    assert loop.pending_dispatch == ()


# -- 3. window 4: a cancellation is sticky -----------------------------------


def test_a3_cancelled_key_is_not_revived_by_a_late_replay(store):
    original = ticket_fixture(
        id="t1",
        key="file:e1",
        workspace="demo",
        stage=Stage.QUEUED,
    )
    store.append(Record(key=original.key, kind="ticket", payload=original.to_dict()))
    store.append(
        Record(
            key="cancel:file:e1",
            kind="cancel",
            payload={"ticket_id": "t1", "key": "file:e1", "at": 1.0},
        )
    )
    # A redelivery/replay of the pre-cancel snapshot arrives after the cancel.
    store.append(Record(key=original.key, kind="ticket", payload=original.to_dict()))

    snapshot = rebuild(store.since(None))
    ticket = snapshot.tickets["t1"]
    assert ticket.done is True, "a late snapshot of the old state must not revive it"
    assert "file:e1" in snapshot.cancelled_keys
    assert "t1" in snapshot.cancelled_keys
    assert snapshot.pending_dispatch == (), "cancelled work is never a dispatch intent"

    executor = FakeExecutor()
    loop = Loop(
        make_app(
            store,
            {"s": ScriptedSource([])},
            executor,
            clock=lambda: 1000.0,
        )
    )
    loop.pass_once()

    assert executor.handed == [], "a cancelled ticket must not be dispatched again"
    assert loop._is_cancelled(loop.tickets["t1"]) is True
    assert loop.tickets["t1"].done is True


# -- 4. the rebuild is a pure, idempotent function ---------------------------


def test_a3_rebuild_is_idempotent_pure_and_matches_the_live_state(store):
    events = [
        make_event("e1", thread="t1"),
        make_event("e2", thread="t2", created_at=1001.0),
    ]
    executor = FakeExecutor({"A1": [Report(status="ready", summary="ok", at=1.0)]})
    app = make_app(
        store,
        {"s": ScriptedSource(events)},
        executor,
        clock=lambda: 1000.0,
    )
    loop = Loop(app)
    loop.pass_once()
    loop.pass_once()

    records = store.since(None)
    writes_before = store.count_records()

    first = rebuild(records)
    second = rebuild(records)

    assert first == second, "the same events must rebuild an equal snapshot"
    assert _canon(first) == _canon(second)
    assert store.count_records() == writes_before, (
        "rebuild is pure; it must not append a record or write the snapshot"
    )
    assert _canon(Snapshot(tickets=loop.tickets)) == _canon(
        Snapshot(tickets=first.tickets)
    ), "the replayed tickets must agree with the state the loop is using"
    by_external = {ticket.external_id: ticket.id for ticket in first.tickets.values()}
    assert first.attempts[f"{by_external['e2']}:r1"].status == ATTEMPT_DISPATCHED
    assert first.attempts[f"{by_external['e1']}:r1"].status == ATTEMPT_DONE


# -- 5. acceptance is sticky and is not a cancellation -----------------------


def test_a3_accept_sets_done_and_survives_a_late_waiting_snapshot(store):
    original = ticket_fixture(
        id="t1", key="file:e1", workspace="demo", stage=Stage.WAITING_REVIEW
    )
    store.append(Record(key=original.key, kind="ticket", payload=original.to_dict()))
    store.append(
        Record(
            key="accept:t1:1",
            kind="accept",
            payload={"ticket_id": "t1", "key": "file:e1", "at": 1.0},
        )
    )
    # A late snapshot of the waiting row arrives after the accept.
    store.append(Record(key=original.key, kind="ticket", payload=original.to_dict()))

    snapshot = rebuild(store.since(None))
    ticket = snapshot.tickets["t1"]
    assert ticket.done is True, "a late snapshot of the waiting state must not reopen it"
    assert "t1" in snapshot.accepted_keys and "file:e1" in snapshot.accepted_keys
    assert snapshot.cancelled_keys == frozenset(), "accept is not a cancellation"
    assert ticket.blocked_reason != "cancelled"

    executor = FakeExecutor()
    loop = Loop(
        make_app(
            store,
            {"s": ScriptedSource([])},
            executor,
            clock=lambda: 1000.0,
        )
    )
    loop.pass_once()
    assert executor.handed == [], "an accepted ticket must not be dispatched again"
    assert loop.tickets["t1"].done is True
