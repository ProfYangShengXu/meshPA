"""Command line entry point: run, view, ticket, report, notify, doctor."""

from __future__ import annotations

import argparse
import json
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.parse
from pathlib import Path
from typing import Any, Mapping

from ..adapters import host_stats
from ..adapters.outbox_file import OutboxError
from ..adapters.panel_text import TextPanel
from ..adapters.store_sqlite import StoreError
from ..adapters.trace_store import load_transcript
from ..core.lease import LeaseHeld
from ..core.panel import attention_view
from ..core.rebuild import rebuild
from ..core.transcript import parse_pi_jsonl
from ..core.types import Record
from ..core.usage import build_daily_report, render_daily_report
from . import component_map
from .build import (
    App,
    ConfigError,
    build_app,
    load_config,
    open_store,
    read_metrics,
    read_notify,
)
from .loop import Loop, replay_tickets
from .notify import ledger_evidence_for

EXIT_OK = 0
EXIT_FAILURE = 1
EXIT_CONFIG = 2


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="xys_superagent",
        description="Ticket orchestration across agent frameworks.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="run the pass loop")
    run.add_argument("--config", "-c", required=True, help="path to a TOML config")
    run.add_argument("--once", action="store_true", help="run a single pass")
    run.add_argument("--max-passes", type=int, default=None, help="stop after N passes")
    run.add_argument("--interval", type=float, default=None, help="seconds between passes")

    view = sub.add_parser("view", help="print the attention panel and exit")
    view.add_argument("--config", "-c", required=True, help="path to a TOML config")

    ticket = sub.add_parser("ticket", help="print one ticket as JSON")
    ticket.add_argument("id", help="ticket id (short name from the panel)")
    ticket.add_argument("--config", "-c", required=True, help="path to a TOML config")

    accept = sub.add_parser(
        "accept", help="accept a waiting ticket as done (writes an accept record)"
    )
    accept.add_argument("id", help="ticket id (short name from the panel) or its key")
    accept.add_argument("--config", "-c", required=True, help="path to a TOML config")
    accept.add_argument(
        "--note",
        default="",
        help="optional one-line note kept on the accept record",
    )

    thread = sub.add_parser(
        "thread", help="print one thread's complete read-only history"
    )
    thread.add_argument("thread_id", help="thread id")
    thread.add_argument("--config", "-c", required=True, help="path to a TOML config")
    thread.add_argument(
        "--json",
        action="store_true",
        help="print the thread history as JSON instead of a summary table",
    )

    workflow = sub.add_parser(
        "workflow", help="print one workflow's spec, runs, attempts and tickets"
    )
    workflow.add_argument("workflow_id", help="workflow id")
    workflow.add_argument(
        "--config",
        "-c",
        default="prod/config.toml",
        help="path to a TOML config (default: prod/config.toml)",
    )
    workflow.add_argument(
        "--json",
        action="store_true",
        help="print the workflow view as JSON instead of a summary table",
    )

    trace = sub.add_parser(
        "trace", help="render a ticket's pi JSONL process transcript as steps"
    )
    trace.add_argument(
        "ticket_id", help="ticket id (short name from the panel) or its key"
    )
    trace.add_argument(
        "--config",
        "-c",
        default="prod/config.toml",
        help="path to a TOML config (default: prod/config.toml)",
    )
    trace.add_argument(
        "--json",
        action="store_true",
        help="print the parsed transcript as JSON instead of a summary table",
    )
    trace.add_argument(
        "--limit",
        type=int,
        default=80,
        help="maximum number of steps to print (default: 80)",
    )

    host = sub.add_parser(
        "host", help="print recent host resource samples and current usage"
    )
    host.add_argument(
        "--config",
        "-c",
        default="prod/config.toml",
        help="path to a TOML config (default: prod/config.toml)",
    )
    host.add_argument(
        "--limit",
        type=int,
        default=30,
        help="number of recent samples to print (default: 30)",
    )
    host.add_argument(
        "--json",
        action="store_true",
        help="print the recent samples as a JSON array",
    )

    report = sub.add_parser("report", help="print the daily ledger summary")
    report.add_argument("--config", "-c", required=True, help="path to a TOML config")
    report.add_argument(
        "--day",
        default=None,
        help="Shanghai day as YYYY-MM-DD (default: today)",
    )
    report.add_argument(
        "--json",
        action="store_true",
        help="print the report as JSON instead of Markdown",
    )

    doctor = sub.add_parser("doctor", help="check the environment and the wiring")
    doctor.add_argument("--config", "-c", required=True, help="path to a TOML config")

    notify = sub.add_parser(
        "notify",
        help="manual backfill/drain for status notifications (dry-run by default)",
    )
    notify.add_argument("--config", "-c", required=True, help="path to a TOML config")
    notify.add_argument(
        "--send",
        action="store_true",
        help="actually call the channel; without this the bodies are only queued and printed",
    )
    notify.add_argument(
        "--outbox",
        default=None,
        help="override the outbox directory (default: [notify].outbox or ~/.superagent/outbox)",
    )

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "run":
            return _run(args)
        if args.command == "view":
            return _view(args)
        if args.command == "ticket":
            return _ticket(args)
        if args.command == "accept":
            return _accept(args)
        if args.command == "thread":
            return _thread(args)
        if args.command == "workflow":
            return _workflow(args)
        if args.command == "trace":
            return _trace(args)
        if args.command == "host":
            return _host(args)
        if args.command == "report":
            return _report(args)
        if args.command == "notify":
            return _notify(args)
        if args.command == "doctor":
            return _doctor(args)
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return EXIT_CONFIG
    except (StoreError, OutboxError, LeaseHeld, host_stats.HostStatsError) as exc:
        # Keep a lock/corruption diagnosis readable instead of a traceback.
        print(f"{type(exc).__name__}: {exc}", file=sys.stderr)
        return EXIT_FAILURE
    except KeyboardInterrupt:
        return 130
    return EXIT_FAILURE


def _run(args: argparse.Namespace) -> int:
    app = build_app(args.config)
    loop = Loop(app)

    def on_pass(stats: Any, number: int) -> None:
        if stats.quiet:
            return
        print(
            f"pass {number}: fetched={stats.fetched} duplicates={stats.duplicate_triggers} "
            f"tickets+={stats.tickets_created} dispatched={stats.dispatched} "
            f"reports={stats.reports} usage={stats.usage} rejected={stats.rejected} "
            f"handbacks={stats.handbacks} waiting={stats.waited} "
            f"notified={stats.notified} errors={stats.errors}",
            file=sys.stderr,
        )

    max_passes = 1 if args.once else args.max_passes
    try:
        loop.run_forever(
            interval_s=args.interval,
            max_passes=max_passes,
            on_pass=on_pass,
        )
    finally:
        loop.release_writer_lease()
        app.close()
    return EXIT_OK


def _view(args: argparse.Namespace) -> int:
    store = open_store(args.config)
    try:
        tickets = replay_tickets(store)
    finally:
        store.close()
    view = attention_view([ticket.view() for ticket in tickets.values()])
    TextPanel().publish(view)
    return EXIT_OK


def _ticket(args: argparse.Namespace) -> int:
    store = open_store(args.config)
    try:
        tickets = replay_tickets(store)
        ticket = tickets.get(args.id)
        if ticket is None:
            ticket = next((t for t in tickets.values() if t.key == args.id), None)
    finally:
        store.close()
    if ticket is None:
        print(f"no such ticket: {args.id}", file=sys.stderr)
        return EXIT_FAILURE
    print(json.dumps(ticket.to_dict(), indent=2, ensure_ascii=False))
    return EXIT_OK


def _accept(args: argparse.Namespace) -> int:
    """Record that a person accepted a ticket's latest report.

    The record (kind ``accept``) is a ledger fact, not a mutation of a
    projection: ``core.rebuild`` folds it into ``Ticket.done`` on every replay,
    the same way a cancellation is folded, and it is sticky against a late
    snapshot of the waiting state.  ``view`` / ``ticket`` see it immediately;
    the running loop picks it up on its next recovery (restart).
    """

    store = open_store(args.config)
    try:
        tickets = replay_tickets(store)
        ticket = tickets.get(args.id)
        if ticket is None:
            ticket = next((t for t in tickets.values() if t.key == args.id), None)
        if ticket is None:
            print(f"no such ticket: {args.id}", file=sys.stderr)
            return EXIT_FAILURE
        if ticket.done:
            print(f"already done: {ticket.id}")
            return EXIT_OK
        now = time.time()
        store.append(
            Record(
                key=f"accept:{ticket.id}:{int(now)}",
                kind="accept",
                payload={
                    "ticket_id": ticket.id,
                    "key": ticket.key,
                    "at": now,
                    "note": getattr(args, "note", "") or "",
                },
            )
        )
    finally:
        store.close()
    print(f"accepted {ticket.id} (stage was {ticket.stage.value})")
    return EXIT_OK


def _host_pct(value: Any) -> str:
    if value is None:
        return "-"
    try:
        return f"{float(value):.1f}"
    except (TypeError, ValueError):
        return "-"


def _host_number(value: Any) -> str:
    if value is None:
        return "-"
    try:
        return f"{float(value):.1f}"
    except (TypeError, ValueError):
        return "-"


def _host(args: argparse.Namespace) -> int:
    """Read-only recent host samples plus one live snapshot line."""

    cfg = load_config(args.config)
    options = read_metrics(cfg)
    limit = max(0, int(args.limit))
    samples = host_stats.load_host_samples(options.db, limit)
    if args.json:
        print(json.dumps(samples, ensure_ascii=False, indent=2, sort_keys=True))
        return EXIT_OK

    for sample in samples:
        try:
            stamp = time.strftime(
                "%Y-%m-%d %H:%M:%S", time.localtime(float(sample.get("ts", 0.0)))
            )
        except (TypeError, ValueError, OSError):
            stamp = "-"
        print(
            f"{stamp} "
            f"cpu={_host_pct(sample.get('cpu_pct'))}% "
            f"mem={_host_pct(sample.get('mem_pct'))}% "
            f"used={_host_number(sample.get('mem_used_mb'))}/"
            f"{_host_number(sample.get('mem_total_mb'))}MB "
            f"gpu={_host_pct(sample.get('gpu_pct'))}%"
        )

    current = None
    if options.enabled:
        try:
            current = host_stats.sample_host(gpu=options.gpu)
        except Exception:  # noqa: BLE001 - CLI view still prints history
            current = None
    if current is None:
        print("当前 cpu=- mem=- gpu=- (unavailable)")
    else:
        print(
            "当前 "
            f"cpu={_host_pct(current.get('cpu_pct'))}% "
            f"mem={_host_pct(current.get('mem_pct'))}% "
            f"gpu={_host_pct(current.get('gpu_pct'))}%"
        )
    return EXIT_OK


def _thread(args: argparse.Namespace) -> int:
    """Read-only view of one Thread: triggers, tickets and decisions.

    The ledger is the only source: ended tickets stay visible, rejected
    triggers keep their row, and a resumed ticket shows its ``resume_count``.
    """

    store = open_store(args.config)
    try:
        records = store.since(None)
        tickets = replay_tickets(store)
    finally:
        store.close()

    thread_id = args.thread_id
    thread_tickets = sorted(
        (ticket for ticket in tickets.values() if ticket.thread == thread_id),
        key=lambda item: (item.created_at, item.id),
    )
    ticket_threads = {ticket.id: ticket.thread for ticket in tickets.values()}

    triggers: list[dict[str, Any]] = []
    decisions: list[dict[str, Any]] = []
    seen_triggers: set[str] = set()
    trigger_thread: dict[str, str] = {}

    def add_trigger(row: Any) -> None:
        if not isinstance(row, dict):
            return
        key = str(row.get("key", ""))
        row_thread = row.get("thread")
        if row_thread is None:
            row_thread = ticket_threads.get(str(row.get("ticket_id") or ""), "")
        if key:
            trigger_thread.setdefault(key, str(row_thread or ""))
        if str(row_thread or "") != thread_id:
            return
        if key and key in seen_triggers:
            return
        if key:
            seen_triggers.add(key)
        raw_at = row.get("created_at", row.get("at", 0.0))
        try:
            at = float(raw_at or 0.0)
        except (TypeError, ValueError):
            at = 0.0
        triggers.append(
            {
                "source_id": str(row.get("source_id", "")),
                "external_id": str(row.get("external_id", "")),
                "actor": str(row.get("actor", "")),
                "actor_kind": str(row.get("actor_kind", "")),
                "at": at,
                "text": str(row.get("text", ""))[:120],
            }
        )

    for record in records:
        payload = record.payload if isinstance(record.payload, dict) else {}
        if record.kind in ("pass", "batch"):
            for row in payload.get("triggers", ()) or ():
                add_trigger(row)
            for decision in payload.get("decisions", ()) or ():
                if not isinstance(decision, dict):
                    continue
                key = str(decision.get("key", ""))
                decision_thread = decision.get("thread")
                if decision_thread is None:
                    decision_thread = trigger_thread.get(key, "")
                if str(decision_thread or "") != thread_id:
                    continue
                item = {
                    "key": key,
                    "kind": str(decision.get("kind", "")),
                    "reason": str(decision.get("reason", "")),
                }
                if item not in decisions:
                    decisions.append(item)
        elif record.kind == "trigger":
            add_trigger(payload)
        elif record.kind == "ticket_resume_refused":
            ticket_id = str(payload.get("ticket_id", ""))
            if ticket_threads.get(ticket_id) != thread_id:
                continue
            item = {
                "key": str(payload.get("trigger_key", record.key)),
                "kind": "reject",
                "reason": str(payload.get("reason", "")),
            }
            if item not in decisions:
                decisions.append(item)

    ticket_rows: list[dict[str, Any]] = []
    for ticket in thread_tickets:
        report = ticket.last_report
        ticket_rows.append(
            {
                "id": ticket.id,
                "stage": ticket.stage.value,
                "rounds": ticket.rounds,
                "done": ticket.done,
                "resume_count": ticket.resume_count,
                "resumed_at": ticket.resumed_at,
                "mandate": {
                    "scope": list(ticket.mandate.scope_paths),
                    "scope_paths": list(ticket.mandate.scope_paths),
                    "strength": "explicit",
                },
                "last_report": (
                    {
                        "status": report.status,
                        "summary": report.summary,
                        "at": report.at,
                    }
                    if report is not None
                    else None
                ),
            }
        )

    data = {
        "thread": thread_id,
        "triggers": triggers,
        "tickets": ticket_rows,
        "decisions": decisions,
    }
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return EXIT_OK

    print(f"thread {thread_id}")
    print("triggers:")
    if not triggers:
        print("  (none)")
    for item in triggers:
        print(
            f"  [{item['at']:.0f}] {item['source_id']}:{item['external_id']} "
            f"{item['actor']} ({item['actor_kind']}) {item['text']}"
        )
    print("tickets:")
    if not ticket_rows:
        print("  (none)")
    for item in ticket_rows:
        report = item["last_report"]
        report_text = (
            f"{report['status']}: {report['summary']}" if report else "-"
        )
        mandate = item["mandate"]
        print(
            f"  {item['id']} stage={item['stage']} rounds={item['rounds']} "
            f"done={item['done']} resume_count={item['resume_count']} "
            f"scope={','.join(mandate['scope']) or '-'} "
            f"strength={mandate['strength']} last_report={report_text}"
        )
    print("decisions:")
    if not decisions:
        print("  (none)")
    for item in decisions:
        print(f"  {item['key']} {item['kind']} {item['reason']}")
    return EXIT_OK


def _decode_record_rows(rows: list[sqlite3.Row]) -> list[Record]:
    records: list[Record] = []
    for row in rows:
        try:
            payload = json.loads(row["payload"]) if row["payload"] else {}
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, dict):
            payload = {}
        records.append(
            Record(key=str(row["key"]), kind=str(row["kind"]), payload=payload)
        )
    return records


def _readonly_records(cfg: Mapping[str, Any]) -> list[Record]:
    """Read every ledger record without taking the writer lock or WAL write.

    ``open_store`` takes the single-writer lock and enables WAL, which is the
    wrong shape for a read-only view next to a live loop.  First try a normal
    ``mode=ro`` URI.  On a Windows drive mounted in WSL that can fail with
    ``disk I/O error``; then snapshot ``.db`` (and ``-wal`` if present) into a
    scratch directory and read the copy, so the WAL tail is visible without
    touching the live ledger or using ``immutable=1`` (which hides the tail).
    """

    app_cfg = cfg.get("app", {})
    database = app_cfg.get("database", "") if isinstance(app_cfg, Mapping) else ""
    if not isinstance(database, str) or not database.strip():
        raise ConfigError("app.database must not be empty")
    quoted = urllib.parse.quote(database, safe="/:")
    last_error: Exception | None = None
    connection: sqlite3.Connection | None = None
    try:
        connection = sqlite3.connect(
            f"file:{quoted}?mode=ro", uri=True, timeout=5.0
        )
        connection.row_factory = sqlite3.Row
        rows = connection.execute(
            "SELECT key, kind, payload FROM records ORDER BY seq"
        ).fetchall()
        return _decode_record_rows(rows)
    except sqlite3.Error as exc:
        last_error = exc
    finally:
        if connection is not None:
            try:
                connection.close()
            except sqlite3.Error:
                pass

    source = Path(database)
    if not source.is_file():
        raise StoreError(f"cannot read ledger {database}: {last_error}")
    with tempfile.TemporaryDirectory(prefix="xys-ledger-ro-") as scratch:
        copy = Path(scratch) / source.name
        try:
            shutil.copyfile(source, copy)
            wal = Path(str(source) + "-wal")
            if wal.is_file():
                shutil.copyfile(wal, Path(str(copy) + "-wal"))
            connection = sqlite3.connect(str(copy), timeout=5.0)
            connection.row_factory = sqlite3.Row
            rows = connection.execute(
                "SELECT key, kind, payload FROM records ORDER BY seq"
            ).fetchall()
            return _decode_record_rows(rows)
        except (OSError, sqlite3.Error) as exc:
            last_error = exc
        finally:
            if connection is not None:
                try:
                    connection.close()
                except sqlite3.Error:
                    pass
    raise StoreError(f"cannot read ledger {database}: {last_error}")


def _workflow_view(
    workflow_id: str, records: list[Record]
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build the read-only workflow view and the ticket map behind it."""

    tickets = rebuild(records).tickets
    specs: list[dict[str, Any]] = []
    attempts: list[dict[str, Any]] = []
    seen_attempts: set[str] = set()
    for record in records:
        payload = record.payload if isinstance(record.payload, dict) else {}
        if record.kind == "workflow_spec":
            if str(payload.get("workflow_id", "")) != workflow_id:
                continue
            specs.append(dict(payload))
        elif record.kind == "workflow_attempt":
            if str(payload.get("workflow_id", "")) != workflow_id:
                continue
            attempt_key = record.key
            if attempt_key in seen_attempts:
                continue
            seen_attempts.add(attempt_key)
            attempts.append(dict(payload))

    specs.sort(key=lambda item: (int(item.get("revision", 0)), float(item.get("at", 0.0))))
    spec = specs[-1] if specs else None

    grouped: dict[str, list[dict[str, Any]]] = {}
    for payload in attempts:
        grouped.setdefault(str(payload.get("run_id", "")), []).append(payload)

    runs: list[dict[str, Any]] = []
    related_ticket_ids: set[str] = set()
    if spec is not None and spec.get("ticket_id"):
        related_ticket_ids.add(str(spec["ticket_id"]))
    for run_id, rows in grouped.items():
        rows.sort(
            key=lambda item: (
                str(item.get("node_id", "")),
                int(item.get("attempt_no", 0)),
            )
        )
        first = rows[0]
        nodes: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            node_id = str(row.get("node_id", ""))
            ticket_id = str(row.get("ticket_id", ""))
            if ticket_id:
                related_ticket_ids.add(ticket_id)
            nodes.setdefault(node_id, []).append(
                {
                    "attempt_no": int(row.get("attempt_no", 0)),
                    "assignment": str(row.get("assignment", "")),
                    "ticket_id": ticket_id,
                    "executor": str(row.get("executor", "")),
                    "agent": str(row.get("agent", "")),
                    "at": float(row.get("at", 0.0)),
                }
            )
        runs.append(
            {
                "run_id": run_id,
                "ticket_id": str(first.get("ticket_id", "")),
                "spec_revision": int(first.get("spec_revision", 0) or 0),
                "spec_digest": str(first.get("spec_digest", "")),
                "started_at": float(first.get("at", 0.0)),
                "nodes": [
                    {"node_id": node_id, "attempts": node_rows}
                    for node_id, node_rows in nodes.items()
                ],
            }
        )

    ticket_rows: list[dict[str, Any]] = []
    for ticket_id in sorted(related_ticket_ids):
        ticket = tickets.get(ticket_id)
        if ticket is None:
            continue
        report = ticket.last_report
        ticket_rows.append(
            {
                "id": ticket.id,
                "stage": ticket.stage.value,
                "done": ticket.done,
                "last_report": (
                    {
                        "status": report.status,
                        "summary": report.summary,
                        "at": report.at,
                    }
                    if report is not None
                    else None
                ),
            }
        )

    data = {
        "workflow_id": workflow_id,
        "spec": spec,
        "runs": runs,
        "tickets": ticket_rows,
    }
    return data, tickets


def _workflow(args: argparse.Namespace) -> int:
    """Read-only view of one workflow: definition, runs, attempts, tickets."""

    cfg = load_config(args.config)
    records = _readonly_records(cfg)
    data, _ = _workflow_view(args.workflow_id, records)
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True))
        return EXIT_OK

    workflow_id = args.workflow_id
    spec = data["spec"]
    print(f"workflow {workflow_id}")
    print("spec:")
    if spec is None:
        print("  (未记录)")
    else:
        print(
            f"  revision={spec.get('revision', 0)} "
            f"spec_digest={spec.get('spec_digest', '')} "
            f"ticket_id={spec.get('ticket_id', '')} "
            f"at={float(spec.get('at', 0.0)):.0f}"
        )
        nodes = spec.get("nodes", ()) or ()
        if not nodes:
            print("  nodes: (none)")
        for node in nodes:
            if not isinstance(node, dict):
                continue
            resources = node.get("resources", ()) or ()
            print(
                f"  node {node.get('node_id', '')} "
                f"executor={node.get('executor', '') or '-'} "
                f"depends_on={','.join(node.get('depends_on', ()) or ()) or '-'} "
                f"inputs={','.join(node.get('inputs', ()) or ()) or '-'} "
                f"outputs={','.join(node.get('outputs', ()) or ()) or '-'} "
                f"resources={resources or '-'} "
                f"max_attempts={node.get('max_attempts', 1)}"
            )
    print("runs:")
    if not data["runs"]:
        print("  (none)")
    for run in data["runs"]:
        print(
            f"  run {run['run_id']} ticket={run['ticket_id']} "
            f"revision={run['spec_revision']} digest={run['spec_digest']} "
            f"started_at={run['started_at']:.0f}"
        )
        if not run["nodes"]:
            print("    nodes: (none)")
        for node in run["nodes"]:
            print(f"    node {node['node_id']}")
            for attempt in node["attempts"]:
                print(
                    f"      #{attempt['attempt_no']} "
                    f"assignment={attempt['assignment'] or '-'} "
                    f"ticket_id={attempt['ticket_id'] or '-'} "
                    f"executor={attempt['executor'] or '-'} "
                    f"agent={attempt['agent'] or '-'} "
                    f"at={attempt['at']:.0f}"
                )
    print("tickets:")
    if not data["tickets"]:
        print("  (none)")
    for item in data["tickets"]:
        report = item["last_report"]
        report_text = f"{report['status']}: {report['summary']}" if report else "-"
        print(
            f"  {item['id']} stage={item['stage']} done={item['done']} "
            f"last_report={report_text}"
        )
    return EXIT_OK


def _trace_ticket(cfg: Mapping[str, Any], ticket_id: str) -> dict[str, str] | None:
    """Find a ticket for ``trace`` without writing to the ledger.

    The normal path is the existing store projection.  A WAL ledger on a
    Windows drive mounted in WSL can refuse a read-write connection with
    ``disk I/O error``; in that case fall back to the same lock-free
    ``mode=ro&immutable=1`` read the transcript store uses, reading only the
    ticket snapshot.
    """

    try:
        store = open_store(cfg)
        try:
            tickets = replay_tickets(store)
            ticket = tickets.get(ticket_id)
            if ticket is None:
                ticket = next(
                    (t for t in tickets.values() if t.key == ticket_id), None
                )
        finally:
            store.close()
        if ticket is None:
            return None
        return {
            "id": ticket.id,
            "assignment": ticket.assignment or "",
            "agent": ticket.agent or "",
        }
    except StoreError:
        pass

    app_cfg = cfg.get("app", {})
    database = app_cfg.get("database", "") if isinstance(app_cfg, Mapping) else ""
    if not isinstance(database, str) or not database.strip():
        return None
    quoted = urllib.parse.quote(database, safe="/:")
    for suffix in ("?mode=ro", "?mode=ro&immutable=1"):
        connection: sqlite3.Connection | None = None
        try:
            connection = sqlite3.connect(
                f"file:{quoted}{suffix}", uri=True, timeout=5.0
            )
            row = connection.execute(
                "SELECT id, payload FROM tickets WHERE id = ? OR key = ? LIMIT 1",
                (ticket_id, ticket_id),
            ).fetchone()
        except sqlite3.Error:
            continue
        finally:
            if connection is not None:
                try:
                    connection.close()
                except sqlite3.Error:
                    pass
        if row is None:
            return None
        try:
            payload = json.loads(row[1]) if row[1] else {}
        except (TypeError, ValueError):
            return None
        if not isinstance(payload, Mapping):
            return None
        return {
            "id": str(row[0]),
            "assignment": str(payload.get("assignment") or ""),
            "agent": str(payload.get("agent") or ""),
        }
    return None


def _trace(args: argparse.Namespace) -> int:
    """Read-only view of one ticket's pi process transcript as steps.

    The ledger supplies the ticket and its ``assignment``; the contactor
    store supplies the raw JSONL artifact; ``core.transcript`` turns it into
    a small list of steps.  Nothing is written anywhere.
    """

    cfg = load_config(args.config)
    executor = cfg.get("executor")
    kind = executor.get("kind") if isinstance(executor, Mapping) else None
    if kind != "contactor":
        raise ConfigError(
            'trace needs [executor].kind = "contactor" '
            f"(got {kind!r})"
        )

    ticket = _trace_ticket(cfg, args.ticket_id)
    if ticket is None:
        print(f"no such ticket: {args.ticket_id}", file=sys.stderr)
        return EXIT_FAILURE
    assignment = ticket["assignment"]
    if not assignment:
        print(f"ticket {ticket['id']} has no assignment", file=sys.stderr)
        return EXIT_FAILURE

    transcript = load_transcript(cfg, assignment)
    if transcript is None:
        print(
            f"transcript not found for assignment {assignment} "
            f"(ticket {ticket['id']}); check [executor].tasks_db and the contactor store",
            file=sys.stderr,
        )
        return EXIT_FAILURE

    parsed = parse_pi_jsonl(transcript["text"])
    if args.json:
        print(json.dumps(parsed, ensure_ascii=False, indent=2))
        return EXIT_OK

    counts = parsed["counts"]
    usage = parsed["usage_totals"]
    agent = ticket["agent"] or transcript.get("agent") or "-"
    print(
        f"ticket {ticket['id']}  agent {agent}  assignment {assignment}  "
        f"session {parsed['session_id'] or '-'}"
    )
    print(
        f"turns {counts['turns']}  tool_calls {counts['tool_calls']}  "
        f"assistant_texts {counts['assistant_texts']}  thinking {counts['thinking']}"
    )
    print(
        f"usage input={usage['input']} output={usage['output']} "
        f"total={usage['total']} cache_read={usage['cache_read']} "
        f"cache_write={usage['cache_write']} reasoning={usage['reasoning']} "
        f"cost={usage['cost_total']} model={usage['model'] or '-'}"
    )

    steps = parsed["steps"]
    limit = max(0, int(args.limit))
    for step in steps[:limit]:
        kind = step["kind"]
        if kind in ("user", "assistant"):
            detail = step.get("text", "")
        elif kind == "thinking":
            detail = step.get("thinking", "")
        elif kind == "tool_call":
            detail = f"{step.get('tool', '')} " + json.dumps(
                step.get("args"), ensure_ascii=False
            )
        elif kind == "tool_result":
            detail = (
                f"{step.get('tool', '')} chars={step.get('chars', 0)} "
                f"ok={step.get('ok')} {step.get('preview', '')}"
            )
        else:
            detail = ""
        line = f"#{step['i']:<3} {kind:<12} {detail}"
        line = " ".join(line.split())
        if len(line) > 120:
            line = line[:119] + "…"
        print(line)
    if len(steps) > limit:
        print(f"... ({len(steps) - limit} more steps)")
    return EXIT_OK


def _report(args: argparse.Namespace) -> int:
    """Daily ledger summary: counts by ticket, costs by currency, unknowns.

    Read-only: it opens the ledger, builds the report in memory and closes,
    so it works while the loop is stopped (and, like ``view``, it cannot run
    beside a live single writer).
    """

    store = open_store(args.config)
    try:
        usage = store.all_usage()
        tickets = store.ticket_payloads()
    finally:
        store.close()
    report = build_daily_report(day=args.day, usage=usage, tickets=tickets)
    if args.json:
        print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(render_daily_report(report), end="")
    return EXIT_OK


def _notify(args: argparse.Namespace) -> int:
    """Manual backfill / manual drain.

    The loop now queues notifications at settlement.  This command stays for
    the cases the loop cannot cover: a backlog created before the loop ran, a
    send that failed, or an operator who wants to review/drain by hand.  It
    deliberately ignores ``[notify].send``: a manual run sends only with
    ``--send``.
    """

    cfg = load_config(args.config)
    options = read_notify(
        cfg, outbox_override=args.outbox, send_override=args.send
    )

    store = open_store(cfg)
    try:
        tickets = replay_tickets(store)
        ledger = getattr(store, "path", "") or str(cfg.get("app", {}).get("database", ""))
    finally:
        store.close()

    notifier = options.notifier()
    report = notifier.run(
        tickets.values(),
        send=options.send,
        evidence_for=ledger_evidence_for(ledger),
    )

    if not options.send:
        print(
            f"dry-run: new={len(report.new)} already_pending={report.already_pending}; "
            "not sent (pass --send to deliver)",
            file=sys.stderr,
        )
        return EXIT_OK

    for packet, note in report.failed:
        print(f"notify: failed {packet.key}: {note}", file=sys.stderr)
    print(
        f"sent={len(report.sent)} failed={len(report.failed)} "
        f"new={len(report.new)} already_pending={report.already_pending}",
        file=sys.stderr,
    )
    return EXIT_FAILURE if report.failed else EXIT_OK


def _doctor(args: argparse.Namespace) -> int:
    results: list[tuple[str, str, str]] = []
    app: App | None = None
    cfg: dict[str, Any] | None = None

    def check(name: str, action: Any) -> Any:
        try:
            detail = action()
        except Exception as exc:  # noqa: BLE001 - the point is to report, not raise
            results.append(("FAIL", name, f"{type(exc).__name__}: {exc}"))
            return None
        results.append(("OK", name, str(detail)))
        return detail

    def skip(name: str, reason: str) -> None:
        results.append(("SKIP", name, reason))

    def python_check() -> str:
        if sys.version_info < (3, 11):
            raise ConfigError(f"Python 3.11+ is required, this is {sys.version.split()[0]}")
        return f"{sys.version.split()[0]} at {sys.executable}"

    check("python", python_check)

    def load() -> str:
        nonlocal cfg
        cfg = load_config(args.config)
        return f"parsed {args.config}"

    check("config", load)

    def assemble() -> str:
        nonlocal app
        assert cfg is not None
        app = build_app(cfg)
        return (
            f"sources={sorted(app.sources)} "
            f"executor={type(app.executor).__name__} "
            f"ledger={getattr(app.store, 'path', '?')}"
        )

    if cfg is not None:
        check("assembly", assemble)

    if app is not None:
        for name in sorted(app.sources):
            check(f"source:{name}", lambda name=name: _check_source(app.sources[name]))
        check("executor", lambda: _check_executor(app.executor))
        check("ledger", lambda: _check_ledger(app.store))
        app.close()
    elif cfg is not None:

        def ledger_alone() -> str:
            store = open_store(cfg)
            try:
                return _check_ledger(store)
            finally:
                store.close()

        check("ledger", ledger_alone)

    def layering() -> str:
        script = Path(__file__).resolve().parents[2] / "scripts" / "check_layering.py"
        if not script.is_file():
            raise ConfigError(f"layering check script not found at {script}")
        return _run_script(script, Path(__file__).resolve().parents[2])

    if Path(__file__).resolve().parents[2].joinpath("scripts", "check_layering.py").is_file():
        check("layering", layering)
    else:
        skip("layering", "scripts/check_layering.py is not installed next to the package")

    # 组件地址：map 里每条地址都探一次，只报一类结论 —— 写下来的地址不在那儿
    # （missing）就是坏，和上面几条检查同一套语义。down / unverified / unknown
    # 是读数（服务关着、明确没验、超预算没验出来），不改退出码。
    try:
        component_status, component_detail = component_map.doctor_section()
    except Exception as exc:  # noqa: BLE001 - doctor reports, it does not raise
        component_status, component_detail = "FAIL", f"{type(exc).__name__}: {exc}"
    results.append((component_status, "组件地址", component_detail))

    for status, name, detail in results:
        print(f"{status:5} {name}: {detail}")
    return EXIT_OK if all(status != "FAIL" for status, _, _ in results) else EXIT_FAILURE


def _check_source(source: Any) -> str:
    path = getattr(source, "path", None)
    description = f"{type(source).__name__}"
    if path is not None:
        if not Path(path).is_file():
            raise ConfigError(f"event file does not exist: {path}")
        size = Path(path).stat().st_size
        description += f" path={path} bytes={size}"
    repo = getattr(source, "repo", "")
    if repo:
        description += f" repo={repo}"
    return description


def _check_executor(executor: Any) -> str:
    command = getattr(executor, "command", None)
    if command:
        found = shutil.which(command[0]) or (Path(command[0]).is_file() and command[0])
        if not found:
            raise ConfigError(f"executor command not found: {command[0]!r}")
        return f"{type(executor).__name__} command={command!r}"
    ping = getattr(executor, "ping", None)
    if callable(ping):
        return f"{type(executor).__name__} {ping()}"
    raise ConfigError(f"{type(executor).__name__} has no health check")


def _check_ledger(store: Any) -> str:
    conn = getattr(store, "_conn", None)
    if conn is None:
        raise ConfigError("ledger adapter does not expose its schema for inspection")
    indexes = {
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index'"
        ).fetchall()
    }
    for required in ("ux_triggers_source_external", "ux_triggers_key", "ux_tickets_key"):
        if required not in indexes:
            raise ConfigError(f"ledger is missing unique index {required}")
    version = conn.execute(
        "SELECT value FROM meta WHERE name='schema_version'"
    ).fetchone()
    tickets = getattr(store, "count_tickets", lambda: 0)()
    return f"schema={version[0] if version else '?'} tickets={tickets} indexes={len(indexes)}"


def _run_script(script: Path, root: Path) -> str:
    completed = subprocess.run(
        [sys.executable, str(script), "--root", str(root)],
        capture_output=True,
        text=True,
    )
    if completed.returncode != 0:
        raise ConfigError(
            (completed.stdout + completed.stderr).strip()[:600] or "layering check failed"
        )
    return (completed.stdout.strip().splitlines() or ["clean"])[-1]


def _main() -> None:
    raise SystemExit(main())


if __name__ == "__main__":
    _main()
