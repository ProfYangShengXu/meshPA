"""A43: ledger timeline -- blocked report dedupe, stage changes, report history.

Three timeline facts used to be missing or noisy in ``records``:

* every probe of an unchanged blocked/failed report wrote another
  ``blocked_report`` row (the production ledger was 82% these);
* a stage transition existed only as a derived field, never as an event;
* ``last_report`` overwrote earlier revisions, so intermediate reports were
  lost from the ledger.

These tests pin the deterministic keys and the "only on a real change" rule.
"""

from __future__ import annotations

from xys_superagent.app.loop import Loop
from xys_superagent.core.types import (
    REPORT_BLOCKED,
    REPORT_FAILED,
    REPORT_PROGRESS,
    Report,
    Stage,
)

from conftest import (
    FakeExecutor,
    ScriptedSource,
    make_app,
    make_event,
    ticket_fixture,
)


def _records(store, kind: str):
    return [record for record in store.since(None) if record.kind == kind]


def test_a43_repeated_blocked_report_is_recorded_once(store):
    same = Report(
        status=REPORT_BLOCKED,
        raw_status="blocked",
        summary="waiting for the bridge",
        at=1000.0,
    )
    executor = FakeExecutor({"A1": [same, Report(**{**same.__dict__, "at": 1004.0})]})
    source = ScriptedSource([make_event("e1")])
    loop = Loop(make_app(store, {"s": source}, executor, clock=lambda: 2000.0))

    loop.pass_once()
    loop.pass_once()

    blocked = _records(store, "blocked_report")
    assert len(blocked) == 1
    ticket = next(iter(loop.tickets.values()))
    assert ticket.report_seq == 1, "the second identical probe is not a new revision"
    assert blocked[0].key == f"blocked:{ticket.id}:r{ticket.rounds}:1"
    assert blocked[0].payload["ticket_id"] == ticket.id
    assert blocked[0].payload["status"] == REPORT_BLOCKED
    assert blocked[0].payload["summary"] == "waiting for the bridge"
    assert len(_records(store, "report")) == 1


def test_a43_repeated_failed_report_is_recorded_once(store):
    same = Report(status=REPORT_FAILED, summary="executor failed", at=1.0)
    executor = FakeExecutor({"A1": [same, Report(**{**same.__dict__, "at": 2.0})]})
    loop = Loop(
        make_app(store, {"s": ScriptedSource([make_event()])}, executor)
    )

    loop.pass_once()
    loop.pass_once()

    blocked = _records(store, "blocked_report")
    assert len(blocked) == 1
    assert blocked[0].payload["status"] == REPORT_FAILED


def test_a43_stage_change_is_recorded_once_with_from_and_to(store):
    app = make_app(store, {}, FakeExecutor())
    loop = Loop(app)
    ticket = ticket_fixture(id="t-stage")
    loop.tickets[ticket.id] = ticket

    loop._refresh_stage(ticket, Stage.WORKING, 100.0, "test")
    loop._refresh_stage(ticket, Stage.WORKING, 101.0, "test")

    changes = _records(store, "stage_changed")
    assert len(changes) == 1, "setting the same stage again writes nothing"
    record = changes[0]
    assert record.payload == {
        "ticket_id": "t-stage",
        "from": Stage.QUEUED.value,
        "to": Stage.WORKING.value,
        "at": 100.0,
        "round": 0,
        "reason": "test",
    }
    assert ticket.stage is Stage.WORKING


def test_a43_two_report_revisions_keep_both_originals(store):
    app = make_app(store, {}, FakeExecutor())
    loop = Loop(app)
    ticket = ticket_fixture(id="t-report")

    assert loop._note_report(
        ticket, Report(status=REPORT_PROGRESS, raw_status="running", summary="v1"), 10.0
    )
    # Repeating the same finding is contact, not a new archived report.
    assert not loop._note_report(
        ticket, Report(status=REPORT_PROGRESS, raw_status="running", summary="v1"), 11.0
    )
    assert loop._note_report(
        ticket,
        Report(
            status=REPORT_BLOCKED,
            raw_status="canceled",
            summary="v2 needs input",
            requested_action="retry",
            requested_path="src/parser/a.py",
            segments_done=2,
        ),
        12.0,
    )

    reports = _records(store, "report")
    assert len(reports) == 2
    assert [r.payload["report_seq"] for r in reports] == [1, 2]
    assert [r.payload["summary"] for r in reports] == ["v1", "v2 needs input"]
    assert reports[0].key == f"report:{ticket.id}:r{ticket.rounds}:1"
    assert reports[1].key == f"report:{ticket.id}:r{ticket.rounds}:2"
    second = reports[1].payload
    assert second["ticket_id"] == ticket.id
    assert second["round"] == ticket.rounds
    assert second["status"] == REPORT_BLOCKED
    assert second["raw_status"] == "canceled"
    assert second["requested_action"] == "retry"
    assert second["requested_path"] == "src/parser/a.py"
    assert second["segments_done"] == 2
    assert second["at"] == 12.0
