"""SQLite persistence for the identity map of review §4.1.

This adapter is the only place that knows where the other systems keep their
rows.  It **never writes** to those databases: each ``ingest_*`` opens the
source read-only and copies a *fact* (an :class:`IdentityLink`) into its own
``identity_map`` database.  The source schemas therefore stay exactly as they
are; no migration, no back-fill, no new column in the ledgers.

Schema (three tables, one per concern)::

    identity_link           one observed association (all eight kinds optional)
    identity_cluster        one connected identity, plus its unmatched report
    identity_cluster_member one row per id, PRIMARY KEY(kind, value)

``identity_cluster_member`` is what makes "任一 ID 一跳反查到全部" true: a
lookup by any id is a single indexed ``SELECT ... WHERE kind=? AND value=?``
followed by a primary-key join to the cluster.

``match`` is deliberately two-valued:

* ``matched``   the record's explicit keys could be read; any family it does
  not carry is reported in ``unmatched`` but nothing is guessed.
* ``unmatched`` the record carried a reference that could **not** be
  interpreted (an ``origin`` that is not ``ticket:rN``, a block without its
  commit).  The reason is stored; the record is never merged by title.
"""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence

from ..core.identity_map import (
    KINDS,
    MATCHED,
    UNMATCHED,
    IdentityLink,
    asset_id_for_parts,
    cluster_links,
    make_attempt_id,
    parse_attempt_ref,
)

SCHEMA_VERSION = 1

SCHEMA = """
CREATE TABLE IF NOT EXISTS identity_link (
    link_id         INTEGER PRIMARY KEY AUTOINCREMENT,
    source_system   TEXT NOT NULL,
    relation        TEXT NOT NULL,
    ticket_id       TEXT,
    attempt_id      TEXT,
    task_id         TEXT,
    bridge_id       TEXT NOT NULL DEFAULT '',
    run_id          TEXT,
    block_id        TEXT,
    commit_id       TEXT,
    asset_id        TEXT,
    source_id       TEXT,
    external_id     TEXT,
    question_id     TEXT,
    answer_id       TEXT,
    executor_handle TEXT NOT NULL DEFAULT '',
    dispatched_by   TEXT NOT NULL DEFAULT '',
    scope           TEXT NOT NULL DEFAULT '',
    observed_at     REAL,
    acceptance      TEXT,
    raw_ref         TEXT NOT NULL,
    match           TEXT NOT NULL CHECK (match IN ('matched', 'unmatched')),
    unmatched_reason TEXT NOT NULL DEFAULT '',
    cluster_id      INTEGER
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_identity_link_raw
    ON identity_link (source_system, raw_ref);
CREATE INDEX IF NOT EXISTS ix_identity_link_ticket ON identity_link (ticket_id);
CREATE INDEX IF NOT EXISTS ix_identity_link_attempt ON identity_link (attempt_id);
CREATE INDEX IF NOT EXISTS ix_identity_link_task ON identity_link (task_id);
CREATE INDEX IF NOT EXISTS ix_identity_link_run ON identity_link (run_id);
CREATE INDEX IF NOT EXISTS ix_identity_link_block ON identity_link (block_id, commit_id);
CREATE INDEX IF NOT EXISTS ix_identity_link_asset ON identity_link (asset_id);
CREATE INDEX IF NOT EXISTS ix_identity_link_event
    ON identity_link (source_id, external_id);
CREATE INDEX IF NOT EXISTS ix_identity_link_question ON identity_link (question_id);
CREATE INDEX IF NOT EXISTS ix_identity_link_answer ON identity_link (answer_id);

CREATE TABLE IF NOT EXISTS identity_cluster (
    cluster_id    INTEGER PRIMARY KEY,
    members       TEXT NOT NULL,
    acceptance    TEXT NOT NULL,
    dispatched_by TEXT NOT NULL,
    scope         TEXT NOT NULL,
    first_seen    REAL,
    unmatched     TEXT NOT NULL,
    sort_key      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS identity_cluster_member (
    cluster_id INTEGER NOT NULL,
    kind       TEXT NOT NULL,
    value      TEXT NOT NULL,
    PRIMARY KEY (kind, value)
);

CREATE TABLE IF NOT EXISTS identity_meta (
    name  TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


class SourceUnreadable(RuntimeError):
    """A source database cannot be read without touching it."""


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _connect_source(path: str) -> sqlite3.Connection:
    """Open ``path`` strictly read-only.

    A live WAL database sometimes refuses ``mode=ro`` because it needs the shm
    file.  ``immutable=1`` is not used silently here: it can hide the WAL tail.
    Instead the caller is told to snapshot ``.db`` + ``-wal`` + ``-shm``.
    """

    resolved = str(Path(path).expanduser().resolve())
    if not os.path.exists(resolved):
        raise SourceUnreadable(f"source database does not exist: {resolved}")
    uri = Path(resolved).as_uri() + "?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True)
        conn.execute("SELECT 1")
        conn.row_factory = sqlite3.Row
        return conn
    except sqlite3.Error as exc:
        raise SourceUnreadable(
            f"cannot open {resolved} read-only: {exc}. "
            "A live WAL database must be snapshotted first: copy the .db, "
            "-wal and -shm files to a scratch directory and pass that path. "
            "The identity map never writes to a source ledger."
        ) from exc


@contextmanager
def _source(path: str) -> Iterator[sqlite3.Connection]:
    conn = _connect_source(path)
    try:
        yield conn
    finally:
        conn.close()


def _table_names(conn: sqlite3.Connection) -> set[str]:
    return {
        str(row[0])
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }


class IdentityMapStore:
    """One ``identity_map`` SQLite file.  Safe to rebuild from sources at will."""

    def __init__(self, path: str) -> None:
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).expanduser().resolve().parent.mkdir(
                parents=True, exist_ok=True
            )
        self._conn = sqlite3.connect(self.path)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.executescript(SCHEMA)
        row = self._conn.execute(
            "SELECT value FROM identity_meta WHERE name='schema_version'"
        ).fetchone()
        if row is None:
            with self._tx():
                self._conn.execute(
                    "INSERT INTO identity_meta(name, value) VALUES('schema_version', ?)",
                    (str(SCHEMA_VERSION),),
                )
        elif int(row["value"]) != SCHEMA_VERSION:
            raise RuntimeError(
                f"identity map schema {row['value']} != expected {SCHEMA_VERSION}"
            )

    # -- plumbing ------------------------------------------------------------

    @contextmanager
    def _tx(self) -> Iterator[None]:
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise
        else:
            self._conn.execute("COMMIT")

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> "IdentityMapStore":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -- ingest: each source is read-only ------------------------------------

    def ingest_ledger(self, path: str) -> int:
        """Copy ticket facts out of a superagent ledger (``SqliteStore``)."""

        added = 0
        with _source(path) as conn:
            if "tickets" not in _table_names(conn):
                raise SourceUnreadable(f"{path} has no tickets table")
            rows = conn.execute(
                "SELECT id, key, source_id, external_id, workspace, payload, at"
                " FROM tickets ORDER BY at, id"
            ).fetchall()
            with self._tx():
                for row in rows:
                    added += self._ingest_ledger_row(row, path)
        return added

    def _ingest_ledger_row(self, row: Mapping[str, Any], path: str) -> int:
        try:
            payload = json.loads(row["payload"] or "{}")
        except ValueError:
            payload = {}
        ticket_id = str(row["id"] or "").strip()
        if not ticket_id:
            return 0
        source_id = str(row["source_id"] or payload.get("source_id") or "").strip()
        external_id = str(
            row["external_id"] or payload.get("external_id") or ""
        ).strip()
        rounds = int(payload.get("rounds") or 0)
        attempt_id = None
        match = MATCHED
        reason = ""
        if rounds >= 1:
            try:
                attempt_id = make_attempt_id(ticket_id, rounds)
            except ValueError as exc:
                match = UNMATCHED
                reason = f"rounds={rounds} 无法构成 attempt_id: {exc}"
        else:
            match = UNMATCHED
            reason = "rounds=0：没有 attempt_id，反查不到 task/run/asset"
        if not source_id or not external_id:
            match = UNMATCHED
            reason = (reason + "; " if reason else "") + "入口事件键 source_id/external_id 不完整"
        stage = str(payload.get("stage") or "")
        report = payload.get("last_report") or {}
        acceptance = {
            "stage": stage,
            "report_status": report.get("status"),
            "report_summary": report.get("summary"),
            "report_at": report.get("at"),
            "blocked_reason": payload.get("blocked_reason") or "",
            "handbacks": payload.get("handbacks") or 0,
            "done": bool(payload.get("done")),
        }
        link = IdentityLink(
            source_system="ledger",
            relation="ticket",
            ticket_id=ticket_id,
            attempt_id=attempt_id,
            source_id=source_id or None,
            external_id=external_id or None,
            executor_handle=str(payload.get("assignment") or "").strip(),
            dispatched_by=str(payload.get("executor") or "").strip()
            or (f"source:{source_id}" if source_id else "ledger"),
            scope=str(payload.get("workspace") or row["workspace"] or "").strip(),
            observed_at=float(row["at"] or 0.0) or None,
            acceptance=acceptance,
            raw_ref=f"ledger:ticket:{ticket_id}",
            match=match,
            unmatched_reason=reason,
        )
        return self._insert_link(link)

    def ingest_contactor(self, path: str, *, bridge_id: str = "contactor") -> int:
        """Copy task facts out of a contactor ``tasks.db`` (read-only).

        ``bridge_id`` names the bridge instance that issued the task ids
        (§4.1 line 104).  Ingestion of a second bridge must pass a different
        name; otherwise the two instances cannot be told apart and a shared
        task id would be refused as ambiguous at clustering time.
        """

        added = 0
        with _source(path) as conn:
            if "tasks" not in _table_names(conn):
                raise SourceUnreadable(f"{path} has no tasks table")
            rows = conn.execute(
                "SELECT taskId, contextId, traceId, agent, state, pending, error,"
                " originMessageId, artifacts, createdAt, updatedAt"
                " FROM tasks ORDER BY createdAt, taskId"
            ).fetchall()
            with self._tx():
                for row in rows:
                    added += self._ingest_contactor_row(row, str(bridge_id))
        return added

    def _ingest_contactor_row(
        self, row: Mapping[str, Any], bridge_id: str
    ) -> int:
        task_id = str(row["taskId"] or "").strip()
        if not task_id:
            return 0
        origin = str(row["originMessageId"] or "").strip()
        parsed = parse_attempt_ref(origin)
        ticket_id = parsed[0] if parsed else None
        attempt_id = parsed[1] if parsed else None
        match = MATCHED if parsed else UNMATCHED
        reason = ""
        if not parsed:
            reason = (
                f"originMessageId={origin!r} 不是 ticket_id:rN；"
                "缺关联键，按规则不按标题合并"
            )
        observed = float(row["updatedAt"] or row["createdAt"] or 0.0) or None
        acceptance = {
            "state": str(row["state"] or ""),
            "pending": row["pending"],
            "error": row["error"],
            "agent": row["agent"],
            "origin_message_id": origin,
            "updated_at": float(row["updatedAt"] or 0.0) or None,
        }
        added = self._insert_link(
            IdentityLink(
                source_system="contactor",
                relation="task",
                ticket_id=ticket_id,
                attempt_id=attempt_id,
                task_id=task_id,
                bridge_id=bridge_id,
                executor_handle=task_id,
                dispatched_by=f"contactor:{row['agent']}" if row["agent"] else "contactor",
                scope=f"context:{row['contextId']}" if row["contextId"] else "",
                observed_at=observed,
                acceptance=acceptance,
                raw_ref=f"contactor:{bridge_id}:task:{task_id}",
                match=match,
                unmatched_reason=reason,
            )
        )
        try:
            artifacts = json.loads(row["artifacts"] or "[]")
        except ValueError:
            artifacts = []
        for index, artifact in enumerate(artifacts if isinstance(artifacts, list) else []):
            if not isinstance(artifact, Mapping):
                continue
            parts = artifact.get("parts") or []
            if not isinstance(parts, list) or not parts:
                continue
            digest = asset_id_for_parts(parts)
            label = str(artifact.get("artifactId") or index)
            added += self._insert_link(
                IdentityLink(
                    source_system="contactor",
                    relation="task_artifact",
                    ticket_id=ticket_id,
                    attempt_id=attempt_id,
                    task_id=task_id,
                    bridge_id=bridge_id,
                    asset_id=digest,
                    executor_handle=task_id,
                    dispatched_by="contactor",
                    scope=f"context:{row['contextId']}" if row["contextId"] else "",
                    observed_at=observed,
                    acceptance={
                        "artifact_id": str(artifact.get("artifactId") or ""),
                        "name": str(artifact.get("name") or ""),
                        "parts": len(parts),
                    },
                    raw_ref=f"contactor:{bridge_id}:task:{task_id}:artifact:{label}",
                    match=match,
                    unmatched_reason=reason,
                )
            )
        return added

    def ingest_gpu(self, path: str) -> int:
        """Copy run/asset facts out of a GPU ``JobsStore`` ledger (read-only)."""

        added = 0
        with _source(path) as conn:
            tables = _table_names(conn)
            if "jobs" not in tables:
                raise SourceUnreadable(f"{path} has no jobs table")
            jobs = conn.execute(
                "SELECT job_id, run_id, spec_json, state, created_at FROM jobs"
            ).fetchall()
            with self._tx():
                for job in jobs:
                    added += self._ingest_gpu_job(job)
            if "artifacts" in tables:
                artifacts = conn.execute(
                    "SELECT a.job_id, a.path, a.size, a.sha256, j.run_id"
                    " FROM artifacts a LEFT JOIN jobs j ON j.job_id = a.job_id"
                ).fetchall()
                with self._tx():
                    for artifact in artifacts:
                        added += self._ingest_gpu_artifact(artifact)
        return added

    def _ingest_gpu_job(self, job: Mapping[str, Any]) -> int:
        job_id = str(job["job_id"] or "").strip()
        run_id = str(job["run_id"] or "").strip()
        if not job_id:
            return 0
        try:
            spec = json.loads(job["spec_json"] or "{}")
        except ValueError:
            spec = {}
        match = MATCHED if run_id else UNMATCHED
        reason = "" if run_id else "job 没有 run_id"
        added = self._insert_link(
            IdentityLink(
                source_system="gpu",
                relation="gpu_job",
                run_id=run_id or None,
                dispatched_by="gpu-runner",
                scope=f"job:{job_id}",
                observed_at=float(job["created_at"] or 0.0) or None,
                acceptance={
                    "state": str(job["state"] or ""),
                    "job_id": job_id,
                    "spec_sha256": spec.get("spec_sha256"),
                },
                raw_ref=f"gpu:job:{job_id}",
                match=match,
                unmatched_reason=reason,
            )
        )
        input_sha = str(spec.get("input_sha256") or "").strip()
        if run_id and input_sha:
            added += self._insert_link(
                IdentityLink(
                    source_system="gpu",
                    relation="gpu_input",
                    run_id=run_id,
                    asset_id=input_sha,
                    dispatched_by="gpu-runner",
                    scope=f"job:{job_id}",
                    observed_at=float(job["created_at"] or 0.0) or None,
                    acceptance={"input_of": job_id},
                    raw_ref=f"gpu:job:{job_id}:input",
                    match=MATCHED,
                )
            )
        return added

    def _ingest_gpu_artifact(self, artifact: Mapping[str, Any]) -> int:
        job_id = str(artifact["job_id"] or "").strip()
        run_id = str(artifact["run_id"] or "").strip()
        sha256 = str(artifact["sha256"] or "").strip()
        path = str(artifact["path"] or "").strip()
        if not (job_id and sha256):
            return 0
        match = MATCHED if run_id else UNMATCHED
        reason = "" if run_id else "artifact 所属 job 没有 run_id"
        return self._insert_link(
            IdentityLink(
                source_system="gpu",
                relation="gpu_output",
                run_id=run_id or None,
                asset_id=sha256,
                dispatched_by="gpu-runner",
                scope=f"job:{job_id}",
                acceptance={
                    "job_id": job_id,
                    "path": path,
                    "size": int(artifact["size"] or 0),
                },
                raw_ref=f"gpu:job:{job_id}:out:{path}",
                match=match,
                unmatched_reason=reason,
            )
        )

    def _insert_link(self, link: IdentityLink) -> int:
        link = link.normalised()
        if not link.raw_ref:
            raise ValueError("identity link needs a raw_ref dedup key")
        cur = self._conn.execute(
            "INSERT OR IGNORE INTO identity_link("
            " source_system, relation, ticket_id, attempt_id, task_id, bridge_id,"
            " run_id, block_id, commit_id, asset_id, source_id, external_id,"
            " question_id, answer_id, executor_handle, dispatched_by, scope,"
            " observed_at, acceptance, raw_ref, match, unmatched_reason)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                link.source_system,
                link.relation,
                link.ticket_id,
                link.attempt_id,
                link.task_id,
                link.bridge_id,
                link.run_id,
                link.block_id,
                link.commit_id,
                link.asset_id,
                link.source_id,
                link.external_id,
                link.question_id,
                link.answer_id,
                link.executor_handle,
                link.dispatched_by,
                link.scope,
                link.observed_at,
                _dumps(link.acceptance) if link.acceptance else None,
                link.raw_ref,
                link.match,
                link.unmatched_reason,
            ),
        )
        return 1 if cur.rowcount else 0

    # -- clustering ----------------------------------------------------------

    def rebuild(self) -> int:
        """Recompute the connected identities from every stored link."""

        rows = self._conn.execute("SELECT * FROM identity_link ORDER BY link_id").fetchall()
        payload: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            item["acceptance"] = json.loads(item["acceptance"]) if item["acceptance"] else None
            payload.append(item)

        # §4.1 line 104: a task is located by *bridge instance + taskId*.
        # One task id seen on two bridges is two tasks; rewriting the cluster
        # key to ``bridge::taskId`` keeps them apart instead of silently
        # merging two runs that happen to share a 16-hex string.
        by_task: dict[str, set[str]] = {}
        for item in payload:
            task_id = item.get("task_id")
            bridge_id = item.get("bridge_id")
            if task_id and bridge_id:
                by_task.setdefault(str(task_id), set()).add(str(bridge_id))
        ambiguous = {
            task_id for task_id, bridges in by_task.items() if len(bridges) > 1
        }
        for item in payload:
            task_id = item.get("task_id")
            if task_id in ambiguous:
                bridge_id = str(item.get("bridge_id") or "?")
                item["task_id"] = f"{bridge_id}::{task_id}"
                item["match"] = UNMATCHED
                item["unmatched_reason"] = (
                    f"taskId={task_id!r} 出现在多个桥实例 {sorted(by_task[str(task_id)])}；"
                    "按 §4.1 需「桥实例 + taskId」联合定位，拒绝合并"
                )
        clusters = cluster_links(payload)
        with self._tx():
            self._conn.execute("DELETE FROM identity_cluster_member")
            self._conn.execute("DELETE FROM identity_cluster")
            self._conn.execute("UPDATE identity_link SET cluster_id = NULL")
            for index, cluster in enumerate(clusters, start=1):
                self._conn.execute(
                    "INSERT INTO identity_cluster(cluster_id, members, acceptance,"
                    " dispatched_by, scope, first_seen, unmatched, sort_key)"
                    " VALUES(?,?,?,?,?,?,?,?)",
                    (
                        index,
                        _dumps(cluster.members),
                        _dumps(cluster.acceptance),
                        _dumps(cluster.dispatched_by),
                        _dumps(cluster.scope),
                        cluster.first_seen,
                        _dumps(cluster.unmatched),
                        _dumps([cluster.members.get("ticket", [""])[0], cluster.first_seen]),
                    ),
                )
                for kind, values in cluster.members.items():
                    for value in values:
                        self._conn.execute(
                            "INSERT OR REPLACE INTO identity_cluster_member"
                            "(cluster_id, kind, value) VALUES(?,?,?)",
                            (index, kind, value),
                        )
                for link_id in cluster.link_ids:
                    self._conn.execute(
                        "UPDATE identity_link SET cluster_id=? WHERE link_id=?",
                        (index, link_id),
                    )
        return len(clusters)

    def build(
        self,
        *,
        ledger: str | None = None,
        contactor: str | None = None,
        gpu: str | None = None,
    ) -> dict[str, int]:
        """Ingest the named sources (read-only) then rebuild the clusters."""

        counts: dict[str, int] = {}
        if ledger:
            counts["ledger"] = self.ingest_ledger(ledger)
        if contactor:
            counts["contactor"] = self.ingest_contactor(contactor)
        if gpu:
            counts["gpu"] = self.ingest_gpu(gpu)
        counts["links"] = int(
            self._conn.execute("SELECT COUNT(*) FROM identity_link").fetchone()[0]
        )
        counts["clusters"] = self.rebuild()
        return counts

    # -- the one-hop lookup --------------------------------------------------

    def resolve(self, kind: str, value: str) -> dict[str, Any]:
        """Return every identity of the cluster that ``(kind, value)`` belongs to.

        ``kind`` is one of :data:`~xys_superagent.core.identity_map.KINDS`.
        A block is addressed as ``"block_id@commit"`` because one block needs
        both columns.  An unknown id returns an honest empty view instead of
        raising: "未匹配" is an answer, not an error.
        """

        if kind not in KINDS:
            raise ValueError(f"unknown identity kind: {kind!r}")
        key = str(value).strip()
        row = self._conn.execute(
            "SELECT cluster_id FROM identity_cluster_member WHERE kind=? AND value=?",
            (kind, key),
        ).fetchone()
        if row is None:
            hint = ""
            if kind == "task":
                hint = (
                    "；若该 taskId 曾在多个桥实例出现，请按「桥实例::taskId」查询"
                )
            return {
                "cluster_id": None,
                "members": {},
                "acceptance": [],
                "artifacts": [],
                "produced_by_runs": [],
                "used_by_runs": [],
                "dispatched_by": [],
                "scope": [],
                "first_seen": None,
                "unmatched": {
                    every: f"未匹配（该身份未在映射中登记：{kind}={key}{hint}）"
                    for every in KINDS
                },
                "links": [],
            }
        cluster_id = int(row["cluster_id"])
        cluster = self._conn.execute(
            "SELECT * FROM identity_cluster WHERE cluster_id=?", (cluster_id,)
        ).fetchone()
        members = self._conn.execute(
            "SELECT kind, value FROM identity_cluster_member WHERE cluster_id=?"
            " ORDER BY kind, value",
            (cluster_id,),
        ).fetchall()
        grouped: dict[str, list[str]] = {}
        for member in members:
            grouped.setdefault(member["kind"], []).append(member["value"])
        links = self._conn.execute(
            "SELECT * FROM identity_link WHERE cluster_id=? ORDER BY link_id",
            (cluster_id,),
        ).fetchall()
        link_rows = [self._link_dict(link) for link in links]
        artifacts = [
            {
                "asset_id": link["asset_id"],
                "relation": link["relation"],
                "source_system": link["source_system"],
                "name": (
                    (link["acceptance"] or {}).get("name")
                    or (link["acceptance"] or {}).get("path")
                    or ""
                ),
            }
            for link in link_rows
            if link["asset_id"]
            and link["relation"] in ("task_artifact", "gpu_output")
        ]
        # "produced / used" is asset-scoped: a cluster reached through one
        # asset may also contain the same run's other inputs, and those must
        # not be reported as producers/consumers of *this* asset.
        asset_scope = {key} if kind == "asset" else set(grouped.get("asset", ()))
        produced_by = sorted(
            {
                link["run_id"]
                for link in link_rows
                if link["relation"] == "gpu_output"
                and link["run_id"]
                and link["asset_id"] in asset_scope
            }
        )
        used_by = sorted(
            {
                link["run_id"]
                for link in link_rows
                if link["relation"] == "gpu_input"
                and link["run_id"]
                and link["asset_id"] in asset_scope
            }
        )
        return {
            "cluster_id": cluster_id,
            "members": grouped,
            "acceptance": json.loads(cluster["acceptance"]),
            "artifacts": artifacts,
            "produced_by_runs": produced_by,
            "used_by_runs": used_by,
            "dispatched_by": json.loads(cluster["dispatched_by"]),
            "scope": json.loads(cluster["scope"]),
            "first_seen": cluster["first_seen"],
            "unmatched": json.loads(cluster["unmatched"]),
            "links": link_rows,
        }

    @staticmethod
    def _link_dict(row: Mapping[str, Any]) -> dict[str, Any]:
        item = {
            key: row[key]
            for key in (
                "link_id",
                "source_system",
                "relation",
                "ticket_id",
                "attempt_id",
                "task_id",
                "bridge_id",
                "run_id",
                "block_id",
                "commit_id",
                "asset_id",
                "source_id",
                "external_id",
                "question_id",
                "answer_id",
                "executor_handle",
                "dispatched_by",
                "scope",
                "observed_at",
                "match",
                "unmatched_reason",
                "raw_ref",
            )
        }
        item["acceptance"] = (
            json.loads(row["acceptance"]) if row["acceptance"] else None
        )
        return item

    # -- diagnostics ---------------------------------------------------------

    def stats(self) -> dict[str, int]:
        counts: dict[str, int] = {
            "links": int(
                self._conn.execute("SELECT COUNT(*) FROM identity_link").fetchone()[0]
            ),
            "clusters": int(
                self._conn.execute("SELECT COUNT(*) FROM identity_cluster").fetchone()[0]
            ),
        }
        for kind in KINDS:
            counts[kind] = int(
                self._conn.execute(
                    "SELECT COUNT(*) FROM identity_cluster_member WHERE kind=?",
                    (kind,),
                ).fetchone()[0]
            )
        return counts
