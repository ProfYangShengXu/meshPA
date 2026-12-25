#!/usr/bin/env python3
"""Server side of the GPU job runner: persist a job and detach its worker.

Protocol: the request JSON arrives on stdin, the receipt JSON is printed on
stdout.  The request is persisted *before* the worker is started, so a lost
SSH reply can always be reconciled by the original job_id instead of creating
a second job.

Exit codes: 0 accepted (or already accepted), 3 job_id conflict, 4 bad input.
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from remote_lib import (  # noqa: E402
    RUNNER_VERSION,
    atomic_write_json,
    iso,
    job_dir,
    job_file,
    now,
    read_json,
    spec_digest,
    validate_job_id,
)

REQUIRED = ("job_id", "run_id", "command", "input_sha256")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Accept one GPU job")
    parser.add_argument("--job-root", required=True, help="runner root, e.g. /workspace/.../runner")
    parser.add_argument("--no-launch", action="store_true", help="persist the receipt without starting a worker")
    return parser


def fail(code: int, payload) -> int:
    print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
    return code


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    root = os.path.abspath(args.job_root)
    try:
        spec = json.load(sys.stdin)
    except ValueError as exc:
        return fail(4, {"error": "bad request json: %s" % (exc,)})
    if not isinstance(spec, dict):
        return fail(4, {"error": "request must be an object"})
    for key in REQUIRED:
        if not spec.get(key):
            return fail(4, {"error": "missing field: %s" % key})
    job_id = spec["job_id"]
    try:
        validate_job_id(job_id)
    except ValueError as exc:
        return fail(4, {"error": str(exc)})

    spec = dict(spec)
    spec["budget_seconds"] = int(spec.get("budget_seconds") or 3600)
    spec["heartbeat_seconds"] = float(spec.get("heartbeat_seconds") or 1.0)
    spec["cuda_visible_devices"] = str(spec.get("cuda_visible_devices") or "")
    digest = spec_digest(spec)
    spec["spec_sha256"] = digest

    directory = job_dir(root, job_id)
    request_path = job_file(root, job_id, "request.json")
    receipt_path = job_file(root, job_id, "receipt.json")

    created = False
    try:
        os.makedirs(directory)
        created = True
    except FileExistsError:
        created = False
    except OSError as exc:
        return fail(1, {"error": "cannot create job dir: %s" % (exc,)})

    if not created:
        existing = read_json(request_path)
        if existing is None:
            # A concurrent submit created the directory but has not written its
            # request yet (or crashed).  Never overwrite it: two different specs
            # under one job_id must not race into the same directory.
            return fail(
                1,
                {"error": "job directory exists but request.json is not readable; retry later", "job_id": job_id},
            )
        if existing.get("spec_sha256") != digest:
            return fail(
                3,
                {
                    "error": "conflict",
                    "job_id": job_id,
                    "detail": "job_id already accepted with a different input",
                    "existing_spec_sha256": existing.get("spec_sha256"),
                    "submitted_spec_sha256": digest,
                },
            )

    for sub in ("work", "artifacts"):
        os.makedirs(os.path.join(directory, sub), exist_ok=True)
    if created:
        atomic_write_json(request_path, spec)

    receipt = read_json(receipt_path)
    if receipt is None:
        accepted_at = now()
        receipt = {
            "job_id": job_id,
            "run_id": spec["run_id"],
            "spec_sha256": digest,
            "input_sha256": spec["input_sha256"],
            "accepted_at": accepted_at,
            "accepted_at_iso": iso(accepted_at),
            "host": socket.gethostname(),
            "runner_version": RUNNER_VERSION,
            "request_path": request_path,
            "state": "accepted",
        }
        atomic_write_json(receipt_path, receipt)

    if not args.no_launch:
        marker = job_file(root, job_id, "worker.started")
        try:
            fd = os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            fd = None
        if fd is not None:
            try:
                os.write(fd, str(now()).encode("ascii"))
            finally:
                os.close(fd)
            log_path = job_file(root, job_id, "worker.log")
            with open(log_path, "ab") as log:
                env = dict(os.environ)
                env["PYTHONUNBUFFERED"] = "1"
                subprocess.Popen(
                    [sys.executable, os.path.join(HERE, "worker.py"), root, job_id],
                    cwd=directory,
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                    close_fds=True,
                    env=env,
                )

    print(json.dumps(receipt, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
