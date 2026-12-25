"""A23 · shadow observer tests (architecture review §9).

These tests do not change any existing assertion.  They cover the three
deliverables: a read-only observer, a comparison that explains every
cancellation / awaiting-answer difference, and a one-key switch.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3

import pytest

from scripts import a23_shadow_report as report_script
from xys_superagent.adapters.observer_sqlite import (
    ObserverError,
    correlate,
    open_read_only,
    read_ledger,
)
from xys_superagent.adapters.store_sqlite import SqliteStore
from xys_superagent.app.shadow_switch import ShadowSwitch
from xys_superagent.core.rebuild import rebuild
from xys_superagent.core.shadow import AWAITING_ANSWER, CANCEL, compare
from xys_superagent.core.ticket import Mandate, Ticket
from xys_superagent.core.types import (
    REPORT_PROGRESS,
    REPORT_WAITING,
    Record,
    Report,
    Stage,
)


# -- fixtures ------------------------------------------------------------------


def _ticket(ticket_id: str = "aaaaaaaaaa", external: str = "e1", **overrides) -> Ticket:
    base = dict(
        id=ticket_id,
        key=f"file:{external}",
        source_id="file",
        external_id=external,
        workspace="demo",
        mandate=Mandate(scope_paths=(".",)),
        work_summary="same summary that must never be a join key",
        created_at=1000.0,
    )
    base.update(overrides)
    return Ticket(**base)


def _snapshot(store: SqliteStore, tickets: list[Ticket], *, key: str = "snap:1") -> None:
    store.append(
        Record(
            key=key,
            kind="batch",
            payload={"tickets": [ticket.to_dict() for ticket in tickets]},
        )
    )


def _compare(path):
    view = read_ledger(path)
    return view, compare(
        view.tickets, rebuild(view.records), view.records, old_raw=view.raw_tickets
    )


def _sha(path) -> str:
    return hashlib.sha256(open(path, "rb").read()).hexdigest()


# -- read-only observer ---------------------------------------------------------


def test_read_ledger_is_read_only_and_verifies_itself(tmp_path):
    path = tmp_path / "ledger.db"
    store = SqliteStore(str(path))
    try:
        _snapshot(store, [_ticket()])
    finally:
        store.close()
    before = _sha(path)
    view = read_ledger(path)
    assert view.read_only_verified is True
    assert view.counts["tickets"] == 1
    assert _sha(path) == before


def test_read_only_connection_refuses_a_write(tmp_path):
    path = tmp_path / "ledger.db"
    store = SqliteStore(str(path))
    try:
        _snapshot(store, [_ticket()])
    finally:
        store.close()
    connection = open_read_only(path)
    try:
        assert connection.execute("PRAGMA query_only").fetchone()[0] == 1
        with pytest.raises(sqlite3.OperationalError):
            connection.execute("CREATE TABLE forbidden (x INTEGER)")
    finally:
        connection.close()


def test_read_ledger_refuses_a_non_ledger(tmp_path):
    path = tmp_path / "not-a-ledger.db"
    connection = sqlite3.connect(path)
    connection.execute("CREATE TABLE something (x INTEGER)")
    connection.commit()
    connection.close()
    with pytest.raises(ObserverError):
        read_ledger(path)


# -- comparison: cancel and awaiting-answer explanations ------------------------


def test_explicit_cancel_difference_is_explained(tmp_path):
    path = tmp_path / "ledger.db"
    store = SqliteStore(str(path))
    ticket = _ticket(stage=Stage.WORKING, assignment="task-1", rounds=1)
    try:
        _snapshot(store, [ticket])
        store.append(
            Record(
                key="cancel:1",
                kind="cancel",
                payload={"ticket_id": ticket.id, "key": ticket.key},
            )
        )
    finally:
        store.close()

    view, comparison = _compare(path)
    assert comparison.failed is False
    assert comparison.summary()[CANCEL] == 1
    difference = comparison.by_category(CANCEL)[0]
    assert difference.field == "cancelled"
    assert difference.explained
    assert "cancel:1" in difference.evidence


def test_cancelled_flag_is_sticky_even_when_a_late_snapshot_drops_it(tmp_path):
    path = tmp_path / "ledger.db"
    store = SqliteStore(str(path))
    ticket = _ticket(stage=Stage.WORKING, assignment="task-1", rounds=1)
    try:
        flagged = ticket.to_dict()
        flagged["cancelled"] = True
        _snapshot(store, [ticket], key="snap:1")
        store.append(Record(key="snap:1", kind="batch", payload={"tickets": [flagged]}))
        # A late replay of the pre-cancel snapshot must not resurrect the work.
        store.append(
            Record(key="snap:2", kind="batch", payload={"tickets": [ticket.to_dict()]})
        )
    finally:
        store.close()

    _, comparison = _compare(path)
    assert comparison.failed is False
    assert comparison.summary()[CANCEL] == 1
    assert comparison.by_category(CANCEL)[0].explained


def test_answer_intent_without_confirmation_is_explained(tmp_path):
    path = tmp_path / "ledger.db"
    store = SqliteStore(str(path))
    ticket = _ticket(
        stage=Stage.WAITING_ANSWER,
        assignment="task-1",
        rounds=1,
        last_report=Report(status=REPORT_WAITING, summary="which db?", at=1000.0),
        pending_question="which db?",
        answered_since_report=False,
    )
    try:
        _snapshot(store, [ticket])
        store.append(
            Record(
                key="context:1",
                kind="answer_forwarding",
                payload={"ticket_id": ticket.id, "assignment": "task-1"},
            )
        )
    finally:
        store.close()

    _, comparison = _compare(path)
    assert comparison.failed is False
    difference = comparison.by_category(AWAITING_ANSWER)[0]
    assert difference.field == "answer_unconfirmed"
    assert "窗口 3" in difference.explanation
    assert "context:1" in difference.evidence


def test_legacy_context_without_had_question_is_explained(tmp_path):
    path = tmp_path / "ledger.db"
    store = SqliteStore(str(path))
    ticket = _ticket(stage=Stage.QUEUED)
    try:
        _snapshot(store, [ticket])
        store.append(
            Record(
                key="context:legacy",
                kind="context_message",
                payload={"ticket_id": ticket.id, "delivered": None},
            )
        )
    finally:
        store.close()

    _, comparison = _compare(path)
    assert comparison.failed is False
    difference = comparison.by_category(AWAITING_ANSWER)[0]
    assert "had_question" in difference.explanation


def test_confirmed_answer_explains_stage_move(tmp_path):
    path = tmp_path / "ledger.db"
    store = SqliteStore(str(path))
    ticket = _ticket(
        stage=Stage.WAITING_ANSWER,
        assignment="task-1",
        rounds=1,
        last_report=Report(status=REPORT_WAITING, summary="q", at=1000.0),
        pending_question="q",
        answered_since_report=False,
    )
    try:
        _snapshot(store, [ticket])
        store.append(
            Record(
                key="context:confirmed",
                kind="context_message",
                payload={"ticket_id": ticket.id, "delivered": True, "had_question": True},
            )
        )
    finally:
        store.close()

    _, comparison = _compare(path)
    assert comparison.failed is False
    by_field = {item.field: item for item in comparison.by_category(AWAITING_ANSWER)}
    assert by_field["pending_question"].explained
    assert by_field["stage"].explained


def test_unexplained_gate_difference_fails_the_shadow(tmp_path):
    path = tmp_path / "ledger.db"
    store = SqliteStore(str(path))
    rebuilt = _ticket(
        stage=Stage.WAITING_ANSWER,
        last_report=Report(status=REPORT_WAITING, summary="new", at=1000.0),
        pending_question="new",
        answered_since_report=False,
    )
    stale = _ticket(
        stage=Stage.WAITING_ANSWER,
        last_report=Report(status=REPORT_WAITING, summary="old", at=1000.0),
        pending_question="old",
        answered_since_report=False,
    )
    try:
        _snapshot(store, [rebuilt])
    finally:
        store.close()

    # Simulate a materialised table that disagrees with the journal and has no
    # record to explain it: this is exactly what the shadow gate must catch.
    connection = sqlite3.connect(path)
    try:
        payload = stale.to_dict()
        connection.execute(
            "UPDATE tickets SET payload=? WHERE id=?", (json.dumps(payload), stale.id)
        )
        connection.commit()
    finally:
        connection.close()

    _, comparison = _compare(path)
    assert comparison.failed is True
    assert [item.field for item in comparison.unexplained] == ["pending_question"]


# -- correlation: strict keys, never titles ------------------------------------


def test_missing_keys_are_unmatched_and_titles_never_merge(tmp_path):
    path = tmp_path / "ledger.db"
    store = SqliteStore(str(path))
    first = _ticket("aaaaaaaaaa", "e1")
    second = _ticket("bbbbbbbbbb", "e2")  # deliberately identical work_summary
    try:
        _snapshot(store, [first, second])
        store.append(
            Record(
                key="receipt:unknown-ticket",
                kind="answer_forward_failed",
                payload={"ticket_id": "ffffffffff", "assignment": "task-ghost"},
            )
        )
        store.append(
            Record(
                key="receipt:no-key",
                kind="blocked_report",
                payload={"summary": first.work_summary},
            )
        )
    finally:
        store.close()

    view = read_ledger(path)
    correlation = correlate(view)
    assert correlation.unmatched_receipts == ("receipt:unknown-ticket",)
    assert correlation.keyless_receipts == ("receipt:no-key",)
    assert correlation.orphan_bridge_tasks == ("task-ghost",)
    # Two tickets share a title; neither receives the keyless receipt.
    assert {link.ticket_id for link in correlation.links} == {first.id, second.id}
    assert all(not link.receipts for link in correlation.links)


# -- switch and end-to-end observer run ----------------------------------------


def test_switch_off_skips_before_reading_the_ledger(tmp_path):
    path = tmp_path / "ledger.db"
    store = SqliteStore(str(path))
    try:
        _snapshot(store, [_ticket()])
    finally:
        store.close()
    before = _sha(path)
    out = tmp_path / "reports"
    ShadowSwitch(out / "shadow.switch").disable(reason="test")

    assert report_script.main(["--db", str(path), "--out", str(out)]) == 0
    assert _sha(path) == before
    assert not (out / "shadow-report.md").exists()
    assert not (out / "shadow-report.json").exists()


def test_enabled_report_writes_reports_but_not_the_ledger(tmp_path):
    path = tmp_path / "ledger.db"
    store = SqliteStore(str(path))
    ticket = _ticket(stage=Stage.WORKING, assignment="task-1", rounds=1)
    try:
        _snapshot(store, [ticket])
        store.append(
            Record(
                key="cancel:1",
                kind="cancel",
                payload={"ticket_id": ticket.id, "key": ticket.key},
            )
        )
    finally:
        store.close()
    before = _sha(path)
    out = tmp_path / "reports"
    ShadowSwitch(out / "shadow.switch").enable(reason="test")

    assert report_script.main(["--db", str(path), "--out", str(out)]) == 0
    assert _sha(path) == before
    assert (out / "shadow-report.md").exists()
    payload = json.loads((out / "shadow-report.json").read_text(encoding="utf-8"))
    assert payload["ledger"]["read_only"] is True
    assert payload["shadow"]["failed"] is False


def test_gate_failure_keeps_a_sample_and_can_disable(tmp_path):
    path = tmp_path / "ledger.db"
    store = SqliteStore(str(path))
    rebuilt = _ticket(
        stage=Stage.WAITING_ANSWER,
        last_report=Report(status=REPORT_WAITING, summary="new", at=1000.0),
        pending_question="new",
        answered_since_report=False,
    )
    stale = _ticket(
        stage=Stage.WAITING_ANSWER,
        last_report=Report(status=REPORT_WAITING, summary="old", at=1000.0),
        pending_question="old",
        answered_since_report=False,
    )
    try:
        _snapshot(store, [rebuilt])
    finally:
        store.close()
    connection = sqlite3.connect(path)
    try:
        connection.execute(
            "UPDATE tickets SET payload=? WHERE id=?",
            (json.dumps(stale.to_dict()), stale.id),
        )
        connection.commit()
    finally:
        connection.close()

    out = tmp_path / "reports"
    code = report_script.main(
        ["--db", str(path), "--out", str(out), "--auto-disable"]
    )
    assert code == 2
    samples = list(out.glob("failure-sample-*.json"))
    assert len(samples) == 1
    assert ShadowSwitch(out / "shadow.switch").enabled() is False


def test_observer_never_imports_the_loop():
    """A static guard: shadow computation must not be able to dispatch."""

    source = (report_script.ROOT / "scripts" / "a23_shadow_report.py").read_text(
        encoding="utf-8"
    )
    assert "from xys_superagent.app.loop" not in source
    assert "import xys_superagent.app.loop" not in source


def test_shadow_code_cannot_dispatch_or_notify():
    """Neither the comparison nor the reader may import a producing path."""

    import ast

    banned = (
        "xys_superagent.app.loop",
        "xys_superagent.app.notify",
        "xys_superagent.adapters.exec_",
        "xys_superagent.adapters.outbox",
        "xys_superagent.adapters.channel",
        "xys_superagent.adapters.source_",
    )
    for relative in (
        "xys_superagent/core/shadow.py",
        "xys_superagent/adapters/observer_sqlite.py",
        "xys_superagent/app/shadow_switch.py",
    ):
        tree = ast.parse((report_script.ROOT / relative).read_text(encoding="utf-8"))
        modules: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                modules.add(node.module)
        assert not any(module.startswith(name) for module in modules for name in banned), (
            relative,
            sorted(modules),
        )
