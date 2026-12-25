"""A17 · one identity map for eight kinds of id (review §4.1).

The three assertions of the ticket:

* T-A17-1  given a ``taskId`` -> ticket / attempt / artifact list / acceptance.
* T-A17-2  given an ``asset_id`` (sha256) -> the runs that produced it and the
  runs that used it.
* T-A17-3  legacy rows without a link key are reported as "未匹配" and are not
  merged by title.

The tests build the *source* databases in the shape the real systems write
(read-only later), then ingest them into a fresh ``identity_map`` file.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from xys_superagent.adapters.identity_map_sqlite import IdentityMapStore
from xys_superagent.core.identity_map import (
    MATCHED,
    UNMATCHED,
    IdentityLink,
    asset_id_for_parts,
    make_attempt_id,
    parse_attempt_ref,
)

TEXT = [{"kind": "text", "text": "the quick brown fox"}]
ASSET = asset_id_for_parts(TEXT)


def _ledger(path: Path, tickets: list[dict]) -> str:
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE tickets ("
        " id TEXT PRIMARY KEY, key TEXT NOT NULL, source_id TEXT NOT NULL,"
        " external_id TEXT NOT NULL, workspace TEXT NOT NULL,"
        " payload TEXT NOT NULL, at REAL NOT NULL)"
    )
    for ticket in tickets:
        payload = {
            "rounds": ticket.pop("rounds", 0),
            "stage": ticket.pop("stage", "queued"),
            "assignment": ticket.pop("assignment", ""),
            "workspace": ticket.pop("workspace", "demo"),
            "executor": ticket.pop("executor", ""),
            "handbacks": ticket.pop("handbacks", 0),
            "blocked_reason": ticket.pop("blocked_reason", ""),
            "done": ticket.pop("done", False),
            "last_report": ticket.pop("last_report", None),
            "work_summary": ticket.pop("work_summary", ""),
        }
        conn.execute(
            "INSERT INTO tickets(id, key, source_id, external_id, workspace, payload, at)"
            " VALUES(?,?,?,?,?,?,?)",
            (
                ticket["id"],
                ticket.get("key", f"k:{ticket['id']}"),
                ticket.get("source_id", "file"),
                ticket.get("external_id", f"e-{ticket['id']}"),
                payload["workspace"],
                json.dumps(payload, ensure_ascii=False),
                ticket.get("at", 1000.0),
            ),
        )
    conn.commit()
    conn.close()
    return str(path)


def _contactor(path: Path, tasks: list[dict]) -> str:
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE tasks ("
        " taskId TEXT PRIMARY KEY, contextId TEXT NOT NULL,"
        " traceId TEXT NOT NULL DEFAULT '', agent TEXT NOT NULL,"
        " state TEXT NOT NULL, pending TEXT, error TEXT,"
        " createdAt REAL NOT NULL, updatedAt REAL NOT NULL,"
        " artifacts TEXT NOT NULL DEFAULT '[]', delegationDepth INTEGER DEFAULT 0,"
        " visitedAgents TEXT DEFAULT '[]', requiresReview INTEGER DEFAULT 1,"
        " originMessageId TEXT)"
    )
    for task in tasks:
        conn.execute(
            "INSERT INTO tasks(taskId, contextId, agent, state, createdAt, updatedAt,"
            " artifacts, originMessageId) VALUES(?,?,?,?,?,?,?,?)",
            (
                task["taskId"],
                task.get("contextId", "ctx-1"),
                task.get("agent", "dsh"),
                task.get("state", "completed"),
                task.get("createdAt", 1001.0),
                task.get("updatedAt", 1002.0),
                json.dumps(task.get("artifacts", []), ensure_ascii=False),
                task.get("originMessageId"),
            ),
        )
    conn.commit()
    conn.close()
    return str(path)


def _gpu(path: Path, jobs: list[dict], artifacts: list[dict]) -> str:
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE jobs (job_id TEXT PRIMARY KEY, run_id TEXT NOT NULL,"
        " spec_json TEXT NOT NULL, state TEXT NOT NULL, created_at REAL NOT NULL)"
    )
    conn.execute(
        "CREATE TABLE artifacts (job_id TEXT NOT NULL, path TEXT NOT NULL,"
        " size INTEGER NOT NULL, sha256 TEXT NOT NULL)"
    )
    for job in jobs:
        conn.execute(
            "INSERT INTO jobs(job_id, run_id, spec_json, state, created_at)"
            " VALUES(?,?,?,?,?)",
            (
                job["job_id"],
                job["run_id"],
                json.dumps(job.get("spec", {}), ensure_ascii=False),
                job.get("state", "succeeded"),
                job.get("created_at", 1100.0),
            ),
        )
    for artifact in artifacts:
        conn.execute(
            "INSERT INTO artifacts(job_id, path, size, sha256) VALUES(?,?,?,?)",
            (
                artifact["job_id"],
                artifact["path"],
                artifact.get("size", 10),
                artifact["sha256"],
            ),
        )
    conn.commit()
    conn.close()
    return str(path)


@pytest.fixture
def map_store(tmp_path: Path) -> IdentityMapStore:
    store = IdentityMapStore(str(tmp_path / "identity_map.db"))
    yield store
    store.close()


# -- T-A17-1 ---------------------------------------------------------------


def test_task_id_finds_ticket_attempt_artifacts_and_acceptance(
    tmp_path: Path, map_store: IdentityMapStore
) -> None:
    ledger = _ledger(
        tmp_path / "ledger.db",
        [
            {
                "id": "T1",
                "rounds": 1,
                "stage": "waiting_review",
                "assignment": "task-1",
                "last_report": {"status": "ready", "summary": "done", "at": 1003.0},
            }
        ],
    )
    contactor = _contactor(
        tmp_path / "tasks.db",
        [
            {
                "taskId": "task-1",
                "originMessageId": "T1:r1",
                "artifacts": [{"artifactId": "a1", "name": "agent-output", "parts": TEXT}],
            }
        ],
    )

    counts = map_store.build(ledger=ledger, contactor=contactor)
    assert counts["ledger"] == 1
    assert counts["contactor"] == 2  # the task plus its artifact
    assert counts["clusters"] == 1

    view = map_store.resolve("task", "task-1")
    assert view["members"]["ticket"] == ["T1"]
    assert view["members"]["attempt"] == ["T1:r1"]
    assert view["members"]["task"] == ["task-1"]
    assert view["members"]["asset"] == [ASSET]
    assert view["artifacts"] == [
        {
            "asset_id": ASSET,
            "relation": "task_artifact",
            "source_system": "contactor",
            "name": "agent-output",
        }
    ]
    # acceptance travels with the cluster: the business stage from the ledger
    # and the executor's own word from the bridge.
    stages = {
        entry["data"]["stage"]
        for entry in view["acceptance"]
        if entry["source_system"] == "ledger"
    }
    assert stages == {"waiting_review"}
    states = {
        entry["data"].get("state")
        for entry in view["acceptance"]
        if entry["source_system"] == "contactor" and entry["relation"] == "task"
    }
    assert states == {"completed"}
    assert view["dispatched_by"]  # who dispatched it is kept

    # One hop in the other direction must return the same cluster.
    backward = map_store.resolve("ticket", "T1")
    assert backward["cluster_id"] == view["cluster_id"]
    assert backward["members"]["task"] == ["task-1"]


# -- T-A17-2 ---------------------------------------------------------------


def test_asset_finds_producing_and_using_runs(
    tmp_path: Path, map_store: IdentityMapStore
) -> None:
    gpu = _gpu(
        tmp_path / "jobs.sqlite",
        [
            {
                "job_id": "job-prod",
                "run_id": "run-prod",
                "spec": {"spec_sha256": "x", "input_sha256": "unrelated"},
            },
            {
                "job_id": "job-use",
                "run_id": "run-use",
                "spec": {"spec_sha256": "y", "input_sha256": ASSET},
            },
        ],
        [{"job_id": "job-prod", "path": "out.bin", "sha256": ASSET}],
    )
    map_store.build(gpu=gpu)

    view = map_store.resolve("asset", ASSET)
    assert view["members"]["run"] == ["run-prod", "run-use"]
    assert view["produced_by_runs"] == ["run-prod"]
    assert view["used_by_runs"] == ["run-use"]

    produced = {
        link["run_id"]
        for link in view["links"]
        if link["relation"] == "gpu_output" and link["asset_id"] == ASSET
    }
    consumed = {
        link["run_id"]
        for link in view["links"]
        if link["relation"] == "gpu_input" and link["asset_id"] == ASSET
    }
    assert produced == {"run-prod"}
    assert consumed == {"run-use"}

    # And from a run back to the asset in one hop.
    producer = map_store.resolve("run", "run-prod")
    assert ASSET in producer["members"]["asset"]


# -- T-A17-3 ---------------------------------------------------------------


def test_unparseable_origin_is_unmatched_and_not_merged_by_title(
    tmp_path: Path, map_store: IdentityMapStore
) -> None:
    contactor = _contactor(
        tmp_path / "tasks.db",
        [
            {
                "taskId": "wave-task",
                "originMessageId": "wave-all-A17-1797174058568-1",
            }
        ],
    )
    # Two tickets with the *same title* and no association key.  A title match
    # would merge them; the map must not.
    ledger = _ledger(
        tmp_path / "ledger.db",
        [
            {"id": "T2", "rounds": 0, "work_summary": "同一个标题"},
            {"id": "T3", "rounds": 0, "work_summary": "同一个标题"},
        ],
    )
    map_store.build(ledger=ledger, contactor=contactor)

    task_view = map_store.resolve("task", "wave-task")
    assert task_view["members"] == {"task": ["wave-task"]}
    assert "ticket" not in task_view["members"]
    assert "未匹配" in task_view["unmatched"]["task"]

    left = map_store.resolve("ticket", "T2")
    right = map_store.resolve("ticket", "T3")
    assert left["members"]["ticket"] == ["T2"]
    assert right["members"]["ticket"] == ["T3"]
    assert left["members"]["event"] == ["file:e-T2"]
    assert right["members"]["event"] == ["file:e-T3"]
    assert left["cluster_id"] != right["cluster_id"]
    assert "未匹配" in left["unmatched"]["attempt"]

    missing = map_store.resolve("ticket", "no-such-ticket")
    assert missing["cluster_id"] is None
    assert "未匹配" in missing["unmatched"]["ticket"]


def test_task_id_is_bridge_scoped(tmp_path: Path, map_store: IdentityMapStore) -> None:
    # §4.1 line 104: a task is located by bridge instance + taskId.  The same
    # 16-hex id from two bridges must not merge two different runs.
    left = _contactor(
        tmp_path / "a.db", [{"taskId": "dup", "originMessageId": "T1:r1"}]
    )
    right = _contactor(
        tmp_path / "b.db", [{"taskId": "dup", "originMessageId": "T2:r1"}]
    )
    map_store.ingest_contactor(left, bridge_id="bridge-a")
    map_store.ingest_contactor(right, bridge_id="bridge-b")
    map_store.rebuild()

    bare = map_store.resolve("task", "dup")
    assert bare["cluster_id"] is None
    assert "桥实例" in bare["unmatched"]["task"]

    left_view = map_store.resolve("task", "bridge-a::dup")
    assert left_view["members"]["ticket"] == ["T1"]
    assert "T2" not in left_view["members"].get("ticket", [])
    right_view = map_store.resolve("task", "bridge-b::dup")
    assert right_view["members"]["ticket"] == ["T2"]


def test_build_is_idempotent(tmp_path: Path, map_store: IdentityMapStore) -> None:
    ledger = _ledger(tmp_path / "ledger.db", [{"id": "T1", "rounds": 1}])
    first = map_store.build(ledger=ledger)
    second = map_store.build(ledger=ledger)
    assert first["links"] == second["links"] == 1
    assert first["clusters"] == second["clusters"] == 1


# -- pure rules ------------------------------------------------------------


def test_block_identity_needs_both_columns() -> None:
    partial = IdentityLink(
        source_system="bb6", relation="block", block_id="blk-1"
    ).normalised()
    assert partial.match == UNMATCHED
    assert ("block", "blk-1@") not in partial.nodes()

    whole = IdentityLink(
        source_system="bb6", relation="block", block_id="blk-1", commit_id="c0ffee"
    ).normalised()
    assert whole.nodes() == (("block", "blk-1@c0ffee"),)


def test_attempt_id_round_trips_and_never_coerces() -> None:
    assert make_attempt_id("T1", 2) == "T1:r2"
    assert parse_attempt_ref("T1:r2") == ("T1", "T1:r2")
    assert parse_attempt_ref("wave-all-A17-1797174058568-1") is None
    assert parse_attempt_ref("T1") is None
    assert parse_attempt_ref("T1:r0") is None
    with pytest.raises(ValueError):
        make_attempt_id("a:b", 1)


def test_asset_digest_is_content_addressed() -> None:
    assert asset_id_for_parts(TEXT) == ASSET
    changed = [{"kind": "text", "text": "the quick brown fox!"}]
    assert asset_id_for_parts(changed) != ASSET
    # A non-text artifact is frozen as its canonical manifest, not by repr().
    manifest = [{"kind": "data", "data": {"x": 1}}]
    assert asset_id_for_parts(manifest) == asset_id_for_parts(manifest)
    assert asset_id_for_parts(manifest) != ASSET
