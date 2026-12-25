"""C12: idempotent replay -- the same input must not change durable state.

The probe behind these tests is `idempotent replay`: replaying the ledger,
restarting the process, or redelivering an event must not create a second
ticket, a second dispatch, a second notification, or a different state.  The
counter-cases carry the weight: a redelivery whose *body* changed is a conflict
and must be refused, not silently treated as the old request.
"""

from __future__ import annotations

import json
from pathlib import Path

from xys_superagent.adapters.outbox_file import FileOutbox
from xys_superagent.app.loop import Loop, replay_tickets, trigger_fingerprint
from xys_superagent.app.notify import Notifier
from xys_superagent.core.types import Report

from conftest import AlwaysSource, FakeExecutor, ScriptedSource, make_app, make_event


#: Poll-bookkeeping fields the loop deliberately does not persist on every
#: pass (CU-43 ledger slimming): a live in-memory ticket may hold a fresher
#: ``last_contact_at`` than its last snapshot.  Replay equality is about the
#: durable ticket state, not these read-side clocks.
_VOLATILE_TICKET_FIELDS = {
    "last_report": ("at",),
    "liveness": ("last_contact_at", "last_beat_at"),
}


def _stable_ticket(payload: dict) -> dict:
    stable = dict(payload)
    for name, fields in _VOLATILE_TICKET_FIELDS.items():
        value = payload.get(name)
        if isinstance(value, dict):
            stable[name] = {k: v for k, v in value.items() if k not in fields}
    return stable


def _canon(tickets) -> str:
    return json.dumps(
        {tid: _stable_ticket(ticket.to_dict()) for tid, ticket in tickets.items()},
        sort_keys=True,
        ensure_ascii=False,
    )


def _rejections(store) -> list[str]:
    return [row[0] for row in store._conn.execute("SELECT reason FROM rejections")]


def _outbox_names(directory: Path) -> list[str]:
    return sorted(path.name for path in directory.glob("*.json")) if directory.is_dir() else []


# -- replay of the ledger -----------------------------------------------------


def test_c12_replay_reconstructs_the_live_state_and_replays_twice(store):
    events = [make_event("e1", thread="t1"), make_event("e2", thread="t2", created_at=1001.0)]
    executor = FakeExecutor(
        {"A1": [Report(status="ready", summary="ok", at=1.0)]}
    )
    app = make_app(store, {"s": ScriptedSource(events)}, executor)
    loop = Loop(app)
    loop.pass_once()
    loop.pass_once()

    first = _canon(replay_tickets(store))
    assert first == _canon(loop.tickets), "replaying the ledger must equal the live state"
    assert _canon(replay_tickets(store)) == first, "replay must be idempotent"
    # The new contract pins the durable fields; a live poll clock may be newer
    # than the snapshot without counting as a replay difference.
    live = {tid: ticket.to_dict() for tid, ticket in loop.tickets.items()}
    replayed = {tid: ticket.to_dict() for tid, ticket in replay_tickets(store).items()}
    assert {tid: _stable_ticket(payload) for tid, payload in live.items()} == {
        tid: _stable_ticket(payload) for tid, payload in replayed.items()
    }


# -- redelivery ---------------------------------------------------------------


def test_c12_redelivery_of_the_same_body_creates_one_ticket(store):
    event = make_event("e1")
    loop = Loop(make_app(store, {"s": AlwaysSource(event)}, FakeExecutor()))
    loop.pass_once()

    again = Loop(make_app(store, {"s": AlwaysSource(event)}, FakeExecutor()))
    stats = again.pass_once()

    assert stats.duplicate_triggers == 1
    assert store.count_tickets() == 1
    assert _rejections(store) == [], "an identical retry is not a conflict"


def test_c12_redelivery_with_a_changed_body_is_refused_not_dropped(store):
    first = make_event("e1", text="please fix the parser")
    edited = make_event("e1", text="please fix the parser AND the lexer")
    Loop(make_app(store, {"s": AlwaysSource(first)}, FakeExecutor())).pass_once()

    stats = Loop(make_app(store, {"s": AlwaysSource(edited)}, FakeExecutor())).pass_once()

    assert stats.duplicate_triggers == 1
    assert store.count_tickets() == 1, "a changed body must not be a second ticket"
    assert _rejections(store) == ["duplicate_key_different_payload"], (
        "the same idempotency key with a different payload is a conflict; "
        "silently keeping the old text loses the edit"
    )


# -- restart ------------------------------------------------------------------


def test_c12_restart_does_not_duplicate_dispatch_or_notification(store, tmp_path):
    outbox = tmp_path / "outbox"
    events = [make_event("e1", thread="t1")]
    executor = FakeExecutor()
    app = make_app(store, {"s": ScriptedSource(events)}, executor, clock=lambda: 1000.0)
    app.notifier = Notifier(FileOutbox(outbox), None)
    first_loop = Loop(app)
    first_loop.pass_once()
    # settle: make the one dispatched ticket wait for a human
    executor.reports["A1"] = [Report(status="ready", summary="done", at=1.0)]
    first_loop.pass_once()

    names_before = _outbox_names(outbox)
    handed_before = len(executor.handed)
    tickets_before = store.count_tickets()
    state_before = _canon(first_loop.tickets)

    second_loop = Loop(app)  # process restart over the same ledger
    second_loop.pass_once()

    assert store.count_tickets() == tickets_before
    assert len(executor.handed) == handed_before, "a restart must not re-dispatch settled work"
    assert _outbox_names(outbox) == names_before, "a restart must not queue a second notice"
    assert _canon(second_loop.tickets) == state_before, "the replayed state must match"


# -- the crash window between commit and dispatch -----------------------------


def test_c12_crash_after_commit_before_dispatch_dispatches_once(store):
    executor = FakeExecutor()
    event = make_event("e1")

    class CrashBeforeDispatch(Loop):
        def _dispatch(self, now, stats):
            raise RuntimeError("injected crash: committed but not dispatched")

    crashed = CrashBeforeDispatch(make_app(store, {"s": ScriptedSource([event])}, executor))
    try:
        crashed.pass_once()
    except RuntimeError:
        pass
    assert store.count_tickets() == 1, "the pass (cursor + ticket) committed before dispatch"

    restarted = Loop(make_app(store, {"s": ScriptedSource([event])}, executor))
    restarted.pass_once()
    restarted.pass_once()

    assert store.count_tickets() == 1
    assert len(executor.handed) == 1, "exactly one dispatch, not zero and not two"


# -- the fingerprint itself ---------------------------------------------------


def test_c12_trigger_fingerprint_is_stable_and_content_sensitive():
    base = make_event("e1")
    assert trigger_fingerprint(base) == trigger_fingerprint(make_event("e1"))
    assert trigger_fingerprint(base) != trigger_fingerprint(make_event("e1", text="different"))
    assert trigger_fingerprint(base) != trigger_fingerprint(make_event("e1", workspace="other"))
    assert len(trigger_fingerprint(base)) == 64


def test_c12_fingerprint_ignores_the_ingest_time():
    # ``created_at`` is when the source read the event, not what it said.  The
    # GitHub source stamps it at read time, so a re-fetch of an unchanged issue
    # (a label change moves updatedAt) must not look like a new body.
    first = make_event("e1", created_at=1000.0)
    again = make_event("e1", created_at=2000.0)
    assert trigger_fingerprint(first) == trigger_fingerprint(again)


def test_c12_redelivery_with_a_new_ingest_time_is_not_a_conflict(store):
    first = make_event("e1", created_at=1000.0)
    again = make_event("e1", created_at=2000.0)
    Loop(make_app(store, {"s": AlwaysSource(first)}, FakeExecutor())).pass_once()

    stats = Loop(make_app(store, {"s": AlwaysSource(again)}, FakeExecutor())).pass_once()

    assert stats.duplicate_triggers == 1
    assert store.count_tickets() == 1
    assert _rejections(store) == [], "a re-read with a new ingest stamp is still the same event"


# -- duplicate record keys must not break the replay --------------------------


def test_c12_same_millisecond_pass_keys_do_not_break_replay(store):
    events = [make_event("e1", thread="t1"), make_event("e2", thread="t2", created_at=1001.0)]
    app = make_app(
        store, {"s": ScriptedSource(events, batch_size=1)}, FakeExecutor(), clock=lambda: 1000.0
    )
    loop = Loop(app)
    loop.pass_once()
    loop.pass_once()

    keys = [
        row[0]
        for row in store._conn.execute("SELECT key FROM records WHERE kind='pass' ORDER BY seq")
    ]
    assert keys == ["pass:1000000", "pass:1000000"], "the key can repeat under a coarse clock"
    assert _canon(replay_tickets(store)) == _canon(loop.tickets)


# -- a context (answer) message must survive the settlement crash window -----


def test_c12_context_reply_survives_a_crash_before_settle(store):
    from xys_superagent.core.types import Record, Stage

    from conftest import ticket_fixture

    waiting = ticket_fixture(
        id="t1", key="file:old", thread="T",
        stage=Stage.WAITING_ANSWER, pending_question="Q?", assignment="A1",
        assignment_done=True,
    )
    store.append(Record(key=waiting.key, kind="ticket", payload=waiting.to_dict()))
    answer = make_event("ans", thread="T", created_at=2.0)

    class CrashBeforeSettle(Loop):
        def _settle(self, now, stats):
            raise RuntimeError("injected crash: answer folded, snapshot not written")

    crashed = CrashBeforeSettle(make_app(store, {"s": AlwaysSource(answer)}, FakeExecutor()))
    try:
        crashed.pass_once()
    except RuntimeError:
        pass

    replayed = replay_tickets(store)["t1"]
    assert replayed.pending_question is None, "the persisted answer must be replayed"
    assert replayed.answered_since_report is True


# -- same-batch conflict: the store lookup never sees it, so `seen` must check --


class _OneBatchSource:
    """Returns its whole list on the first call and nothing afterwards."""

    source_id = "file"

    def __init__(self, triggers):
        self.triggers = list(triggers)
        self.errors = []
        self.replies = []
        self._served = False

    def next_batch(self, cursor):
        if self._served:
            return [], 1
        self._served = True
        return list(self.triggers), 1

    def acknowledge(self, cursor):
        return None

    def reply(self, trigger, note):
        self.replies.append((trigger, note))


def test_c12_same_batch_conflict_is_refused_not_dropped(store):
    original = make_event("e1", text="please fix the parser")
    edited = make_event("e1", text="please fix the parser AND the lexer")
    source = _OneBatchSource([original, edited])
    stats = Loop(make_app(store, {"s": source}, FakeExecutor())).pass_once()

    assert stats.duplicate_triggers == 1
    assert stats.rejected == 1, "the second body must be refused, not skipped by the seen-set"
    assert store.count_tickets() == 1
    assert _rejections(store) == ["duplicate_key_different_payload"]


# -- a malformed line is reported on the pass that saw it, not forever --------


def test_c12_source_errors_are_reported_once_not_every_pass(store, tmp_path):
    from xys_superagent.adapters.source_file import FileSource

    path = str(tmp_path / "events.jsonl")
    Path(path).write_text(
        '{"external_id": "bad", "actor": "alice"}\n'  # missing workspace
        + json.dumps(
            {"external_id": "e1", "actor": "alice", "text": "ok", "workspace": "demo",
             "mentions_agent": True, "thread": "t1"}
        )
        + "\n",
        encoding="utf-8",
    )
    app = make_app(
        store, {"s": FileSource(path, source_id="file")}, FakeExecutor(), clock=lambda: 1000.0
    )
    loop = Loop(app)
    loop.pass_once()
    loop.pass_once()
    loop.pass_once()

    rows = store._conn.execute(
        "SELECT COUNT(*) FROM records WHERE kind='source_event_error'"
    ).fetchone()[0]
    assert rows == 1, "one bad line is one durable error, not one per pass"
