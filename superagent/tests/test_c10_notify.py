"""C10: status notifications -- four stages, one packet per revision.

The negative cases carry the weight here: a stage that is merely in progress
must stay silent, and running the same ticket twice must not push twice.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from xys_superagent.adapters.outbox_file import FileOutbox, OutboxError
from xys_superagent.adapters.store_sqlite import SqliteStore
from xys_superagent.app.cli import EXIT_CONFIG, EXIT_FAILURE, EXIT_OK, main
from xys_superagent.app.loop import Loop
from xys_superagent.core.notify import (
    BODY_LIMIT,
    FOOTER,
    PUSHED_STAGES,
    packet_for,
    render,
    report_id_for,
)
from xys_superagent.core.ticket import Ticket
from xys_superagent.core.types import REPORT_BLOCKED, REPORT_READY, Record, Report, Stage

from conftest import ROOT, FakeExecutor, ScriptedSource, make_app, make_event, ticket_fixture

SKILL_PATH = ROOT / "integrations" / "hermes-skill" / "SKILL.md"

QUIET_STAGES = (Stage.QUEUED, Stage.IDLE, Stage.WORKING)


# -- helpers -----------------------------------------------------------------


def _seed(database: Path, *tickets: Ticket) -> None:
    store = SqliteStore(str(database))
    try:
        for ticket in tickets:
            store.append(Record(key=ticket.key, kind="ticket", payload=ticket.to_dict()))
    finally:
        store.close()


def _config(tmp_path: Path, *, target: str | None = "qqbot:test") -> Path:
    database = tmp_path / "ledger.db"
    lines = ["[app]", f"database = '{database}'", ""]
    if target is not None:
        lines += ["[notify]", f'target = "{target}"', ""]
    path = tmp_path / "config.toml"
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def _fake_hermes(tmp_path: Path, monkeypatch, *, exit_code: int = 0) -> Path:
    """Put a ``hermes`` on PATH that records its argv and exits as asked."""

    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    log = tmp_path / "hermes.log"
    script = bindir / "hermes"
    script.write_text(
        "#!/bin/sh\n"
        f'printf "%s\\n" "$@" >> "{log}"\n'
        f'echo "fake hermes failure" >&2\n'
        f"exit {exit_code}\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    monkeypatch.setenv("PATH", str(bindir) + os.pathsep + os.environ.get("PATH", ""))
    return log


def _packets(outbox: Path) -> list[Path]:
    return sorted(outbox.glob("*.json"))


def _sent(outbox: Path) -> list[Path]:
    return sorted((outbox / ".sent").glob("*.json"))


def _send_calls(log: Path) -> int:
    if not log.is_file():
        return 0
    return log.read_text(encoding="utf-8").splitlines().count("send")


# -- the skill (discovery layer) ----------------------------------------------


def test_c10_skill_description_carries_the_triggers_in_the_first_57_chars():
    text = SKILL_PATH.read_text(encoding="utf-8")
    assert text.startswith("---\n")
    _, front, body = text.split("---", 2)
    assert "name: superagent" in front
    assert "metadata:" in front and "trigger:" in front

    description = next(
        line.split("description:", 1)[1].strip()
        for line in front.splitlines()
        if line.strip().startswith("description:")
    )
    assert len(description) > 20
    first = description[:57]
    for word in ("superagent", "长任务", "票据", "账本", "排队跑"):
        assert word in first, f"trigger {word!r} missing from: {first!r}"


def test_c10_skill_body_does_not_duplicate_the_contactor_surface():
    text = SKILL_PATH.read_text(encoding="utf-8")
    _, _, body = text.split("---", 2)

    for forbidden in ("8791", "127.0.0.1", "contactor send", "contactor answer"):
        assert forbidden not in body
    # It still has to say where the boundary is, without copying the commands.
    assert "contactor" in body
    for section in ("什么时候用", "什么时候不用", "怎么派", "怎么收", "边界"):
        assert section in body


# -- the stage contract -------------------------------------------------------


def test_c10_exactly_the_four_waiting_stages_are_pushed():
    assert {
        Stage.WAITING_ANSWER,
        Stage.WAITING_REVIEW,
        Stage.BLOCKED,
        Stage.UNDELIVERED,
    } == set(PUSHED_STAGES)
    for stage in QUIET_STAGES:
        assert stage not in PUSHED_STAGES
        assert packet_for(ticket_fixture(stage=stage)) is None


def test_c10_blocked_and_undelivered_produce_packets():
    blocked = ticket_fixture(
        id="blocked1",
        stage=Stage.BLOCKED,
        last_report=Report(status=REPORT_BLOCKED, summary="缺少凭据", at=5.0),
    )
    undelivered = ticket_fixture(
        id="undeliv1", stage=Stage.UNDELIVERED, undelivered=True, retry_attempts=2
    )
    assert packet_for(blocked) is not None
    assert packet_for(undelivered) is not None
    assert "缺少凭据" in packet_for(blocked).body
    assert "2 次" in packet_for(undelivered).body


# -- rendering ----------------------------------------------------------------


def test_c10_body_is_human_text_with_attribution():
    ticket = ticket_fixture(
        id="T-0417",
        stage=Stage.WAITING_REVIEW,
        work_summary="给 vrs 打分器加缓存并跑回归",
        last_report=Report(
            status=REPORT_READY,
            summary="12 项测试全绿，p95 410ms → 380ms",
            requested_action="要不要连失效策略一起压测？",
            at=10.0,
        ),
    )
    body = packet_for(ticket, evidence=["runs/T-0417/report.md"]).body

    assert body.startswith("[系统] superagent · 需要验收")
    assert "任务：给 vrs 打分器加缓存并跑回归" in body
    assert "结果：12 项测试全绿" in body
    assert "待定：要不要连失效策略一起压测？" in body
    assert "报告：runs/T-0417/report.md" in body
    assert body.rstrip().endswith(FOOTER)
    # It is a rendered notice, not a JSON dump of the packet.
    assert '"ticket_id"' not in body
    assert not body.lstrip().startswith("{")


def test_c10_body_over_budget_is_truncated_and_keeps_the_evidence_path():
    ticket = ticket_fixture(
        id="big",
        stage=Stage.WAITING_REVIEW,
        work_summary="长" * 2000,
        last_report=Report(status=REPORT_READY, summary="跑" * 3000, at=1.0),
    )
    packet = packet_for(ticket, evidence=["runs/T-big/report.md"])

    assert packet.bytes <= BODY_LIMIT
    assert packet.bytes == len(packet.body.encode("utf-8"))
    assert "runs/T-big/report.md" in packet.body
    assert packet.body.rstrip().endswith(FOOTER)


def test_c10_render_respects_a_small_explicit_budget():
    body = render(Stage.BLOCKED, "任务" * 100, "结果" * 100, "待定" * 100, ["p/report.md"], limit=256)
    assert len(body.encode("utf-8")) <= 256
    assert FOOTER in body


# -- idempotency key ----------------------------------------------------------


def test_c10_report_id_survives_replay_and_changes_on_a_new_report():
    ticket = ticket_fixture(
        id="rev1",
        stage=Stage.WAITING_REVIEW,
        last_report=Report(status=REPORT_READY, summary="done", at=0.0),
    )
    roundtripped = Ticket.from_dict(ticket.to_dict())
    assert report_id_for(roundtripped) == report_id_for(ticket)

    before = report_id_for(ticket)
    # The loop probes every pass; a newer probe time is not a new report.
    ticket.note_report(Report(status=REPORT_READY, summary="done", at=99.0), 2.0)
    assert report_id_for(ticket) == before

    ticket.note_report(Report(status=REPORT_READY, summary="done again", at=99.0), 3.0)
    assert report_id_for(ticket) != before


def test_c10_outbox_keeps_one_file_per_key(tmp_path):
    outbox = FileOutbox(tmp_path / "outbox")
    ticket = ticket_fixture(
        id="once",
        stage=Stage.WAITING_ANSWER,
        pending_question="用哪个分支？",
    )
    packet = packet_for(ticket)

    assert outbox.put(packet) is True
    assert outbox.put(packet) is False
    assert len(_packets(tmp_path / "outbox")) == 1
    assert [p.key for p in outbox.pending()] == [packet.key]

    outbox.mark_sent(packet)
    assert outbox.is_sent(packet.key)
    assert outbox.pending() == []
    assert len(_sent(tmp_path / "outbox")) == 1


def test_c10_corrupt_outbox_entry_is_reported(tmp_path):
    outbox = FileOutbox(tmp_path / "outbox")
    outbox.root.mkdir(parents=True)
    (outbox.root / "broken.json").write_text("{not json", encoding="utf-8")

    with pytest.raises(OutboxError, match="corrupt outbox"):
        outbox.pending()


# -- the CLI, end to end ------------------------------------------------------


def test_c10_waiting_answer_pushes_once_and_never_again(tmp_path, monkeypatch, capsys):
    _fake_hermes(tmp_path, monkeypatch)
    cfg = _config(tmp_path)
    outbox = tmp_path / "outbox"
    _seed(
        tmp_path / "ledger.db",
        ticket_fixture(
            id="ans1",
            key="file:ans1",
            stage=Stage.WAITING_ANSWER,
            pending_question="用哪个分支？",
            work_summary="改解析器",
            created_at=1.0,
        ),
    )

    assert main(["notify", "-c", str(cfg), "--outbox", str(outbox)]) == EXIT_OK
    first = capsys.readouterr().out
    assert "需要回答" in first
    assert "用哪个分支？" in first
    assert len(_packets(outbox)) == 1

    # Same ticket, same stage, same report: nothing new is rendered.
    assert main(["notify", "-c", str(cfg), "--outbox", str(outbox)]) == EXIT_OK
    assert capsys.readouterr().out == ""
    assert len(_packets(outbox)) == 1

    # Only --send reaches the channel, and only once.
    assert main(["notify", "-c", str(cfg), "--outbox", str(outbox), "--send"]) == EXIT_OK
    assert _send_calls(tmp_path / "hermes.log") == 1
    assert len(_sent(outbox)) == 1

    assert main(["notify", "-c", str(cfg), "--outbox", str(outbox), "--send"]) == EXIT_OK
    assert _send_calls(tmp_path / "hermes.log") == 1


def test_c10_input_required_report_reaches_waiting_answer(tmp_path, monkeypatch, capsys):
    """A real input-required report must become waiting_answer, not idle."""

    _fake_hermes(tmp_path, monkeypatch)
    cfg = _config(tmp_path)
    outbox = tmp_path / "outbox"
    database = tmp_path / "ledger.db"
    source = ScriptedSource([make_event(external_id="q1", thread="thread-q")])
    executor = FakeExecutor(
        reports={"A1": [Report(status="waiting", summary="用哪个分支？", at=1.0)]}
    )
    store = SqliteStore(str(database))
    loop = Loop(make_app(store, {"s": source}, executor))
    loop.pass_once()
    store.close()

    assert main(["notify", "-c", str(cfg), "--outbox", str(outbox)]) == EXIT_OK
    out = capsys.readouterr().out
    assert "需要回答" in out
    assert "用哪个分支？" in out
    assert len(_packets(outbox)) == 1


def test_c10_waiting_review_pushes_once(tmp_path, monkeypatch, capsys):
    _fake_hermes(tmp_path, monkeypatch)
    cfg = _config(tmp_path)
    outbox = tmp_path / "outbox"
    _seed(
        tmp_path / "ledger.db",
        ticket_fixture(
            id="rev1",
            key="file:rev1",
            stage=Stage.WAITING_REVIEW,
            work_summary="给打分器加缓存",
            last_report=Report(status=REPORT_READY, summary="12 项测试全绿", at=3.0),
            created_at=2.0,
        ),
    )
    assert main(["notify", "-c", str(cfg), "--outbox", str(outbox)]) == EXIT_OK
    out = capsys.readouterr().out
    assert "需要验收" in out
    assert "12 项测试全绿" in out
    assert len(_packets(outbox)) == 1


def test_c10_probe_reports_do_not_repush_the_same_review(tmp_path, monkeypatch, capsys):
    """The loop re-probes every pass; a newer probe stamp is not a new notice."""

    _fake_hermes(tmp_path, monkeypatch)
    cfg = _config(tmp_path)
    outbox = tmp_path / "outbox"
    database = tmp_path / "ledger.db"
    source = ScriptedSource([make_event(external_id="e1", thread="thread-probe")])
    executor = FakeExecutor(
        reports={
            "A1": [
                Report(status=REPORT_READY, summary="done", at=1.0),
                Report(status=REPORT_READY, summary="done", at=2.0),
            ]
        }
    )
    store = SqliteStore(str(database))
    loop = Loop(make_app(store, {"s": source}, executor))
    loop.pass_once()
    loop.pass_once()
    store.close()

    assert main(["notify", "-c", str(cfg), "--outbox", str(outbox)]) == EXIT_OK
    assert "需要验收" in capsys.readouterr().out
    assert len(_packets(outbox)) == 1

    # One more pass, then notify again: the same ready state must stay silent.
    store = SqliteStore(str(database))
    loop = Loop(make_app(store, {"s": source}, executor))
    loop.pass_once()
    store.close()
    assert main(["notify", "-c", str(cfg), "--outbox", str(outbox)]) == EXIT_OK
    assert capsys.readouterr().out == ""
    assert len(_packets(outbox)) == 1


def test_c10_queued_and_working_stay_silent(tmp_path, monkeypatch, capsys):
    _fake_hermes(tmp_path, monkeypatch)
    cfg = _config(tmp_path)
    outbox = tmp_path / "outbox"
    _seed(
        tmp_path / "ledger.db",
        ticket_fixture(id="q1", key="file:q1", stage=Stage.QUEUED),
        ticket_fixture(id="w1", key="file:w1", stage=Stage.WORKING),
    )

    assert main(["notify", "-c", str(cfg), "--outbox", str(outbox)]) == EXIT_OK
    assert capsys.readouterr().out == ""
    assert not outbox.exists() or _packets(outbox) == []

    assert main(["notify", "-c", str(cfg), "--outbox", str(outbox), "--send"]) == EXIT_OK
    assert _send_calls(tmp_path / "hermes.log") == 0


def test_c10_dry_run_never_calls_the_channel(tmp_path, monkeypatch):
    log = _fake_hermes(tmp_path, monkeypatch)
    cfg = _config(tmp_path)
    outbox = tmp_path / "outbox"
    _seed(
        tmp_path / "ledger.db",
        ticket_fixture(id="d1", key="file:d1", stage=Stage.WAITING_REVIEW),
    )
    assert main(["notify", "-c", str(cfg), "--outbox", str(outbox)]) == EXIT_OK
    assert not log.exists()


def test_c10_send_failure_keeps_the_packet_for_the_next_run(tmp_path, monkeypatch, capsys):
    cfg = _config(tmp_path)
    outbox = tmp_path / "outbox"
    _seed(
        tmp_path / "ledger.db",
        ticket_fixture(
            id="fail1",
            key="file:fail1",
            stage=Stage.WAITING_ANSWER,
            pending_question="继续吗？",
        ),
    )
    _fake_hermes(tmp_path, monkeypatch, exit_code=7)

    assert main(["notify", "-c", str(cfg), "--outbox", str(outbox), "--send"]) == EXIT_FAILURE
    failure = capsys.readouterr().err
    assert "failed" in failure
    assert len(_packets(outbox)) == 1, "a failed send must stay pending"
    assert _sent(outbox) == []

    # Now the channel works: the kept packet is sent once and marked.
    _fake_hermes(tmp_path, monkeypatch, exit_code=0)
    assert main(["notify", "-c", str(cfg), "--outbox", str(outbox), "--send"]) == EXIT_OK
    assert _send_calls(tmp_path / "hermes.log") == 2
    assert len(_packets(outbox)) == 0
    assert len(_sent(outbox)) == 1


def test_c10_send_without_a_target_refuses_instead_of_guessing(tmp_path, monkeypatch, capsys):
    log = _fake_hermes(tmp_path, monkeypatch)
    cfg = _config(tmp_path, target=None)
    outbox = tmp_path / "outbox"
    _seed(
        tmp_path / "ledger.db",
        ticket_fixture(id="t1", key="file:t1", stage=Stage.WAITING_ANSWER, pending_question="?"),
    )

    assert (
        main(["notify", "-c", str(cfg), "--outbox", str(outbox), "--send"]) == EXIT_CONFIG
    )
    assert "notify.target" in capsys.readouterr().err
    assert not log.exists()


def test_c10_truncated_body_is_what_lands_in_the_outbox(tmp_path, monkeypatch, capsys):
    _fake_hermes(tmp_path, monkeypatch)
    cfg = _config(tmp_path)
    outbox = tmp_path / "outbox"
    _seed(
        tmp_path / "ledger.db",
        ticket_fixture(
            id="big",
            key="file:big",
            stage=Stage.WAITING_REVIEW,
            work_summary="长" * 2000,
            last_report=Report(status=REPORT_READY, summary="跑" * 3000, at=1.0),
        ),
    )
    assert main(["notify", "-c", str(cfg), "--outbox", str(outbox)]) == EXIT_OK
    assert capsys.readouterr().out  # the printed body is the real body

    body_file = next(outbox.glob("*.body"))
    raw = body_file.read_bytes()
    assert len(raw) <= BODY_LIMIT
    text = raw.decode("utf-8")
    assert "#ticket=big" in text, "the ledger path must survive truncation"
    assert text.rstrip().endswith(FOOTER)


def test_c10_packet_json_carries_the_contract_fields(tmp_path):
    outbox = FileOutbox(tmp_path / "outbox")
    ticket = ticket_fixture(
        id="json1",
        stage=Stage.UNDELIVERED,
        undelivered=True,
        retry_attempts=1,
        retry_at=99.0,
        rounds=1,
    )
    packet = packet_for(ticket, evidence=["runs/T-1/report.md"])
    outbox.put(packet)

    data = json.loads(_packets(tmp_path / "outbox")[0].read_text(encoding="utf-8"))
    assert data["ticket_id"] == "json1"
    assert data["stage"] == "undelivered"
    assert data["report_id"] == packet.report_id
    assert data["bytes"] == packet.bytes <= BODY_LIMIT
    assert data["evidence"] == ["runs/T-1/report.md"]
    assert data["body"] == packet.body
