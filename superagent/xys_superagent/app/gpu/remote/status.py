#!/usr/bin/env python3
"""Read one job's persisted state and report whether its worker is really alive.

Read-only: status never mutates the job directory.  Derived ``state=lost`` means
"the worker recorded a heartbeat earlier but its process is gone without a final
manifest"; it is a diagnosis, not a claimed termination.
"""

from __future__ import annotations

import argparse
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from remote_lib import (  # noqa: E402
    TERMINAL,
    iso,
    job_dir,
    job_file,
    now,
    process_alive,
    read_json,
    validate_job_id,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Query one GPU job")
    parser.add_argument("--job-root", required=True)
    parser.add_argument("--job-id", required=True)
    parser.add_argument("--with-result", action="store_true", help="include the final manifest")
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        validate_job_id(args.job_id)
    except ValueError as exc:
        print(json.dumps({"error": str(exc), "state": "not_found"}, ensure_ascii=False))
        return 4
    root = os.path.abspath(args.job_root)
    directory = job_dir(root, args.job_id)
    if not os.path.isdir(directory):
        print(json.dumps({"job_id": args.job_id, "state": "not_found"}, ensure_ascii=False, sort_keys=True))
        return 4

    receipt = read_json(job_file(root, args.job_id, "receipt.json"))
    status = read_json(job_file(root, args.job_id, "status.json"))
    result = read_json(job_file(root, args.job_id, "result.json"))
    cancel_ack = read_json(job_file(root, args.job_id, "cancel_ack.json"))
    request = read_json(job_file(root, args.job_id, "request.json")) or {}

    pid = (status or {}).get("worker_pid")
    ticks = (status or {}).get("pid_start_ticks")
    alive = process_alive(pid, ticks)
    heartbeat_at = (status or {}).get("heartbeat_at")
    heartbeat_age = round(now() - heartbeat_at, 3) if heartbeat_at else None
    interval = float(request.get("heartbeat_seconds") or 1.0)

    state = (status or {}).get("state") or (receipt or {}).get("state") or "not_found"
    if state not in TERMINAL and not alive:
        state = "lost"
    # A finished job cannot be "stale": the heartbeat age only matters while it
    # is still supposed to advance.
    stale = state not in TERMINAL and heartbeat_age is not None and heartbeat_age > max(5.0, interval * 3)

    payload = {
        "job_id": args.job_id,
        "state": state,
        "alive": alive,
        "heartbeat_at": heartbeat_at,
        "heartbeat_at_iso": iso(heartbeat_at) if heartbeat_at else None,
        "heartbeat_age": heartbeat_age,
        "stale": stale,
        "status": status,
        "receipt": receipt,
        "cancel_ack": cancel_ack,
    }
    if args.with_result or state in TERMINAL:
        payload["result"] = result
    print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
