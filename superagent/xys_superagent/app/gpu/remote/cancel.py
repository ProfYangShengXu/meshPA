#!/usr/bin/env python3
"""Request and *independently confirm* termination of one job.

A dropped SSH connection is not evidence that a process stopped.  This script
signals the worker process group (or, where the platform has no group, the
worker's pid tree) and then re-reads the process table until the worker and
every process it spawned are gone (zombies excluded).  The result is written
to ``cancel_ack.json``; the local side only marks a job cancelled when that ack
says ``confirmed: true``.

Exit codes: 0 confirmed, 2 not confirmed, 4 unknown job.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from remote_lib import (  # noqa: E402
    IS_WINDOWS,
    TERMINAL,
    atomic_write_json,
    group_members,
    iso,
    job_dir,
    job_file,
    now,
    process_alive,
    read_json,
    terminate_tree,
    validate_job_id,
)

# POSIX hosts cancel the worker's process group; Windows has no such group and
# falls back to terminating the pid tree.
HAVE_KILLPG = hasattr(os, "killpg")
SIG_TERM = signal.SIGTERM
SIG_KILL = getattr(signal, "SIGKILL", signal.SIGTERM)


def signal_group(pid, pgid, sig) -> str:
    """Stop the worker and everything it spawned; returns the ack label.

    POSIX keeps the original behaviour: signal the whole process group, so the
    job command and its helpers die with the worker.  Where ``killpg`` does not
    exist, terminate the worker's pid tree instead.
    """
    if HAVE_KILLPG:
        os.killpg(int(pgid), sig)
        return "SIGTERM" if sig == SIG_TERM else "SIGKILL"
    return terminate_tree(int(pid))


def evidence_text() -> str:
    if IS_WINDOWS:
        return "cancel.py reread the process table and every process handle after terminating the worker's pid tree"
    return "cancel.py reread /proc/<pid>/stat and all /proc/*/stat pgrp==pgid after signalling"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Cancel one GPU job and prove it stopped")
    parser.add_argument("--job-root", required=True)
    parser.add_argument("--job-id", required=True)
    parser.add_argument("--requested-by", default="gpu-cli")
    parser.add_argument("--grace-seconds", type=float, default=8.0)
    return parser


def wait_gone(pid, ticks, pgid, deadline: float) -> tuple:
    while now() < deadline:
        if not process_alive(pid, ticks) and not group_members(pgid):
            return True, group_members(pgid)
        time.sleep(0.2)
    return not process_alive(pid, ticks) and not group_members(pgid), group_members(pgid)


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        validate_job_id(args.job_id)
    except ValueError as exc:
        print(json.dumps({"error": str(exc), "confirmed": False}, ensure_ascii=False))
        return 4
    root = os.path.abspath(args.job_root)
    directory = job_dir(root, args.job_id)
    if not os.path.isdir(directory):
        print(json.dumps({"job_id": args.job_id, "state": "not_found", "confirmed": False}, ensure_ascii=False))
        return 4

    requested_at = now()
    atomic_write_json(
        job_file(root, args.job_id, "cancel_request.json"),
        {"job_id": args.job_id, "requested_at": requested_at, "requested_at_iso": iso(requested_at), "requested_by": args.requested_by},
    )

    status = read_json(job_file(root, args.job_id, "status.json")) or {}
    deadline = now() + 5.0
    while now() < deadline:
        if status.get("state") in TERMINAL:
            break
        if status.get("worker_pid") and process_alive(status.get("worker_pid"), status.get("pid_start_ticks")):
            break
        time.sleep(0.2)
        status = read_json(job_file(root, args.job_id, "status.json")) or {}

    pid = status.get("worker_pid")
    ticks = status.get("pid_start_ticks")
    pgid = status.get("worker_pgid") or pid
    state_before = status.get("state")
    existed_before = bool(pid) and process_alive(pid, ticks)
    signals_sent = []

    if existed_before:
        try:
            signals_sent.append(signal_group(pid, pgid, SIG_TERM))
        except ProcessLookupError:
            pass
        except PermissionError as exc:
            signals_sent.append("SIGTERM:denied:%s" % (exc,))
        confirmed, remaining = wait_gone(pid, ticks, pgid, now() + args.grace_seconds)
        if not confirmed:
            try:
                signals_sent.append(signal_group(pid, pgid, SIG_KILL))
            except ProcessLookupError:
                pass
            confirmed, remaining = wait_gone(pid, ticks, pgid, now() + 5.0)
    else:
        confirmed, remaining = True, []

    proc_exited = not process_alive(pid, ticks)
    group_empty = not remaining
    confirmed = bool(confirmed and proc_exited and group_empty)
    confirmed_at = now()
    already_terminal = state_before in TERMINAL
    ack = {
        "job_id": args.job_id,
        "requested_at": requested_at,
        "requested_at_iso": iso(requested_at),
        "requested_by": args.requested_by,
        "confirmed": confirmed,
        "confirmed_at": confirmed_at,
        "confirmed_at_iso": iso(confirmed_at),
        "state_before": state_before,
        "already_terminal": already_terminal,
        "process_existed_before": existed_before,
        "pid": pid,
        "pgid": pgid,
        "pid_start_ticks": ticks,
        "signals_sent": signals_sent,
        "proc_exited": proc_exited,
        "group_empty": group_empty,
        "remaining_pids": remaining,
        "evidence": evidence_text(),
    }
    atomic_write_json(job_file(root, args.job_id, "cancel_ack.json"), ack)

    status = read_json(job_file(root, args.job_id, "status.json")) or status
    if confirmed and status.get("state") not in TERMINAL:
        status["state"] = "cancelled"
        status["stage"] = "cancelled"
        status["exit_reason"] = "cancelled"
        status["cancelled_at"] = confirmed_at
        status["cancelled_at_iso"] = iso(confirmed_at)
        status["heartbeat_at"] = confirmed_at
        atomic_write_json(job_file(root, args.job_id, "status.json"), status)

    print(json.dumps(ack, ensure_ascii=False, sort_keys=True))
    return 0 if confirmed else 2


if __name__ == "__main__":
    sys.exit(main())
