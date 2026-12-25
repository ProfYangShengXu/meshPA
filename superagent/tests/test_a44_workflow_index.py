"""A44: workflow index -- attempt executor/agent, workflow_spec, workflow CLI."""

from __future__ import annotations

import json

from xys_superagent.app.cli import main as cli_main
from xys_superagent.app.loop import Loop
from xys_superagent.core.types import Report, Trigger, WorkRef

from conftest import FakeExecutor, ScriptedSource, make_app, ticket_fixture


def _evidence_event(
    external_id: str = "e1",
    *,
    executor: str = "pi-exec",
    agent: str = "pi-agent",
    created_at: float = 1000.0,
) -> Trigger:
    return Trigger(
        source_id="file",
        external_id=external_id,
        actor="alice",
        actor_kind="person",
        text="please fix the parser",
        work=WorkRef(
            workspace="demo",
            scope_paths=("src/parser",),
            summary="please fix the parser",
            executor=executor,
            agent=agent,
        ),
        mentions_agent=True,
        thread="T1",
        created_at=created_at,
    )


def _records(store, kind: str):
    return [record for record in store.since(None) if record.kind == kind]


def test_workflow_attempt_records_executor_and_agent(store):
    executor = FakeExecutor()
    loop = Loop(
        make_app(
            store,
            {"s": ScriptedSource([_evidence_event()])},
            executor,
            clock=lambda: 1000.0,
        )
    )
    loop.pass_once()

    attempts = _records(store, "workflow_attempt")
    assert len(attempts) == 1
    payload = attempts[0].payload
    ticket_id = next(iter(loop.tickets))
    assert payload["ticket_id"] == ticket_id
    assert payload["workflow_id"] == ticket_id
    assert payload["node_id"] == "main"
    assert payload["attempt_no"] == 1
    assert payload["executor"] == "pi-exec"
    assert payload["agent"] == "pi-agent"
    assert payload["assignment"] == "A1"


def test_workflow_spec_is_written_once_even_when_dispatch_retries(store):
    class FlakyExecutor(FakeExecutor):
        def __init__(self) -> None:
            super().__init__()
            self.fail_once = True

        def hand_off(self, mandate, work):
            if self.fail_once:
                self.fail_once = False
                raise RuntimeError("transient dispatch failure")
            return super().hand_off(mandate, work)

    clock = [1000.0]
    executor = FlakyExecutor()
    loop = Loop(
        make_app(
            store,
            {"s": ScriptedSource([_evidence_event()])},
            executor,
            clock=lambda: clock[0],
        )
    )
    loop.pass_once()  # spec is written, hand-off fails -> undelivered
    clock[0] = 1005.0
    loop.pass_once()  # retry reaches the spec step again; no second row

    specs = _records(store, "workflow_spec")
    assert len(specs) == 1
    record = specs[0]
    ticket_id = next(iter(loop.tickets))
    assert record.key == f"workflow_spec:{ticket_id}:r1"
    payload = record.payload
    assert payload["workflow_id"] == ticket_id
    assert payload["revision"] == 1
    assert payload["ticket_id"] == ticket_id
    assert payload["spec_digest"]
    assert payload["nodes"] == [
        {
            "node_id": "main",
            "executor": "pi-exec",
            "depends_on": [],
            "inputs": [],
            "outputs": [],
            "resources": [],
            "max_attempts": 1,
        }
    ]
    assert isinstance(payload["at"], float)
    assert len(_records(store, "workflow_attempt")) == 1


def test_workflow_cli_json_has_spec_runs_attempts_and_ticket_summary(
    tmp_path, store, capsys
):
    executor = FakeExecutor({"A1": [Report(status="ready", summary="ok", at=1002.0)]})
    loop = Loop(
        make_app(
            store,
            {"s": ScriptedSource([_evidence_event()])},
            executor,
            clock=lambda: 1000.0,
        )
    )
    loop.pass_once()
    loop.pass_once()
    ticket_id = next(iter(loop.tickets))

    config = tmp_path / "config.toml"
    config.write_text(
        f'[app]\ndatabase = "{str(store.path).replace(chr(92), "/")}"\n',
        encoding="utf-8",
    )

    assert cli_main(["workflow", ticket_id, "--config", str(config), "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert set(data) == {"workflow_id", "spec", "runs", "tickets"}
    assert data["workflow_id"] == ticket_id
    spec = data["spec"]
    assert spec["workflow_id"] == ticket_id
    assert spec["revision"] == 1
    assert spec["spec_digest"]
    assert spec["ticket_id"] == ticket_id
    assert spec["nodes"][0]["node_id"] == "main"
    assert spec["nodes"][0]["executor"] == "pi-exec"

    assert len(data["runs"]) == 1
    run = data["runs"][0]
    assert set(run) == {
        "run_id",
        "ticket_id",
        "spec_revision",
        "spec_digest",
        "started_at",
        "nodes",
    }
    assert run["run_id"] == f"{ticket_id}:r1"
    assert run["ticket_id"] == ticket_id
    assert run["spec_revision"] == 1
    assert run["spec_digest"] == spec["spec_digest"]
    assert run["nodes"][0]["node_id"] == "main"
    attempt = run["nodes"][0]["attempts"][0]
    assert set(attempt) == {
        "attempt_no",
        "assignment",
        "ticket_id",
        "executor",
        "agent",
        "at",
    }
    assert attempt["attempt_no"] == 1
    assert attempt["assignment"] == "A1"
    assert attempt["ticket_id"] == ticket_id
    assert attempt["executor"] == "pi-exec"
    assert attempt["agent"] == "pi-agent"
    assert attempt["at"] == 1000.0

    assert len(data["tickets"]) == 1
    summary = data["tickets"][0]
    assert summary["id"] == ticket_id
    assert summary["stage"] == "waiting_review"
    assert summary["done"] is False
    assert summary["last_report"]["status"] == "ready"

    assert cli_main(["workflow", ticket_id, "--config", str(config)]) == 0
    human = capsys.readouterr().out
    assert f"workflow {ticket_id}" in human
    assert "revision=1" in human
    assert "node main" in human
    assert "executor=pi-exec" in human
    assert "agent=pi-agent" in human


def test_workflow_cli_gracefully_shows_missing_spec(tmp_path, capsys):
    from xys_superagent.adapters.store_sqlite import SqliteStore
    from xys_superagent.core.types import Record

    database = tmp_path / "legacy.db"
    store = SqliteStore(str(database))
    try:
        store.append(
            Record(
                key="workflow_attempt:t1:r1:main",
                kind="workflow_attempt",
                payload={
                    "ticket_id": "t1",
                    "run_id": "t1:r1",
                    "workflow_id": "t1",
                    "spec_revision": 1,
                    "spec_digest": "abc",
                    "node_id": "main",
                    "attempt_no": 1,
                    "assignment": "A1",
                    "executor": "pi-exec",
                    "agent": "pi-agent",
                    "at": 1000.0,
                },
            )
        )
        store.append(
            Record(
                key="t1",
                kind="ticket",
                payload=ticket_fixture(id="t1", key="file:e1").to_dict(),
            )
        )
    finally:
        store.close()
    config = tmp_path / "config.toml"
    config.write_text(
        f'[app]\ndatabase = "{str(database).replace(chr(92), "/")}"\n',
        encoding="utf-8",
    )

    assert cli_main(["workflow", "t1", "--config", str(config), "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["spec"] is None
    assert len(data["runs"]) == 1
    assert data["runs"][0]["nodes"][0]["attempts"][0]["executor"] == "pi-exec"
    assert data["tickets"][0]["id"] == "t1"

    assert cli_main(["workflow", "t1", "--config", str(config)]) == 0
    human = capsys.readouterr().out
    assert "未记录" in human
    assert "assignment=A1" in human


def test_readonly_records_fallback_sees_wal_tail(tmp_path, monkeypatch):
    from xys_superagent.adapters.store_sqlite import SqliteStore
    from xys_superagent.app import cli
    from xys_superagent.core.types import Record

    database = tmp_path / "live.db"
    store = SqliteStore(str(database))
    try:
        store.append(Record("wal-tail", "note", {"value": 1}))
        real_connect = cli.sqlite3.connect

        def connect(target, *args, **kwargs):
            if isinstance(target, str) and target.startswith("file:"):
                raise cli.sqlite3.OperationalError("disk I/O error")
            return real_connect(target, *args, **kwargs)

        monkeypatch.setattr(cli.sqlite3, "connect", connect)
        rows = cli._readonly_records({"app": {"database": str(database)}})
    finally:
        store.close()
    assert any(record.key == "wal-tail" for record in rows)
