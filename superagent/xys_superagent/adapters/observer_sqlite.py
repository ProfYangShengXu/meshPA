"""Read-only correlation of a superagent ledger: old tickets, bridge tasks, receipts.

Architecture review section 9, "观察" row:

    记录当前运行版本、实际入口和代表性事件样本。只读关联旧票、桥任务和回执。
    缺关联键标为未匹配，禁止根据标题强行合并。关闭观察器不影响原流程。

The adapter opens the ledger with SQLite's ``mode=ro`` URI and ``query_only``;
every method is a SELECT.  It never takes the single-writer lock file and never
writes a row, a WAL frame or a ``.lock`` file.  That is the mechanical half of
"关闭观察器不影响原流程": the observer is a separate process with no write
handle, so stopping it cannot strand the loop.

Association is by explicit identifiers only:

* old ticket       ``tickets.id`` / ``tickets.key`` / ``(source_id, external_id)``
* bridge task      ``ticket.assignment`` (the bridge ``taskId``)
* receipt          ``records.payload.ticket_id`` or ``payload.assignment``

A title (``work_summary``/``summary``/``text``) is never a join key.  An item
whose key is absent is returned as *unmatched*; it is not merged into the most
similar-looking ticket.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import quote

from ..core.shadow import RECEIPT_KINDS
from ..core.ticket import Ticket
from ..core.types import Record

#: Table names the observer understands.  A newer schema must be inspected by a
#: person instead of being guessed at by this reader.
KNOWN_TABLES = frozenset(
    {
        "records",
        "triggers",
        "tickets",
        "cursors",
        "rejections",
        "handbacks",
        "usage",
        "meta",
        # SQLite's own AUTOINCREMENT bookkeeping, not a ledger table.
        "sqlite_sequence",
    }
)


class ObserverError(RuntimeError):
    """The ledger cannot be read without writing, or its shape is unknown."""


@dataclass(frozen=True)
class LedgerView:
    """Everything one read-only pass over the ledger returned."""

    path: str
    sha256: str
    schema_version: int
    records: tuple[Record, ...]
    tickets: dict[str, Ticket]
    raw_tickets: dict[str, Mapping[str, Any]]
    triggers: tuple[Mapping[str, Any], ...]
    counts: Mapping[str, int] = field(default_factory=dict)
    read_only_verified: bool = True


@dataclass(frozen=True)
class TicketLink:
    """One old ticket and the rows that claim to belong to it."""

    ticket_id: str
    ticket_key: str
    source_id: str
    external_id: str
    trigger_matched: bool
    bridge_task: str
    bridge_receipt: bool
    receipts: tuple[str, ...]
    missing: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ticket_id": self.ticket_id,
            "ticket_key": self.ticket_key,
            "source_id": self.source_id,
            "external_id": self.external_id,
            "trigger_matched": self.trigger_matched,
            "bridge_task": self.bridge_task,
            "bridge_receipt": self.bridge_receipt,
            "receipts": list(self.receipts),
            "missing": list(self.missing),
        }


@dataclass(frozen=True)
class Correlation:
    """The "观察" result: matched links plus every unmatched key, kept apart."""

    links: tuple[TicketLink, ...] = ()
    unmatched_tickets: tuple[str, ...] = ()
    unmatched_triggers: tuple[Mapping[str, Any], ...] = ()
    unmatched_receipts: tuple[str, ...] = ()
    keyless_receipts: tuple[str, ...] = ()
    orphan_bridge_tasks: tuple[str, ...] = ()

    @property
    def missing_total(self) -> int:
        return (
            len(self.unmatched_tickets)
            + len(self.unmatched_triggers)
            + len(self.unmatched_receipts)
            + len(self.keyless_receipts)
            + len(self.orphan_bridge_tasks)
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "links": [item.to_dict() for item in self.links],
            "missing_total": self.missing_total,
            "unmatched_tickets": list(self.unmatched_tickets),
            "unmatched_triggers": [dict(item) for item in self.unmatched_triggers],
            "unmatched_receipts": list(self.unmatched_receipts),
            "keyless_receipts": list(self.keyless_receipts),
            "orphan_bridge_tasks": list(self.orphan_bridge_tasks),
        }


def _sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def open_read_only(path: str | Path) -> sqlite3.Connection:
    """Open one ledger for SELECTs only; refuse anything that could write."""

    resolved = str(Path(path).expanduser().resolve())
    if not Path(resolved).is_file():
        raise ObserverError(f"ledger does not exist: {resolved}")
    uri = f"file:{quote(resolved)}?mode=ro"
    try:
        connection = sqlite3.connect(uri, uri=True)
    except sqlite3.Error as exc:  # pragma: no cover - filesystem/protocol failure
        raise ObserverError(f"cannot open {resolved} read-only: {exc}") from exc
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA query_only=ON")
        connection.execute("PRAGMA busy_timeout=5000")
        # Touch one table so a database that is not a ledger fails here rather
        # than halfway through a report.
        connection.execute("SELECT 1 FROM records LIMIT 1").fetchone()
    except sqlite3.Error as exc:
        connection.close()
        raise ObserverError(f"{resolved} is not a readable ledger: {exc}") from exc
    return connection


def read_ledger(path: str | Path) -> LedgerView:
    """Read the whole ledger, in order, without writing anything."""

    resolved = str(Path(path).expanduser().resolve())
    before = _sha256(resolved)
    connection = open_read_only(resolved)
    try:
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        unknown = tables - KNOWN_TABLES
        if unknown:  # pragma: no cover - only a newer schema hits this
            raise ObserverError(
                f"ledger {resolved} has unknown tables {sorted(unknown)}; "
                "update the observer instead of guessing"
            )
        records = tuple(
            Record(
                key=str(row["key"]),
                kind=str(row["kind"]),
                payload=json.loads(row["payload"]),
            )
            for row in connection.execute(
                "SELECT key, kind, payload FROM records ORDER BY seq"
            ).fetchall()
        )
        raw_tickets: dict[str, Mapping[str, Any]] = {}
        tickets: dict[str, Ticket] = {}
        for row in connection.execute("SELECT payload FROM tickets").fetchall():
            try:
                payload = json.loads(row["payload"])
                if not isinstance(payload, Mapping) or "id" not in payload:
                    continue
                ticket = Ticket.from_dict(payload)
            except (TypeError, ValueError, KeyError):
                continue
            raw_tickets[ticket.id] = payload
            tickets[ticket.id] = ticket
        triggers = tuple(
            {
                "source_id": str(row["source_id"]),
                "external_id": str(row["external_id"]),
                "key": str(row["key"]),
                "ticket_id": row["ticket_id"],
            }
            for row in connection.execute(
                "SELECT source_id, external_id, key, ticket_id FROM triggers"
            ).fetchall()
        )
        schema_version = 0
        meta = connection.execute(
            "SELECT value FROM meta WHERE name='schema_version'"
        ).fetchone()
        if meta is not None:
            schema_version = int(meta["value"])
        counts = {
            "records": len(records),
            "tickets": len(tickets),
            "triggers": len(triggers),
        }
    finally:
        connection.close()
    after = _sha256(resolved)
    if before != after:  # pragma: no cover - a read unexpectedly wrote
        raise ObserverError(
            f"read of {resolved} changed the file ({before} -> {after}); "
            "the observer must be read-only"
        )
    return LedgerView(
        path=resolved,
        sha256=before,
        schema_version=schema_version,
        records=records,
        tickets=tickets,
        raw_tickets=raw_tickets,
        triggers=triggers,
        counts=counts,
        read_only_verified=before == after,
    )


def _payload(record: Record) -> Mapping[str, Any]:
    return record.payload if isinstance(record.payload, Mapping) else {}


def _id_maps(
    view: LedgerView,
) -> tuple[dict[str, str], dict[str, str]]:
    """``key -> ticket id`` and ``assignment -> ticket id`` (strict, explicit)."""

    by_key = {ticket.key: ticket.id for ticket in view.tickets.values()}
    by_assignment = {
        ticket.assignment: ticket.id
        for ticket in view.tickets.values()
        if ticket.assignment
    }
    return by_key, by_assignment


def _receipt_ids(
    payload: Mapping[str, Any],
    by_key: Mapping[str, str],
    by_assignment: Mapping[str, str],
    ticket_ids: set[str],
) -> list[str]:
    found: list[str] = []
    ticket_id = payload.get("ticket_id")
    if isinstance(ticket_id, str) and ticket_id:
        found.append(ticket_id)
    assignment = payload.get("assignment")
    if isinstance(assignment, str) and assignment in by_assignment:
        found.append(by_assignment[assignment])
    for name in ("id", "key", "ticket_key", "cancelled_key"):
        value = payload.get(name)
        if isinstance(value, str) and value:
            if value in by_key:
                found.append(by_key[value])
            elif value in ticket_ids:
                found.append(value)
    for name in ("keys", "cancelled_keys"):
        for value in payload.get(name, ()) or ():
            if isinstance(value, str) and value in by_key:
                found.append(by_key[value])
    return list(dict.fromkeys(found))


def correlate(view: LedgerView) -> Correlation:
    """Link old tickets to triggers, bridge tasks and receipts; never by title."""

    by_key, by_assignment = _id_maps(view)
    ticket_ids = set(view.tickets)
    trigger_map = {(item["source_id"], item["external_id"]): item for item in view.triggers}

    receipts: dict[str, list[str]] = {}
    unmatched_receipts: list[str] = []
    keyless_receipts: list[str] = []
    orphan_assignments: set[str] = set()

    for record in view.records:
        payload = _payload(record)
        kind = record.kind
        # A bridge task can be named by any record; keep it for the orphan
        # check so a missing ticket surfaces even when the receipt kind is new.
        assignment = payload.get("assignment")
        if isinstance(assignment, str) and assignment and assignment not in by_assignment:
            orphan_assignments.add(assignment)
        if kind not in RECEIPT_KINDS:
            continue
        ids = _receipt_ids(payload, by_key, by_assignment, ticket_ids)
        if not ids:
            has_any_key = any(
                isinstance(payload.get(name), str) and payload.get(name)
                for name in ("ticket_id", "assignment", "id", "key", "ticket_key")
            )
            if has_any_key:
                unmatched_receipts.append(record.key)
            else:
                keyless_receipts.append(record.key)
            continue
        for ticket_id in ids:
            if ticket_id in view.tickets:
                receipts.setdefault(ticket_id, []).append(record.key)
            else:
                unmatched_receipts.append(record.key)

    links: list[TicketLink] = []
    unmatched_tickets: list[str] = []
    matched_trigger_keys: set[tuple[str, str]] = set()
    for ticket in sorted(view.tickets.values(), key=lambda item: (item.created_at, item.id)):
        missing: list[str] = []
        trigger = trigger_map.get((ticket.source_id, ticket.external_id))
        trigger_matched = bool(trigger and trigger.get("ticket_id") == ticket.id)
        if trigger_matched:
            matched_trigger_keys.add((ticket.source_id, ticket.external_id))
        else:
            missing.append("trigger")
        raw = view.raw_tickets.get(ticket.id, {})
        last_report = raw.get("last_report")
        bridge_receipt = last_report is not None or bool(receipts.get(ticket.id))
        if ticket.assignment and not bridge_receipt:
            missing.append("bridge_receipt")
        if not ticket.assignment and not receipts.get(ticket.id):
            missing.append("receipt")
        if missing:
            unmatched_tickets.append(ticket.id)
        links.append(
            TicketLink(
                ticket_id=ticket.id,
                ticket_key=ticket.key,
                source_id=ticket.source_id,
                external_id=ticket.external_id,
                trigger_matched=trigger_matched,
                bridge_task=ticket.assignment or "",
                bridge_receipt=bridge_receipt,
                receipts=tuple(receipts.get(ticket.id, ())),
                missing=tuple(missing),
            )
        )

    unmatched_triggers = tuple(
        item
        for item in view.triggers
        if (item["source_id"], item["external_id"]) not in matched_trigger_keys
    )
    return Correlation(
        links=tuple(links),
        unmatched_tickets=tuple(unmatched_tickets),
        unmatched_triggers=unmatched_triggers,
        unmatched_receipts=tuple(dict.fromkeys(unmatched_receipts)),
        keyless_receipts=tuple(dict.fromkeys(keyless_receipts)),
        orphan_bridge_tasks=tuple(sorted(orphan_assignments)),
    )


__all__ = [
    "Correlation",
    "LedgerView",
    "ObserverError",
    "TicketLink",
    "correlate",
    "open_read_only",
    "read_ledger",
]
