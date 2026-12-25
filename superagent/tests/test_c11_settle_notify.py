"""C11: notifications are queued at settlement, not by an external poll.

The loop's ``_settle`` is the only writer of an outbox packet: when a ticket's
settled stage changes into one of the four pushed stages, one packet is written
before any channel is called.  These tests drive a real ``Loop``: no
``notify`` subcommand is invoked to make the packet appear.

The negative cases matter as much as the positive ones: a ticket that is merely
queued or working must leave the outbox untouched, and ``send = false`` must
never reach the channel.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from xys_superagent.adapters.channel_hermes import SendResult
from xys_superagent.adapters.outbox_file import FileOutbox
from xys_superagent.adapters.store_sqlite import SqliteStore
from xys_superagent.app.build import ConfigError, build_app, read_notify
from xys_superagent.app.cli import main
from xys_superagent.app.loop import Loop
from xys_superagent.app.notify import Notifier
from xys_superagent.core.types import (
    REPORT_BLOCKED,
    REPORT_READY,
    Record,
    Report,
    Stage,
)

from conftest import (
    ROOT,
    FakeExecutor,
    ScriptedSource,
    make_app,
    make_event,
    ticket_fixture,
)


class RecordingChannel:
    """A channel double: records calls and can fail like a down transport."""

    def __init__(self, fail_with: Exception | None = None) -> None:
        self.calls: list[str] = []
        self.bodies: dict[str, str] = {}
        self.fail_with = fail_with

    def send(self, packet, body_path):
        self.calls.append(packet.key)
        self.bodies[packet.key] = Path(body_path).read_text(encoding="utf-8")
        if self.fail_with is not None:
            raise self.fail_with
        return SendResult(True, "ok")


def _packets(outbox: Path) -> list[Path]:
    return sorted(outbox.glob("*.json"))


def _sent(outbox: Path) -> list[Path]:
    return sorted((outbox / ".sent").glob("*.json"))


def _review_app(tmp_path: Path, outbox: Path, *, channel=None, send: bool = False):
    """A loop whose first pass ends in waiting_review, with a notifier attached."""

    store = SqliteStore(str(tmp_path / "ledger.db"))
    source = ScriptedSource([make_event(external_id="rv1", thread="thread-rv")])
    executor = FakeExecutor(
        {
            "A1": [
                Report(
                    status=REPORT_READY,
                    summary="12 项测试全绿，p95 410ms → 380ms",
                    requested_action="要不要连失效策略一起压测？",
                    at=1.0,
                )
            ]
        }
    )
    app = make_app(store, {"s": source}, executor)
    app.notifier = Notifier(FileOutbox(outbox), channel)
    app.notify_send = send
    return app, store, Loop(app), source, executor


# -- criterion 1: settlement writes one packet, with no external command ------


def test_c11_waiting_review_settlement_writes_exactly_one_packet(tmp_path, capsys):
    outbox = tmp_path / "outbox"
    app, store, loop, _, _ = _review_app(tmp_path, outbox)
    try:
        loop.pass_once()
    finally:
        store.close()

    files = _packets(outbox)
    assert len(files) == 1
    data = json.loads(files[0].read_text(encoding="utf-8"))
    assert data["stage"] == "waiting_review"
    assert data["ticket_id"] in files[0].name
    assert "需要验收" in data["body"]
    assert "12 项测试全绿" in data["body"]
    assert data["evidence"] == [f"{store.path}#ticket={data['ticket_id']}"]
    # The loop queued it silently; nothing was leaked to stdout.
    assert capsys.readouterr().out == ""


# -- criterion 2: replay / a second run adds nothing --------------------------


def test_c11_second_pass_and_restart_add_nothing(tmp_path):
    outbox = tmp_path / "outbox"
    app, store, loop, source, executor = _review_app(tmp_path, outbox)
    try:
        loop.pass_once()
        loop.pass_once()  # same loop instance
    finally:
        store.close()
    assert len(_packets(outbox)) == 1

    # A fresh process: same ledger, same source, a new Loop.
    store = SqliteStore(str(tmp_path / "ledger.db"))
    app = make_app(store, {"s": source}, executor)
    app.notifier = Notifier(FileOutbox(outbox))
    try:
        Loop(app).pass_once()
    finally:
        store.close()
    assert len(_packets(outbox)) == 1


# -- criterion 3: queued / working stay silent -------------------------------


def test_c11_queued_and_working_tickets_write_no_files(tmp_path):
    outbox = tmp_path / "outbox"
    store = SqliteStore(str(tmp_path / "ledger.db"))
    # Two tickets in one workspace: the first wins the slot and stays working,
    # the second stays queued behind it.
    source = ScriptedSource(
        [
            make_event(external_id="w1", thread="thread-w1", workspace="demo"),
            make_event(external_id="q1", thread="thread-q1", workspace="demo"),
        ]
    )
    app = make_app(store, {"s": source}, FakeExecutor())
    app.notifier = Notifier(FileOutbox(outbox))
    try:
        loop = Loop(app)
        loop.pass_once()
        loop.pass_once()
        stages = {ticket.stage for ticket in loop.tickets.values()}
        assert Stage.WORKING in stages
        assert Stage.QUEUED in stages
    finally:
        store.close()

    assert not outbox.exists() or _packets(outbox) == []


# -- the other three pushed stages settle in the same place ------------------


def test_c11_waiting_answer_stage_settles_into_outbox(tmp_path):
    outbox = tmp_path / "outbox"
    store = SqliteStore(str(tmp_path / "ledger.db"))
    source = ScriptedSource([make_event(external_id="a1", thread="thread-a")])
    executor = FakeExecutor(
        {"A1": [Report(status="waiting", summary="用哪个分支？", at=1.0)]}
    )
    app = make_app(store, {"s": source}, executor)
    app.notifier = Notifier(FileOutbox(outbox))
    try:
        Loop(app).pass_once()
    finally:
        store.close()

    files = _packets(outbox)
    assert len(files) == 1
    data = json.loads(files[0].read_text(encoding="utf-8"))
    assert data["stage"] == "waiting_answer"
    assert "用哪个分支？" in data["body"]


def test_c11_blocked_stage_settles_into_outbox(tmp_path):
    outbox = tmp_path / "outbox"
    store = SqliteStore(str(tmp_path / "ledger.db"))
    source = ScriptedSource([make_event(external_id="b1", thread="thread-b")])
    executor = FakeExecutor(
        {"A1": [Report(status=REPORT_BLOCKED, summary="缺少凭据", at=1.0)]}
    )
    app = make_app(store, {"s": source}, executor)
    app.notifier = Notifier(FileOutbox(outbox))
    try:
        Loop(app).pass_once()
    finally:
        store.close()

    files = _packets(outbox)
    assert len(files) == 1
    data = json.loads(files[0].read_text(encoding="utf-8"))
    assert data["stage"] == "blocked"
    assert "缺少凭据" in data["body"]


def test_c11_dispatch_failure_settles_undelivered_into_outbox(tmp_path):
    outbox = tmp_path / "outbox"
    store = SqliteStore(str(tmp_path / "ledger.db"))
    source = ScriptedSource([make_event(external_id="u1", thread="thread-u")])
    executor = FakeExecutor()
    executor.fail_with = RuntimeError("bridge down")
    app = make_app(store, {"s": source}, executor)
    app.notifier = Notifier(FileOutbox(outbox))
    try:
        Loop(app).pass_once()
    finally:
        store.close()

    files = _packets(outbox)
    assert len(files) == 1
    data = json.loads(files[0].read_text(encoding="utf-8"))
    assert data["stage"] == "undelivered"
    assert "投递失败" in data["body"]


# -- crash windows and failed queue writes ------------------------------------


def test_c11_recovered_waiting_ticket_is_backfilled_once(tmp_path):
    """The outbox key, not the in-memory stage, is the "already announced" mark.

    A ticket that was already waiting when the process started (or whose packet
    was lost between the ledger commit and the outbox write) is picked up once;
    a ticket that was really announced is deduped by the packet on disk.
    """

    outbox = tmp_path / "outbox"
    store = SqliteStore(str(tmp_path / "ledger.db"))
    ticket = ticket_fixture(
        id="seed1",
        key="file:seed1",
        stage=Stage.WAITING_REVIEW,
        last_report=Report(status=REPORT_READY, summary="already done", at=1.0),
    )
    store.append(Record(key=ticket.key, kind="ticket", payload=ticket.to_dict()))
    app = make_app(store, {"s": ScriptedSource([])}, FakeExecutor())
    app.notifier = Notifier(FileOutbox(outbox))
    try:
        loop = Loop(app)
        loop.pass_once()
        loop.pass_once()
    finally:
        store.close()

    files = _packets(outbox)
    assert len(files) == 1
    data = json.loads(files[0].read_text(encoding="utf-8"))
    assert data["stage"] == "waiting_review"


class _FlakyNotifier:
    """The first queue write fails; later ones delegate to a real notifier."""

    def __init__(self, outbox: Path) -> None:
        self.inner = Notifier(FileOutbox(outbox))
        self.calls = 0

    def run(self, tickets, **kwargs):
        self.calls += 1
        if self.calls == 1:
            raise OSError("disk full")
        return self.inner.run(tickets, **kwargs)


def test_c11_outbox_write_failure_is_retried_on_the_next_pass(tmp_path):
    outbox = tmp_path / "outbox"
    store = SqliteStore(str(tmp_path / "ledger.db"))
    source = ScriptedSource([make_event(external_id="rv2", thread="thread-rv2")])
    executor = FakeExecutor(
        {"A1": [Report(status=REPORT_READY, summary="done", at=1.0)]}
    )
    app = make_app(store, {"s": source}, executor)
    flaky = _FlakyNotifier(outbox)
    app.notifier = flaky
    try:
        loop = Loop(app)
        loop.pass_once()  # the write fails, but the stage is already committed
        assert _packets(outbox) == []
        loop.pass_once()  # the same settlement is retried and succeeds
    finally:
        store.close()

    assert flaky.calls == 2
    assert len(_packets(outbox)) == 1
    kinds = [record.kind for record in _all_records(tmp_path / "ledger.db")]
    assert kinds.count("notify_error") == 1


class _BrokenNotifier:
    def __init__(self) -> None:
        self.calls = 0

    def run(self, tickets, **kwargs):
        self.calls += 1
        raise OSError("disk full")


def test_c11_persistent_notify_error_is_recorded_once(tmp_path):
    outbox = tmp_path / "outbox"
    store = SqliteStore(str(tmp_path / "ledger.db"))
    source = ScriptedSource([make_event(external_id="rv3", thread="thread-rv3")])
    executor = FakeExecutor(
        {"A1": [Report(status=REPORT_READY, summary="done", at=1.0)]}
    )
    app = make_app(store, {"s": source}, executor)
    broken = _BrokenNotifier()
    app.notifier = broken
    try:
        loop = Loop(app)
        for _ in range(3):
            loop.pass_once()
    finally:
        kinds = [record.kind for record in store.since(None)]
        store.close()

    assert broken.calls == 3  # retried every pass
    assert kinds.count("notify_error") == 1  # the ledger does not grow per pass
    assert not outbox.exists() or _packets(outbox) == []


def _all_records(database: Path):
    store = SqliteStore(str(database))
    try:
        return store.since(None)
    finally:
        store.close()


# -- criteria 4 and 5: the send switch ---------------------------------------


def test_c11_send_false_never_calls_the_channel(tmp_path):
    outbox = tmp_path / "outbox"
    channel = RecordingChannel()
    app, store, loop, _, _ = _review_app(tmp_path, outbox, channel=channel, send=False)
    try:
        loop.pass_once()
    finally:
        store.close()

    assert channel.calls == []
    assert len(_packets(outbox)) == 1


def test_c11_send_true_drains_the_outbox_once(tmp_path):
    outbox = tmp_path / "outbox"
    channel = RecordingChannel()
    app, store, loop, _, _ = _review_app(tmp_path, outbox, channel=channel, send=True)
    try:
        loop.pass_once()
    finally:
        store.close()

    assert len(channel.calls) == 1
    assert len(_packets(outbox)) == 0
    assert len(_sent(outbox)) == 1


def test_c11_channel_error_keeps_the_packet_and_does_not_break_the_loop(tmp_path):
    outbox = tmp_path / "outbox"
    channel = RecordingChannel(fail_with=RuntimeError("channel down"))
    app, store, loop, _, _ = _review_app(tmp_path, outbox, channel=channel, send=True)
    try:
        stats = loop.pass_once()  # must not raise
        assert stats.errors >= 1
        assert len(_packets(outbox)) == 1, "the packet was written before the send failed"
        assert _sent(outbox) == []
        assert len(channel.calls) == 1

        # Once the channel is healthy, a later settlement pass retries the
        # pending packet (there are no new tickets, only the old pending one).
        channel.fail_with = None
        loop.pass_once()
        assert len(_packets(outbox)) == 0
        assert len(_sent(outbox)) == 1
        assert len(channel.calls) == 2
    finally:
        store.close()


# -- configuration wiring ----------------------------------------------------


def test_c11_read_notify_defaults_to_file_only_and_refuses_to_guess_a_target(tmp_path):
    options = read_notify({"notify": {"outbox": str(tmp_path / "outbox")}})
    assert options.send is False
    assert options.outbox == str(tmp_path / "outbox")

    with pytest.raises(ConfigError, match="notify.target"):
        read_notify({"notify": {"send": True}})


def test_c11_build_app_attaches_the_loop_notifier_from_config(tmp_path):
    config = {
        "app": {"database": str(tmp_path / "ledger.db")},
        "policy": {"allowed_people": ["alice"], "allowed_bots": ["ci-bot"]},
        "sources": {
            "local": {
                "kind": "file",
                "path": str(ROOT / "examples" / "events.jsonl"),
                "workspace": "demo",
            }
        },
        "executor": {"kind": "cli", "command": ["sh", "-c", "echo done"]},
        "panel": {"kind": "text"},
    }

    without = build_app(config)
    try:
        assert without.notifier is None
        assert without.notify_send is False
    finally:
        without.close()

    with_notify = build_app(
        {**config, "notify": {"outbox": str(tmp_path / "outbox")}}
    )
    try:
        assert with_notify.notifier is not None
        assert with_notify.notify_send is False  # the safe default
    finally:
        with_notify.close()


def test_c11_manual_notify_reports_a_locked_ledger_without_a_traceback(
    tmp_path, capsys
):
    config = tmp_path / "config.toml"
    config.write_text(
        "\n".join(
            [
                "[app]",
                f"database = '{tmp_path / "ledger.db"}'",
                "",
                "[notify]",
                f"outbox = '{tmp_path / 'outbox'}'",
                "",
            ]
        ),
        encoding="utf-8",
    )
    held = SqliteStore(str(tmp_path / "ledger.db"))  # stands in for a running loop
    try:
        assert main(["notify", "-c", str(config)]) == 1
    finally:
        held.close()
    error = capsys.readouterr().err
    assert "StoreError" in error
    assert "already open" in error


def test_c11_manual_notify_after_settlement_adds_nothing(tmp_path):
    """The old command is kept, but it is now a no-op backfill after the loop."""

    outbox = tmp_path / "outbox"
    app, store, loop, _, _ = _review_app(tmp_path, outbox)
    try:
        loop.pass_once()
    finally:
        store.close()

    config = tmp_path / "config.toml"
    config.write_text(
        "\n".join(
            [
                "[app]",
                f"database = '{tmp_path / "ledger.db"}'",
                "",
                "[notify]",
                f"outbox = '{outbox}'",
                "",
            ]
        ),
        encoding="utf-8",
    )
    assert main(["notify", "-c", str(config)]) == 0
    assert len(_packets(outbox)) == 1
