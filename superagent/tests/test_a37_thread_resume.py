"""CU-33: thread view, ended-ticket resume, single active ticket per thread."""

from __future__ import annotations

import json

from xys_superagent.app.cli import main
from xys_superagent.app.loop import Loop
from xys_superagent.core.types import Record, Report, Stage

from conftest import (
    FakeExecutor,
    ScriptedSource,
    make_app,
    make_event,
    ticket_fixture,
)


def _seed(store, ticket) -> None:
    store.append(Record(key=ticket.key, kind="ticket", payload=ticket.to_dict()))


def _done_ticket(**overrides):
    base = dict(
        id="t1",
        key="file:e1",
        thread="T",
        created_at=1000.0,
        rounds=1,
        stage=Stage.IDLE,
        done=True,
        last_report=Report(status="ready", summary="finished", at=1.0),
    )
    base.update(overrides)
    return ticket_fixture(**base)


def _records(store, kind: str) -> list:
    return [record for record in store.since(None) if record.kind == kind]


def test_a37_a_done_ticket_resumes_same_id_under_same_mandate(store):
    ticket = _done_ticket()
    _seed(store, ticket)
    event = make_event(
        "e2", thread="T", text="please also check the lexer", created_at=2000.0
    )
    executor = FakeExecutor()
    loop = Loop(
        make_app(
            store,
            {"s": ScriptedSource([event])},
            executor,
            clock=lambda: 2000.0,
        )
    )

    stats = loop.pass_once()

    revived = loop.tickets[ticket.id]
    assert list(loop.tickets) == [ticket.id]
    assert revived.done is False
    assert revived.resume_count == 1
    assert revived.resumed_at == 2000.0
    assert revived.mandate == ticket.mandate
    assert revived.rounds == 2, "the existing round count must not reset"
    assert stats.tickets_created == 0
    assert executor.handed, "the resumed ticket must be dispatched"
    assert "please also check the lexer" in executor.handed[0][1].summary
    resumed = _records(store, "ticket_resumed")
    assert len(resumed) == 1
    assert resumed[0].payload["ticket_id"] == ticket.id
    assert resumed[0].payload["resume_count"] == 1
    assert resumed[0].payload["actor"] == "alice"
    assert resumed[0].payload["trigger_key"] == "file:e2"


def test_a37_b_cancelled_ticket_is_not_revived_or_replaced(store):
    ticket = _done_ticket(blocked_reason="cancelled")
    _seed(store, ticket)
    event = make_event("e2", thread="T", text="please try again", created_at=2000.0)
    loop = Loop(
        make_app(
            store,
            {"s": ScriptedSource([event])},
            FakeExecutor(),
            clock=lambda: 2000.0,
        )
    )

    stats = loop.pass_once()

    assert list(loop.tickets) == [ticket.id]
    assert loop.tickets[ticket.id].done is True
    assert loop.tickets[ticket.id].resume_count == 0
    assert stats.tickets_created == 0
    assert stats.rejected == 1
    assert _records(store, "answer_refused")[0].payload["reason"] == "cancelled"
    assert not _records(store, "ticket_resumed")


def test_a37_c_active_ticket_takes_context_and_never_opens_a_second(store):
    active = ticket_fixture(
        id="t1",
        key="file:e1",
        thread="T",
        created_at=1000.0,
        stage=Stage.WORKING,
        assignment="A1",
        rounds=1,
    )
    _seed(store, active)
    event = make_event("e2", thread="T", text="how is it going", created_at=2000.0)
    loop = Loop(
        make_app(
            store,
            {"s": ScriptedSource([event])},
            FakeExecutor(),
            clock=lambda: 2000.0,
        )
    )

    stats = loop.pass_once()

    assert list(loop.tickets) == [active.id]
    assert stats.tickets_created == 0
    assert len([t for t in loop.tickets.values() if not t.done]) == 1
    context = _records(store, "context_message")
    assert context and context[0].payload["ticket_id"] == active.id
    loop._assert_single_active_thread("T")


def test_a37_d_two_same_thread_triggers_in_one_batch_make_one_ticket(store):
    first = make_event("e1", thread="T", text="first request", created_at=1000.0)
    second = make_event("e2", thread="T", text="second note", created_at=1001.0)
    loop = Loop(
        make_app(
            store,
            {"s": ScriptedSource([first, second])},
            FakeExecutor(),
            clock=lambda: 1000.0,
        )
    )

    stats = loop.pass_once()

    assert len(loop.tickets) == 1
    assert store.count_tickets() == 1
    assert stats.tickets_created == 1
    assert len([t for t in loop.tickets.values() if not t.done]) == 1
    context = _records(store, "context_message")
    assert len(context) == 1
    assert context[0].payload["ticket_id"] == next(iter(loop.tickets))
    loop._assert_single_active_thread("T")


def test_a37_e_policy_revocation_refuses_resume_with_readable_reason(store):
    ticket = _done_ticket()
    _seed(store, ticket)
    event = make_event("e2", thread="T", text="continue please", created_at=2000.0)
    app = make_app(
        store,
        {"s": ScriptedSource([event])},
        FakeExecutor(),
        clock=lambda: 2000.0,
    )
    app.policy = app.policy.__class__(
        allowed_people=frozenset({"bob"}),
        allowed_bots=frozenset({"ci-bot"}),
        max_rounds=3,
    )
    loop = Loop(app)

    stats = loop.pass_once()

    assert loop.tickets[ticket.id].done is True
    assert loop.tickets[ticket.id].resume_count == 0
    assert stats.tickets_created == 0
    assert stats.rejected == 1
    refused = _records(store, "ticket_resume_refused")
    assert refused and refused[0].payload["reason"] == "actor_not_allowed"
    assert not _records(store, "ticket_resumed")
    assert "actor_not_allowed" in app.sources["s"].replies[0][1]


def test_a37_f_cli_thread_lists_ended_ticket_rejected_trigger_and_decisions(
    tmp_path, capsys
):
    database = tmp_path / "thread.db"
    config = tmp_path / "config.toml"
    config.write_text(
        "[app]\n"
        f"database = \"{str(database).replace(chr(92), '/')}\"\n",
        encoding="utf-8",
    )
    from xys_superagent.adapters.store_sqlite import SqliteStore

    store = SqliteStore(str(database))
    try:
        rejected = make_event(
            "e0",
            thread="T",
            actor="mallory",
            text="not mentioned",
            mentions=False,
            created_at=900.0,
        )
        accepted = make_event(
            "e1",
            thread="T",
            actor="alice",
            text="x" * 150,
            created_at=1000.0,
        )
        loop = Loop(
            make_app(
                store,
                {"s": ScriptedSource([rejected, accepted])},
                FakeExecutor(),
                clock=lambda: 1000.0,
            )
        )
        loop.pass_once()
        ticket_id = next(iter(loop.tickets))
        done = loop.tickets[ticket_id]
        done.done = True
        done.stage = Stage.IDLE
        done.last_report = Report(status="ready", summary="all done", at=2.0)
        store.append(Record(key="done:t1", kind="ticket", payload=done.to_dict()))
    finally:
        store.close()

    assert main(["thread", "T", "--config", str(config), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["thread"] == "T"
    assert {item["external_id"] for item in payload["triggers"]} == {"e0", "e1"}
    long_trigger = next(i for i in payload["triggers"] if i["external_id"] == "e1")
    assert len(long_trigger["text"]) == 120
    assert payload["tickets"][0]["id"] == ticket_id
    assert payload["tickets"][0]["done"] is True
    assert payload["tickets"][0]["rounds"] == 1
    assert payload["tickets"][0]["resume_count"] == 0
    assert payload["tickets"][0]["mandate"]["scope"] == ["src/parser"]
    assert payload["tickets"][0]["mandate"]["strength"] == "explicit"
    assert payload["tickets"][0]["last_report"]["summary"] == "all done"
    assert {"key", "kind", "reason"} <= set(payload["decisions"][0])
    assert any(item["kind"] == "reject" for item in payload["decisions"])
    assert any(item["kind"] == "admit" for item in payload["decisions"])

    assert main(["thread", "T", "--config", str(config)]) == 0
    human = capsys.readouterr().out
    assert "thread T" in human
    assert ticket_id in human


def test_a37_g_restart_keeps_resume_count_and_rounds(store):
    ticket = _done_ticket(rounds=2)
    _seed(store, ticket)
    event = make_event("e2", thread="T", text="one more thing", created_at=2000.0)
    first = Loop(
        make_app(
            store,
            {"s": ScriptedSource([event])},
            FakeExecutor(),
            clock=lambda: 2000.0,
        )
    )
    first.pass_once()

    restarted = Loop(
        make_app(
            store,
            {"s": ScriptedSource([event])},
            FakeExecutor(),
            clock=lambda: 2000.0,
        )
    )
    restored = restarted.tickets[ticket.id]
    assert restored.resume_count == 1
    assert restored.rounds == 3
    assert restored.done is False
    assert restored.resume_inputs == ("one more thing",)
    assert restored.resumed_at == 2000.0


def test_a37_stopped_ticket_is_not_revived(store):
    ticket = _done_ticket(blocked_reason="stopped_by_person")
    _seed(store, ticket)
    event = make_event("e2", thread="T", text="hello again", created_at=2000.0)
    loop = Loop(
        make_app(
            store,
            {"s": ScriptedSource([event])},
            FakeExecutor(),
            clock=lambda: 2000.0,
        )
    )

    stats = loop.pass_once()

    assert loop.tickets[ticket.id].done is True
    assert loop.tickets[ticket.id].resume_count == 0
    assert stats.rejected == 1
    assert _records(store, "ticket_resume_refused")[0].payload["reason"] == "stopped"
