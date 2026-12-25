"""A41: ledger pointer from an attempt to the contactor process transcript.

The report says what the executor found; the raw process data (pi's JSONL)
stays in contactor's own store.  ``locate_transcript`` reads that store
read-only and extracts only header facts, and the loop records one
``attempt_trace`` row per (ticket, round) the first time a report arrives.
"""

from __future__ import annotations

import json
import sqlite3

from xys_superagent.adapters.trace_store import locate_transcript
from xys_superagent.app.loop import Loop
from xys_superagent.core.types import REPORT_READY, Report

from conftest import FakeExecutor, ScriptedSource, make_app, make_event


SESSION_ID = "01a2a8f6-fbac-755e-accb-1d7b6fa4ee68"
STARTED_AT = "2026-12-24T16:51:28.301Z"
CWD = "/mnt/d/code"


def _jsonl() -> str:
    lines = [
        {
            "type": "session",
            "version": 3,
            "id": SESSION_ID,
            "timestamp": STARTED_AT,
            "cwd": CWD,
        },
        {"type": "agent_start"},
        {"type": "turn_start"},
    ]
    return "\n".join(json.dumps(line, ensure_ascii=False) for line in lines) + "\n"


def _mini_tasks_db(
    path,
    *,
    task_id: str = "task-1",
    context_id: str = "ticket-ctx",
    agent: str = "pi",
    state: str = "completed",
    artifacts=None,
):
    connection = sqlite3.connect(str(path))
    connection.execute(
        "CREATE TABLE tasks ("
        " taskId TEXT PRIMARY KEY,"
        " contextId TEXT,"
        " agent TEXT,"
        " state TEXT,"
        " artifacts TEXT)"
    )
    connection.execute(
        "INSERT INTO tasks(taskId, contextId, agent, state, artifacts)"
        " VALUES(?,?,?,?,?)",
        (task_id, context_id, agent, state, artifacts),
    )
    connection.commit()
    connection.close()
    return path


def _stdout_artifact(text: str, *, artifact_id: str = "art-stdout") -> list[dict]:
    return [
        {
            "artifactId": artifact_id,
            "name": "stdout",
            "description": "pi 的 stdout",
            "parts": [{"kind": "text", "text": text}],
            "append": False,
        }
    ]


def _config(tasks_db) -> dict:
    return {"executor": {"kind": "contactor", "tasks_db": str(tasks_db)}}


def test_locate_transcript_parses_first_session_line_and_sizes(tmp_path):
    text = _jsonl()
    artifacts = json.dumps(_stdout_artifact(text), ensure_ascii=False)
    db = _mini_tasks_db(tmp_path / "tasks.db", artifacts=artifacts)

    located = locate_transcript(_config(db), "task-1")

    assert located is not None
    assert located["store"] == "contactor.tasks"
    assert located["taskId"] == "task-1"
    assert located["ticket_id"] == "ticket-ctx"
    assert located["agent"] == "pi"
    assert located["state"] == "completed"
    assert located["artifact_id"] == "art-stdout"
    assert located["name"] == "stdout"
    assert located["bytes"] == len(text)
    assert located["lines"] == 3
    assert located["session_id"] == SESSION_ID
    assert located["session_started_at"] == STARTED_AT
    assert located["cwd"] == CWD


def test_locate_transcript_falls_back_to_first_artifact(tmp_path):
    text = _jsonl()
    artifacts = json.dumps(
        [
            {
                "artifactId": "art-first",
                "name": "events",
                "parts": [{"kind": "text", "text": text}],
            }
        ]
    )
    db = _mini_tasks_db(tmp_path / "tasks.db", artifacts=artifacts)

    located = locate_transcript(_config(db), "task-1")

    assert located is not None
    assert located["name"] == "events"
    assert located["artifact_id"] == "art-first"
    assert located["session_id"] == SESSION_ID


def test_locate_transcript_returns_none_on_missing_or_broken_store(tmp_path):
    assert (
        locate_transcript(_config(tmp_path / "absent.db"), "task-1") is None
    )

    empty = _mini_tasks_db(tmp_path / "empty.db", artifacts=None)
    assert locate_transcript(_config(empty), "task-1") is None

    broken_json = _mini_tasks_db(
        tmp_path / "broken_json.db", artifacts="{not json"
    )
    assert locate_transcript(_config(broken_json), "task-1") is None

    bad_header = _mini_tasks_db(
        tmp_path / "bad_header.db",
        artifacts=json.dumps(_stdout_artifact("not-json\nsecond\n")),
    )
    assert locate_transcript(_config(bad_header), "task-1") is None

    good = _mini_tasks_db(
        tmp_path / "good.db", artifacts=json.dumps(_stdout_artifact(_jsonl()))
    )
    assert locate_transcript(_config(good), "other-task") is None


def test_loop_writes_attempt_trace_once_per_round(tmp_path, store):
    text = _jsonl()
    db = _mini_tasks_db(
        tmp_path / "tasks.db",
        task_id="A1",
        artifacts=json.dumps(_stdout_artifact(text), ensure_ascii=False),
    )
    executor = FakeExecutor(
        {
            "A1": [
                Report(status=REPORT_READY, summary="done"),
                Report(status=REPORT_READY, summary="done"),
            ]
        }
    )
    source = ScriptedSource([make_event()])
    app = make_app(store, {"file": source}, executor)
    app.config = _config(db)

    loop = Loop(app)
    loop.pass_once()
    loop.pass_once()

    traces = [r for r in store.since(None) if r.kind == "attempt_trace"]
    assert len(traces) == 1
    record = traces[0]
    ticket = next(iter(loop.tickets.values()))
    assert record.key == f"attempt_trace:{ticket.id}:r{ticket.rounds}"
    payload = record.payload
    assert payload["ticket_id"] == ticket.id
    assert payload["round"] == ticket.rounds == 1
    assert payload["attempt_id"] == f"{ticket.id}:r1"
    assert payload["assignment"] == "A1"
    assert payload["agent"] == "pi"
    assert payload["session_id"] == SESSION_ID
    assert payload["artifact_id"] == "art-stdout"
    assert payload["bytes"] == len(text)
    assert payload["lines"] == 3
    assert payload["cwd"] == CWD
    assert "at" in payload


def test_loop_skips_attempt_trace_when_transcript_is_unavailable(tmp_path, store):
    executor = FakeExecutor({"A1": [Report(status=REPORT_READY, summary="done")]})
    source = ScriptedSource([make_event()])
    app = make_app(store, {"file": source}, executor)
    app.config = _config(tmp_path / "missing.db")

    Loop(app).pass_once()

    traces = [r for r in store.since(None) if r.kind == "attempt_trace"]
    assert traces == []
