"""``gpu`` CLI: submit / status / fetch / cancel / reconcile against one ledger.

The command always prints one JSON object on stdout so a caller (or a test) can
assert on the state instead of scraping prose.  Exit codes:

    0 ok        3 job_id conflict        4 not delivered / host unreachable
    5 cancel not confirmed               6 job not found
    7 artifact integrity failure
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from . import service
from .store import JobsStore, StoreError
from .transport import (
    LocalTransport,
    RemoteConflict,
    RemoteError,
    RemoteNotFound,
    SSHTransport,
    TransportUnreachable,
)

EXIT_OK = 0
EXIT_FAILURE = 1
EXIT_CONFLICT = 3
EXIT_UNREACHABLE = 4
EXIT_CANCEL_UNCONFIRMED = 5
EXIT_NOT_FOUND = 6
EXIT_INTEGRITY = 7

DEFAULT_DB = Path(__file__).resolve().parents[3] / "var" / "jobs.sqlite"
DEFAULT_REMOTE = os.environ.get("GPU_REMOTE", "wyl1@10.26.1.132")
DEFAULT_REMOTE_ROOT = os.environ.get("GPU_REMOTE_ROOT", "/workspace/wuyuling1/runner")
DEFAULT_SSH_KEY = os.environ.get("GPU_SSH_KEY", "")
DEFAULT_SSH_PORT = int(os.environ.get("GPU_SSH_PORT", "22"))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="gpu", description="GPU job ledger (no scheduler)")
    parser.add_argument("--db", default=os.environ.get("GPU_DB", str(DEFAULT_DB)))
    parser.add_argument("--remote", default=DEFAULT_REMOTE)
    parser.add_argument("--remote-root", default=DEFAULT_REMOTE_ROOT)
    parser.add_argument("--ssh-key", default=DEFAULT_SSH_KEY)
    parser.add_argument("--ssh-port", type=int, default=DEFAULT_SSH_PORT)
    parser.add_argument("--transport", choices=("ssh", "local"), default="ssh")
    parser.add_argument("--local-scripts", default=None, help="runner scripts for --transport local")
    sub = parser.add_subparsers(dest="action", required=True)

    submit = sub.add_parser("submit", help="register and dispatch one job")
    submit.add_argument("job_id")
    submit.add_argument("--command", required=True, help="shell command run on the GPU host (fake jobs only in tests)")
    submit.add_argument("--run-id", default=None)
    submit.add_argument("--input-sha256", default=None)
    submit.add_argument("--budget-seconds", type=int, default=3600)
    submit.add_argument("--cuda-visible-devices", default="")
    submit.add_argument("--heartbeat-seconds", type=float, default=1.0)
    submit.add_argument("--register-only", action="store_true", help="T+0 only: write the local row, do not dispatch")

    status = sub.add_parser("status", help="probe one job")
    status.add_argument("job_id")

    fetch = sub.add_parser("fetch", help="download and verify a succeeded job's artifacts")
    fetch.add_argument("job_id")
    fetch.add_argument("--dest", required=True)

    cancel = sub.add_parser("cancel", help="request stop and require an independent ack")
    cancel.add_argument("job_id")

    reconcile = sub.add_parser("reconcile", help="adopt the original job_id after a lost reply")
    reconcile.add_argument("job_id")
    return parser


def build_transport(args) -> Any:
    if args.transport == "local":
        # Same scripts, same job-root semantics as SSH: --remote-root is the job
        # root, --local-scripts points at the checked-in runner (tests only).
        scripts = args.local_scripts or str(Path(__file__).resolve().parent / "remote")
        return LocalTransport(scripts, job_root=args.remote_root)
    return SSHTransport(
        args.remote,
        args.remote_root,
        ssh_key=args.ssh_key or None,
        port=args.ssh_port,
    )


def emit(payload: Any) -> None:
    print(json.dumps(payload, ensure_ascii=False, sort_keys=True))


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    store = JobsStore(args.db)
    transport = build_transport(args)
    try:
        if args.action == "submit":
            spec = service.make_spec(
                args.job_id,
                args.command,
                run_id=args.run_id,
                input_sha256=args.input_sha256,
                budget_seconds=args.budget_seconds,
                cuda_visible_devices=args.cuda_visible_devices,
                heartbeat_seconds=args.heartbeat_seconds,
            )
            if args.register_only:
                emit(service.summary(service.register(store, spec)))
                return EXIT_OK
            try:
                emit(service.submit(store, transport, spec))
                return EXIT_OK
            except service.PendingDelivery as exc:
                # Remote unreachable: the row stays 待交付, not 已运行.
                row = store.get(args.job_id) or {}
                emit({"state": "pending", "job_id": args.job_id, "error": str(exc), "job": service.summary(row)})
                return EXIT_UNREACHABLE
            except service.JobConflict as exc:
                emit({"state": "conflict", "job_id": args.job_id, "error": str(exc)})
                return EXIT_CONFLICT
            except RemoteConflict as exc:  # pragma: no cover - service wraps it
                emit({"state": "conflict", "job_id": args.job_id, "error": str(exc), "detail": exc.detail})
                return EXIT_CONFLICT

        if args.action == "status":
            try:
                emit(service.status(store, transport, args.job_id))
            except service.JobNotFound:
                emit({"job_id": args.job_id, "state": "unknown"})
                return EXIT_NOT_FOUND
            row = store.get(args.job_id)
            return EXIT_OK if row and row["state"] not in ("unreachable", "pending") else EXIT_UNREACHABLE

        if args.action == "fetch":
            try:
                emit(service.fetch(store, transport, args.job_id, args.dest))
                return EXIT_OK
            except service.JobNotReady as exc:
                emit({"job_id": args.job_id, "error": str(exc)})
                return EXIT_FAILURE
            except service.IntegrityError as exc:
                emit({"job_id": args.job_id, "error": str(exc), "integrity": False})
                return EXIT_INTEGRITY
            except service.JobNotFound:
                emit({"job_id": args.job_id, "state": "unknown"})
                return EXIT_NOT_FOUND

        if args.action == "cancel":
            try:
                emit(service.cancel(store, transport, args.job_id))
                return EXIT_OK
            except service.CancelUnconfirmed as exc:
                emit({"job_id": args.job_id, "state": "cancel_requested", "confirmed": False, "ack": exc.ack})
                return EXIT_CANCEL_UNCONFIRMED
            except service.JobNotFound:
                emit({"job_id": args.job_id, "state": "unknown"})
                return EXIT_NOT_FOUND

        if args.action == "reconcile":
            try:
                emit(service.reconcile(store, transport, args.job_id))
                return EXIT_OK
            except service.JobNotFound:
                emit({"job_id": args.job_id, "state": "unknown"})
                return EXIT_NOT_FOUND

        return EXIT_FAILURE
    except TransportUnreachable as exc:
        row = store.get(getattr(args, "job_id", "")) or {}
        emit({"job_id": args.job_id, "state": row.get("state", "unknown"), "unreachable": True, "error": str(exc)})
        return EXIT_UNREACHABLE
    except RemoteNotFound:
        emit({"job_id": args.job_id, "state": "not_found"})
        return EXIT_NOT_FOUND
    except (RemoteError, StoreError) as exc:
        emit({"job_id": getattr(args, "job_id", ""), "error": str(exc), "exit_code": getattr(exc, "exit_code", 1)})
        return EXIT_FAILURE
    finally:
        store.close()


if __name__ == "__main__":
    sys.exit(main())
