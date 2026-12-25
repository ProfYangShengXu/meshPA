"""Local job ledger logic: T+0 registration, receipt reconciliation, status probe,
cancel confirmation and resumable artifact fetch.

The failure rules from the ticket are encoded here, not in the CLI:

* a job only becomes ``accepted`` after a receipt is persisted locally; an
  unreachable host leaves it ``pending`` (待交付), never ``running``;
* a lost reply is reconciled by the original job_id, never by minting a new one;
* a failed status probe marks the job ``unreachable`` without inventing a
  terminal state, because the remote worker keeps running;
* a cancellation only becomes ``cancelled`` when the remote ack proves the
  process exited — a dropped SSH connection is not evidence.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from typing import Any, Mapping

from .store import JobsStore
from .transport import (
    RemoteConflict,
    RemoteNotFound,
    Transport,
    TransportUnreachable,
)

TERMINAL = ("succeeded", "failed", "cancelled")
JOB_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


class JobNotFound(RuntimeError):
    pass


class JobConflict(RuntimeError):
    pass


class PendingDelivery(RuntimeError):
    def __init__(self, job_id: str, detail: str) -> None:
        super().__init__("job %s registered but not delivered: %s" % (job_id, detail))
        self.job_id = job_id
        self.detail = detail


class JobNotReady(RuntimeError):
    pass


class IntegrityError(RuntimeError):
    pass


class CancelUnconfirmed(RuntimeError):
    def __init__(self, job_id: str, ack: Mapping[str, Any]) -> None:
        super().__init__("cancel of %s is not independently confirmed" % job_id)
        self.job_id = job_id
        self.ack = dict(ack)


def spec_digest(spec: Mapping[str, Any]) -> str:
    fields = (
        "run_id",
        "command",
        "input_sha256",
        "budget_seconds",
        "cuda_visible_devices",
        "heartbeat_seconds",
    )
    payload = {key: spec.get(key) for key in fields}
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def make_spec(
    job_id: str,
    command: str,
    run_id: str | None = None,
    input_sha256: str | None = None,
    budget_seconds: int = 3600,
    cuda_visible_devices: str = "",
    heartbeat_seconds: float = 1.0,
) -> dict:
    if not JOB_ID_RE.match(job_id or ""):
        raise ValueError("invalid job_id: %r" % (job_id,))
    if not command:
        raise ValueError("command must not be empty")
    spec = {
        "job_id": job_id,
        "run_id": run_id or "%s-%d" % (job_id, int(time.time() * 1000)),
        "command": command,
        "input_sha256": input_sha256 or hashlib.sha256(command.encode("utf-8")).hexdigest(),
        "budget_seconds": int(budget_seconds),
        "cuda_visible_devices": str(cuda_visible_devices or ""),
        "heartbeat_seconds": float(heartbeat_seconds),
        "created_by": "gpu-cli",
    }
    spec["spec_sha256"] = spec_digest(spec)
    return spec


def _loads(value: str | None):
    if not value:
        return None
    try:
        return json.loads(value)
    except ValueError:
        return None


def _iso(ts) -> str | None:
    if not ts:
        return None
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def summary(row: Mapping[str, Any]) -> dict:
    return {
        "job_id": row["job_id"],
        "run_id": row["run_id"],
        "state": row["state"],
        "receipt": _loads(row.get("receipt_json")),
        "remote_status": _loads(row.get("remote_status_json")),
        "cancel_ack": _loads(row.get("cancel_ack_json")),
        "spec_sha256": row["spec_sha256"],
        "last_heartbeat": row.get("last_heartbeat"),
        "last_heartbeat_iso": _iso(row.get("last_heartbeat")),
        "last_probe_at": row.get("last_probe_at"),
        "last_error": row.get("last_error"),
        "dispatch_attempts": row.get("dispatch_attempts", 0),
    }


def _lookup(store: JobsStore, job_id: str) -> dict:
    row = store.get(job_id)
    if row is None:
        raise JobNotFound(job_id)
    return row


def register(store: JobsStore, spec: Mapping[str, Any]) -> dict:
    """T+0: persist the local record without contacting the host."""
    existing = store.get(spec["job_id"])
    if existing:
        if existing["spec_sha256"] != spec["spec_sha256"]:
            raise JobConflict(
                "job_id %s already registered with a different input" % spec["job_id"]
            )
        return existing
    return store.create(spec, spec["spec_sha256"])


def submit(store: JobsStore, transport: Transport, spec: Mapping[str, Any]) -> dict:
    row = store.get(spec["job_id"])
    if row:
        if row["spec_sha256"] != spec["spec_sha256"]:
            raise JobConflict("job_id %s already registered with a different input" % spec["job_id"])
        if row.get("receipt_json"):
            return summary(row)
        if row["state"] in TERMINAL:
            return summary(row)
    else:
        row = store.create(spec, spec["spec_sha256"])

    attempts = int(row.get("dispatch_attempts") or 0) + 1
    store.update(spec["job_id"], state="pending", dispatch_attempts=attempts, last_error=None)
    store.add_event(spec["job_id"], "dispatch_attempt", {"attempt": attempts})

    try:
        receipt = transport.submit(spec)
    except TransportUnreachable as exc:
        # ① unreachable: keep 待交付, do not claim the job is running.
        store.update(spec["job_id"], state="pending", last_error=str(exc), last_probe_at=time.time())
        store.add_event(spec["job_id"], "dispatch_unreachable", {"error": str(exc)})
        raise PendingDelivery(spec["job_id"], str(exc)) from exc
    except RemoteConflict as exc:
        store.update(spec["job_id"], state="conflict", last_error=str(exc))
        store.add_event(spec["job_id"], "conflict", {"detail": exc.detail})
        raise JobConflict("remote rejected job_id %s: %s" % (spec["job_id"], exc)) from exc

    store.update(
        spec["job_id"],
        state="accepted",
        receipt_json=json.dumps(receipt, ensure_ascii=False, sort_keys=True),
        last_error=None,
        last_probe_at=time.time(),
    )
    store.add_event(spec["job_id"], "accepted", {"receipt": receipt})
    return summary(store.get(spec["job_id"]))


def _apply_remote(store: JobsStore, row: Mapping[str, Any], remote: Mapping[str, Any]) -> None:
    job_id = row["job_id"]
    updates: dict[str, Any] = {
        "remote_status_json": json.dumps(remote, ensure_ascii=False, sort_keys=True),
        "last_probe_at": time.time(),
        "last_heartbeat": remote.get("heartbeat_at"),
        "last_error": None,
    }
    receipt = remote.get("receipt")
    if receipt and not row.get("receipt_json"):
        updates["receipt_json"] = json.dumps(receipt, ensure_ascii=False, sort_keys=True)
        store.add_event(job_id, "receipt_reconciled", {"job_id": receipt.get("job_id")})
    remote_state = remote.get("state")
    mapped = {
        "accepted": "accepted",
        "running": "running",
        "succeeded": "succeeded",
        "failed": "failed",
        "cancelled": "cancelled",
        "lost": "lost",
    }.get(remote_state)
    if mapped:
        updates["state"] = mapped
    store.update(job_id, **updates)
    if mapped and mapped != row["state"]:
        store.add_event(job_id, "state", {"from": row["state"], "to": mapped})


def reconcile(store: JobsStore, transport: Transport, job_id: str) -> dict:
    """After a lost reply: ask the remote about the *original* job_id."""
    row = _lookup(store, job_id)
    try:
        remote = transport.status(job_id)
    except RemoteNotFound:
        store.add_event(job_id, "reconcile_not_found", {})
        store.update(job_id, last_probe_at=time.time())
        return summary(store.get(job_id))
    except TransportUnreachable as exc:
        store.update(job_id, last_error=str(exc), last_probe_at=time.time())
        store.add_event(job_id, "reconcile_unreachable", {"error": str(exc)})
        raise
    _apply_remote(store, row, remote)
    store.add_event(job_id, "reconciled", {"remote_state": remote.get("state")})
    return summary(store.get(job_id))


def status(store: JobsStore, transport: Transport, job_id: str) -> dict:
    row = _lookup(store, job_id)
    # A pending job may have been accepted remotely even though the reply was
    # lost; a status probe is allowed to adopt the original receipt.
    try:
        remote = transport.status(job_id)
    except RemoteNotFound:
        store.update(job_id, last_probe_at=time.time())
        store.add_event(job_id, "probe_not_found", {"state": row["state"]})
        if row["state"] in ("accepted", "running", "unreachable"):
            store.update(job_id, last_error="remote job directory not found")
        return summary(store.get(job_id))
    except TransportUnreachable as exc:
        if row["state"] not in TERMINAL:
            store.update(
                job_id,
                state="unreachable" if row["state"] != "pending" else "pending",
                last_error=str(exc),
                last_probe_at=time.time(),
            )
            store.add_event(job_id, "probe_unreachable", {"error": str(exc), "kept_state": row["state"]})
        return summary(store.get(job_id))
    _apply_remote(store, row, remote)
    return summary(store.get(job_id))


def cancel(store: JobsStore, transport: Transport, job_id: str) -> dict:
    row = _lookup(store, job_id)
    try:
        ack = transport.cancel(job_id)
    except TransportUnreachable as exc:
        # ⑤ A dropped connection is not a stop proof: leave the state alone.
        store.update(job_id, last_error=str(exc), last_probe_at=time.time())
        store.add_event(job_id, "cancel_unreachable", {"error": str(exc), "state_kept": row["state"]})
        raise
    store.update(
        job_id,
        cancel_ack_json=json.dumps(ack, ensure_ascii=False, sort_keys=True),
        last_probe_at=time.time(),
    )
    confirmed = bool(ack.get("confirmed") and ack.get("proc_exited") and ack.get("group_empty"))
    if confirmed:
        state = "cancelled"
        if ack.get("already_terminal") and ack.get("state_before") in TERMINAL:
            state = ack["state_before"]
        store.update(job_id, state=state, last_error=None)
        store.add_event(job_id, "cancel_confirmed", {"ack": ack})
    else:
        store.update(job_id, state="cancel_requested")
        store.add_event(job_id, "cancel_unconfirmed", {"ack": ack})
        raise CancelUnconfirmed(job_id, ack)
    return summary(store.get(job_id))


def _safe_relpath(path: str) -> str:
    if not path or os.path.isabs(path) or ".." in path.replace("\\", "/").split("/"):
        raise IntegrityError("manifest path is not a safe relative path: %r" % (path,))
    return path


def sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(1 << 20)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def fetch(store: JobsStore, transport: Transport, job_id: str, dest: str) -> dict:
    _lookup(store, job_id)
    remote = transport.status(job_id)
    if remote.get("state") != "succeeded":
        raise JobNotReady("job %s is %s, not succeeded" % (job_id, remote.get("state")))
    result = remote.get("result") or {}
    files = result.get("files")
    if files is None:
        raise JobNotReady("job %s has no final manifest" % job_id)
    os.makedirs(dest, exist_ok=True)
    published = []
    for item in files:
        relpath = _safe_relpath(item["path"])
        size = int(item["size"])
        expected = item["sha256"]
        target = os.path.join(dest, *relpath.split("/"))
        os.makedirs(os.path.dirname(target) or dest, exist_ok=True)
        if os.path.exists(target) and os.path.getsize(target) == size and sha256_file(target) == expected:
            store.record_artifact(job_id, relpath, size, expected, 0, 0)
            published.append({"path": relpath, "skipped": True, "resumed_from": 0, "sha256": expected})
            continue

        part = target + ".part"
        offset = os.path.getsize(part) if os.path.exists(part) else 0
        if offset > size:
            os.remove(part)
            offset = 0
        transferred = transport.download(job_id, relpath, offset, part)
        got_size = os.path.getsize(part)
        got_sha = sha256_file(part)
        if got_size != size or got_sha != expected:
            # ④ Publish only after the digest matches; a truncated .part stays
            # around so the next fetch asks only for the missing tail.
            raise IntegrityError(
                "sha256/size mismatch for %s: got %d bytes %s, expected %d bytes %s"
                % (relpath, got_size, got_sha, size, expected)
            )
        os.replace(part, target)
        store.record_artifact(job_id, relpath, size, expected, transferred, offset)
        published.append(
            {"path": relpath, "skipped": False, "resumed_from": offset, "transferred": transferred, "sha256": expected}
        )
    store.add_event(job_id, "fetched", {"dest": os.path.abspath(dest), "files": published})
    return {"job_id": job_id, "dest": os.path.abspath(dest), "files": published}
