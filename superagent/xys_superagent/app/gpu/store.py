"""One local SQLite file is the whole GPU ledger.

Tables mirror the ticket: ``jobs`` (job_id / run_id / submit summary / receipt /
last heartbeat / state) and ``gpu_events`` (append-only state transitions),
plus ``artifacts`` for resume offsets and the publish check.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from typing import Any, Mapping, Optional

SCHEMA_VERSION = 1

_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    job_id              TEXT PRIMARY KEY,
    run_id              TEXT NOT NULL,
    spec_json           TEXT NOT NULL,
    spec_sha256         TEXT NOT NULL,
    state               TEXT NOT NULL,
    receipt_json        TEXT,
    remote_status_json  TEXT,
    cancel_ack_json     TEXT,
    last_heartbeat      REAL,
    last_probe_at       REAL,
    last_error          TEXT,
    dispatch_attempts   INTEGER NOT NULL DEFAULT 0,
    created_at          REAL NOT NULL,
    updated_at          REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS gpu_events (
    seq     INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id  TEXT NOT NULL,
    kind    TEXT NOT NULL,
    payload TEXT NOT NULL,
    at      REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS artifacts (
    job_id            TEXT NOT NULL,
    path              TEXT NOT NULL,
    size              INTEGER NOT NULL,
    sha256            TEXT NOT NULL,
    bytes_transferred INTEGER NOT NULL DEFAULT 0,
    resumed_from      INTEGER NOT NULL DEFAULT 0,
    published_at      REAL,
    PRIMARY KEY (job_id, path)
);
CREATE INDEX IF NOT EXISTS gpu_events_job ON gpu_events (job_id, seq);
"""

# Columns a caller may update; keep this closed so a typo cannot write garbage.
_UPDATABLE = {
    "state",
    "receipt_json",
    "remote_status_json",
    "cancel_ack_json",
    "last_heartbeat",
    "last_probe_at",
    "last_error",
    "dispatch_attempts",
}


class StoreError(RuntimeError):
    pass


class JobsStore:
    def __init__(self, path: str) -> None:
        self.path = path
        directory = os.path.dirname(os.path.abspath(path))
        if directory:
            os.makedirs(directory, exist_ok=True)
        self._conn = sqlite3.connect(path)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=FULL")
        self._conn.executescript(_SCHEMA)
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    # -- jobs ---------------------------------------------------------------
    def get(self, job_id: str) -> Optional[dict]:
        row = self._conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
        return dict(row) if row else None

    def create(self, spec: Mapping[str, Any], spec_sha256: str) -> dict:
        at = time.time()
        self._conn.execute(
            "INSERT INTO jobs (job_id, run_id, spec_json, spec_sha256, state, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                spec["job_id"],
                spec["run_id"],
                json.dumps(spec, ensure_ascii=False, sort_keys=True),
                spec_sha256,
                "pending",
                at,
                at,
            ),
        )
        self._conn.commit()
        self.add_event(spec["job_id"], "registered", {"spec_sha256": spec_sha256})
        return self.get(spec["job_id"])

    def update(self, job_id: str, **fields: Any) -> None:
        unknown = set(fields) - _UPDATABLE
        if unknown:
            raise StoreError("unknown job columns: %s" % ", ".join(sorted(unknown)))
        if not fields:
            return
        fields["updated_at"] = time.time()
        assignments = ", ".join("%s = ?" % key for key in fields)
        values = list(fields.values())
        values.append(job_id)
        self._conn.execute("UPDATE jobs SET %s WHERE job_id = ?" % assignments, values)
        self._conn.commit()

    def add_event(self, job_id: str, kind: str, payload: Mapping[str, Any] | None = None) -> None:
        self._conn.execute(
            "INSERT INTO gpu_events (job_id, kind, payload, at) VALUES (?, ?, ?, ?)",
            (job_id, kind, json.dumps(payload or {}, ensure_ascii=False, sort_keys=True), time.time()),
        )
        self._conn.commit()

    def events(self, job_id: str) -> list[dict]:
        rows = self._conn.execute(
            "SELECT seq, kind, payload, at FROM gpu_events WHERE job_id = ? ORDER BY seq", (job_id,)
        ).fetchall()
        return [
            {"seq": row["seq"], "kind": row["kind"], "payload": json.loads(row["payload"]), "at": row["at"]}
            for row in rows
        ]

    # -- artifacts ----------------------------------------------------------
    def record_artifact(
        self,
        job_id: str,
        path: str,
        size: int,
        sha256: str,
        bytes_transferred: int,
        resumed_from: int,
    ) -> None:
        self._conn.execute(
            "INSERT INTO artifacts (job_id, path, size, sha256, bytes_transferred, resumed_from, published_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(job_id, path) DO UPDATE SET size=excluded.size, sha256=excluded.sha256,"
            " bytes_transferred=excluded.bytes_transferred, resumed_from=excluded.resumed_from,"
            " published_at=excluded.published_at",
            (job_id, path, size, sha256, bytes_transferred, resumed_from, time.time()),
        )
        self._conn.commit()

    def artifacts(self, job_id: str) -> list[dict]:
        rows = self._conn.execute(
            "SELECT * FROM artifacts WHERE job_id = ? ORDER BY path", (job_id,)
        ).fetchall()
        return [dict(row) for row in rows]
