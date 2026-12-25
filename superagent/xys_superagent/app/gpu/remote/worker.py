#!/usr/bin/env python3
"""Detached worker process: runs the fake job, writes heartbeat and final manifest.

Started by submit.py with ``start_new_session=True``, so it survives the SSH
connection that accepted the job.  All state is written under the job
directory; nothing is kept in memory only.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from remote_lib import (  # noqa: E402
    IS_WINDOWS,
    atomic_write_json,
    collect_artifacts,
    iso,
    job_dir,
    job_file,
    now,
    process_group_id,
    process_start_ticks,
    read_json,
    shell_command,
)


def write_status(root: str, job_id: str, status: dict) -> None:
    status["heartbeat_at"] = now()
    status["heartbeat_at_iso"] = iso(status["heartbeat_at"])
    status["heartbeat_seq"] = int(status.get("heartbeat_seq", 0)) + 1
    atomic_write_json(job_file(root, job_id, "status.json"), status)


def finish(root: str, job_id: str, status: dict, result: dict) -> None:
    atomic_write_json(job_file(root, job_id, "result.json"), result)
    status.update(result)
    status["state"] = result["state"]
    status["stage"] = result["state"]
    status["progress"] = 1.0 if result["state"] == "succeeded" else status.get("progress", 0.0)
    write_status(root, job_id, status)


def main(argv=None) -> int:
    argv = argv or sys.argv[1:]
    if len(argv) != 2:
        print("usage: worker.py <job-root> <job_id>", file=sys.stderr)
        return 2
    root, job_id = os.path.abspath(argv[0]), argv[1]
    directory = job_dir(root, job_id)
    request = read_json(job_file(root, job_id, "request.json"))
    if request is None:
        print("missing request.json", file=sys.stderr)
        return 1

    work = os.path.join(directory, "work")
    artifacts = os.path.join(directory, "artifacts")
    os.makedirs(work, exist_ok=True)
    os.makedirs(artifacts, exist_ok=True)
    log_path = os.path.join(directory, "job.log")

    started = now()
    worker_pid = os.getpid()
    try:
        start_ticks = process_start_ticks(worker_pid)
    except (OSError, ValueError):
        # The start time is an identity check, not a requirement to run.
        start_ticks = None
    status = {
        "job_id": job_id,
        "run_id": request["run_id"],
        "spec_sha256": request.get("spec_sha256"),
        "state": "running",
        "stage": "starting",
        "progress": 0.0,
        "worker_pid": worker_pid,
        # Only recorded where the platform has process groups; None is honest,
        # a fabricated 0 would make cancellation target the caller's own group.
        "worker_pgid": process_group_id(worker_pid),
        "pid_start_ticks": start_ticks,
        "child_pid": None,
        "started_at": started,
        "started_at_iso": iso(started),
        "budget_seconds": request.get("budget_seconds"),
        "heartbeat_seconds": request.get("heartbeat_seconds"),
        "exit_code": None,
        "exit_reason": None,
    }
    write_status(root, job_id, status)

    env = dict(os.environ)
    env.update(
        {
            "JOB_ID": job_id,
            "JOB_DIR": directory,
            "JOB_WORK": work,
            "JOB_ARTIFACTS": artifacts,
        }
    )
    cuda = request.get("cuda_visible_devices") or ""
    if cuda:
        env["CUDA_VISIBLE_DEVICES"] = cuda

    interval = float(request.get("heartbeat_seconds") or 1.0)
    budget = float(request.get("budget_seconds") or 0)
    log_handle = open(log_path, "ab")
    status["stage"] = "running"
    write_status(root, job_id, status)

    child = subprocess.Popen(
        shell_command(request["command"]),
        shell=IS_WINDOWS,
        cwd=work,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=log_handle,
        stderr=subprocess.STDOUT,
        close_fds=True,
    )
    status["child_pid"] = child.pid
    write_status(root, job_id, status)

    cancel_path = job_file(root, job_id, "cancel_request.json")
    last_write = now()
    exit_reason = None
    cancelled = False
    try:
        while True:
            code = child.poll()
            elapsed = now() - started
            if os.path.exists(cancel_path):
                cancelled = True
                exit_reason = "cancel_requested"
                break
            if budget and elapsed > budget:
                exit_reason = "budget_exceeded"
                break
            if code is not None:
                break
            if now() - last_write >= interval:
                status["progress"] = min(0.99, elapsed / budget) if budget else 0.0
                status["elapsed_seconds"] = round(elapsed, 3)
                status["stage"] = "running"
                write_status(root, job_id, status)
                last_write = now()
            time.sleep(0.2)
    except BaseException:  # noqa: BLE001 - a crashed worker must leave a trace
        traceback.print_exc()
        exit_reason = "worker_error"
    finally:
        if child.poll() is None:
            try:
                child.terminate()
            except OSError:
                pass
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                try:
                    child.kill()
                except OSError:
                    pass
                child.wait(timeout=5)
        try:
            log_handle.flush()
            log_handle.close()
        except OSError:
            pass

    finished = now()
    code = child.returncode
    if cancelled:
        state, reason = "cancelled", "cancel_requested"
    elif exit_reason == "budget_exceeded":
        state, reason = "failed", "budget_exceeded"
    elif exit_reason == "worker_error":
        state, reason = "failed", "worker_error"
    elif code == 0:
        state, reason = "succeeded", "exit_zero"
    else:
        state, reason = "failed", "exit_%s" % (code,)

    files = collect_artifacts(artifacts) if state == "succeeded" else []
    result = {
        "job_id": job_id,
        "state": state,
        "exit_code": code,
        "exit_reason": reason,
        "started_at": started,
        "started_at_iso": iso(started),
        "finished_at": finished,
        "finished_at_iso": iso(finished),
        "elapsed_seconds": round(finished - started, 3),
        "files": files,
    }
    status["elapsed_seconds"] = result["elapsed_seconds"]
    finish(root, job_id, status, result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
