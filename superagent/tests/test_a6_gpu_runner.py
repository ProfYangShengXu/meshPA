"""A6: the five failure branches of the GPU job ledger, on the real runner.

The remote scripts are executed in-process through ``LocalTransport`` with a
temp job root, so every assertion exercises the same code the GPU host runs
(submit.py / status.py / cancel.py / worker.py / artifact.py) without a model,
without a scheduler and without touching /workspace.
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

import pytest

from conftest import ROOT

from xys_superagent.app.gpu import service
from xys_superagent.app.gpu.store import JobsStore
from xys_superagent.app.gpu.transport import (
    LocalTransport,
    RemoteConflict,
    TransportUnreachable,
)

SCRIPTS = ROOT / "xys_superagent" / "app" / "gpu" / "remote"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import remote_lib  # noqa: E402  - the exact module the worker and cancel.py import


def _py(code: str) -> str:
    """A job command that behaves the same under bash (host) and cmd (Windows)."""
    assert '"' not in code and "$" not in code
    return '%s -c "%s"' % (sys.executable, code)


def _process_exists(pid: int) -> bool:
    """The cross-platform form of ``os.path.exists("/proc/<pid>")``."""
    if remote_lib.IS_WINDOWS:
        return remote_lib.process_alive(pid)
    return os.path.exists("/proc/%d" % pid)


def _spec(job_id: str, command: str, **kwargs) -> dict:
    kwargs.setdefault("heartbeat_seconds", 0.2)
    return service.make_spec(job_id, command, **kwargs)


def _wait(transport: LocalTransport, job_id: str, states, timeout: float = 20.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        remote = transport.status(job_id)
        if remote.get("state") in states:
            return remote
        time.sleep(0.1)
    raise AssertionError("job %s never reached %s: %s" % (job_id, states, remote))


class _LostReceipt(LocalTransport):
    """The host persists the job, then the SSH reply is lost on the way back."""

    def submit(self, spec):
        accepted = LocalTransport.submit(self, spec)
        self.last_receipt = accepted
        raise TransportUnreachable("connection reset before the receipt arrived")


class _InterruptedDownload(LocalTransport):
    """Write only ``cut`` bytes of the artifact, then drop the connection."""

    def __init__(self, *args, cut: int, **kwargs):
        super().__init__(*args, **kwargs)
        self.cut = cut

    def download(self, job_id, relpath, offset, target):
        if self.cut is None:
            return super().download(job_id, relpath, offset, target)
        source = os.path.join(self.root, "jobs", job_id, "artifacts", *relpath.split("/"))
        with open(source, "rb") as handle:
            data = handle.read(self.cut)
        mode = "ab" if offset else "wb"
        with open(target, mode) as handle:
            handle.write(data)
        raise TransportUnreachable("connection dropped after %d bytes" % len(data))


class _NoCancel(LocalTransport):
    """Cancel request dies with the SSH connection: no independent ack."""

    def cancel(self, job_id):
        raise TransportUnreachable("ssh closed before cancel.py answered")


class _Unconfirmed(LocalTransport):
    """The host answered, but could not prove the process exited."""

    def cancel(self, job_id):
        return {"job_id": job_id, "confirmed": False, "proc_exited": False, "group_empty": False}


@pytest.fixture()
def ledger(tmp_path: Path):
    store = JobsStore(str(tmp_path / "jobs.sqlite"))
    root = tmp_path / "runner"
    root.mkdir()
    yield store, str(root)
    store.close()


def _cleanup(transport: LocalTransport, job_id: str) -> None:
    try:
        transport.cancel(job_id)
    except Exception:  # noqa: BLE001 - best-effort cleanup of a fake job
        pass


def test_a6_unreachable_is_pending_never_running(ledger):
    """① remote unreachable: keep 待交付 and do not mark the job as running."""

    store, root = ledger
    spec = _spec("unreachable-1", _py("import time;time.sleep(30)"))
    service.register(store, spec)

    class _Down(LocalTransport):
        def submit(self, spec):
            raise TransportUnreachable("no route to host")

    transport = _Down(str(SCRIPTS), job_root=root)
    with pytest.raises(service.PendingDelivery):
        service.submit(store, transport, spec)

    row = store.get("unreachable-1")
    assert row["state"] == "pending"
    assert row["receipt_json"] is None
    assert row["state"] not in ("accepted", "running", "succeeded")
    kinds = [event["kind"] for event in store.events("unreachable-1")]
    assert "dispatch_unreachable" in kinds


def test_a6_lost_receipt_reconciles_the_original_job_id(ledger):
    """② lost reply: adopt the receipt by the original id, never mint a new job."""

    store, root = ledger
    spec = _spec("lost-receipt-1", _py("pass"))
    transport = _LostReceipt(str(SCRIPTS), job_root=root)
    with pytest.raises(service.PendingDelivery):
        service.submit(store, transport, spec)

    # The remote already has it; an unreachable submit never writes a receipt.
    assert store.get("lost-receipt-1")["receipt_json"] is None
    remote_dirs = [p for p in (Path(root) / "jobs").iterdir() if p.is_dir()]
    assert [p.name for p in remote_dirs] == ["lost-receipt-1"]

    plain = LocalTransport(str(SCRIPTS), job_root=root)
    adopted = service.reconcile(store, plain, "lost-receipt-1")
    assert adopted["job_id"] == "lost-receipt-1"
    assert adopted["receipt"]["job_id"] == "lost-receipt-1"
    assert adopted["receipt"]["spec_sha256"] == spec["spec_sha256"]
    kinds = [event["kind"] for event in store.events("lost-receipt-1")]
    assert "receipt_reconciled" in kinds
    # One local row, one remote job dir: the retry did not create a second job.
    assert len(list((Path(root) / "jobs").iterdir())) == 1


def test_a6_worker_survives_the_accepting_connection(ledger):
    """③ disconnect: the detached worker keeps heartbeating after submit returns."""

    store, root = ledger
    spec = _spec("detach-1", _py("import time;time.sleep(2)"))
    transport = LocalTransport(str(SCRIPTS), job_root=root)
    accepted = service.submit(store, transport, spec)
    assert accepted["state"] == "accepted"

    _wait(transport, "detach-1", ("running",))
    first = transport.status("detach-1")
    assert first["state"] == "running"
    assert first["alive"] is True
    pid = first["status"]["worker_pid"]
    assert pid != os.getpid()
    # The submit subprocess is long gone; the worker is in its own session.
    if remote_lib.IS_WINDOWS:
        # Windows has no process groups: worker.py records null instead of a
        # fabricated id, and cancellation falls back to the pid tree.
        assert first["status"]["worker_pgid"] is None
    else:
        assert first["status"]["worker_pgid"] == pid

    time.sleep(0.6)
    second = service.status(store, transport, "detach-1")
    assert second["state"] in ("running", "succeeded")
    assert second["remote_status"]["heartbeat_at"] >= first["heartbeat_at"]
    _wait(transport, "detach-1", ("succeeded",))


def test_a6_half_download_resumes_and_checks_sha256(ledger, tmp_path: Path):
    """④ half package: re-request only the missing tail, publish after sha256."""

    store, root = ledger
    spec = _spec(
        "half-1",
        _py("open(__import__('os').environ['JOB_ARTIFACTS']+'/big.bin','wb').write(bytes(range(256))*4096)"),
    )
    transport = LocalTransport(str(SCRIPTS), job_root=root)
    service.submit(store, transport, spec)
    remote = _wait(transport, "half-1", ("succeeded",))
    manifest = remote["result"]["files"][0]
    assert manifest["path"] == "big.bin"
    assert manifest["size"] == 1024 * 1024

    dest = tmp_path / "download"
    dest.mkdir()
    cut = 300 * 1024
    broken = _InterruptedDownload(str(SCRIPTS), job_root=root, cut=cut)
    with pytest.raises(TransportUnreachable):
        service.fetch(store, broken, "half-1", str(dest))
    part = dest / "big.bin.part"
    assert part.exists() and part.stat().st_size == cut

    resumed = service.fetch(store, transport, "half-1", str(dest))
    entry = resumed["files"][0]
    assert entry["resumed_from"] == cut
    assert entry["transferred"] == manifest["size"] - cut
    assert (dest / "big.bin").stat().st_size == manifest["size"]
    assert service.sha256_file(str(dest / "big.bin")) == manifest["sha256"]
    assert not part.exists()

    # A second fetch sees the verified local file and transfers nothing.
    again = service.fetch(store, transport, "half-1", str(dest))
    assert again["files"][0]["skipped"] is True


def test_a6_half_download_does_not_publish_a_bad_digest(ledger, tmp_path: Path):
    """④ counter-example: a complete but corrupted file must not be published."""

    store, root = ledger
    spec = _spec(
        "half-bad-1",
        _py("open(__import__('os').environ['JOB_ARTIFACTS']+'/data.txt','w').write('ok')"),
    )
    transport = LocalTransport(str(SCRIPTS), job_root=root)
    service.submit(store, transport, spec)
    _wait(transport, "half-bad-1", ("succeeded",))

    dest = tmp_path / "bad"
    dest.mkdir()
    corrupted = _InterruptedDownload(str(SCRIPTS), job_root=root, cut=None)

    real_download = corrupted.download

    def tamper(job_id, relpath, offset, target):
        transferred = real_download(job_id, relpath, offset, target)
        with open(target, "r+b") as handle:
            handle.seek(0)
            handle.write(b"XX")
        return transferred

    corrupted.download = tamper
    with pytest.raises(service.IntegrityError):
        service.fetch(store, corrupted, "half-bad-1", str(dest))
    assert not (dest / "data.txt").exists()
    assert (dest / "data.txt.part").exists()


def test_a6_cancel_needs_an_independent_ack(ledger):
    """⑤ cancel: only the process-table re-read makes it cancelled, not a closed SSH."""

    store, root = ledger
    spec = _spec("cancel-1", _py("import time;time.sleep(60)"))
    transport = LocalTransport(str(SCRIPTS), job_root=root)
    service.submit(store, transport, spec)
    remote = _wait(transport, "cancel-1", ("running",))
    pid = remote["status"]["worker_pid"]

    blind = _NoCancel(str(SCRIPTS), job_root=root)
    with pytest.raises(TransportUnreachable):
        service.cancel(store, blind, "cancel-1")
    row = store.get("cancel-1")
    assert row["state"] in ("accepted", "running")
    assert row["cancel_ack_json"] is None
    assert _process_exists(pid)

    unconfirmed = _Unconfirmed(str(SCRIPTS), job_root=root)
    with pytest.raises(service.CancelUnconfirmed):
        service.cancel(store, unconfirmed, "cancel-1")
    assert store.get("cancel-1")["state"] == "cancel_requested"
    assert _process_exists(pid)

    done = service.cancel(store, transport, "cancel-1")
    assert done["state"] == "cancelled"
    ack = done["cancel_ack"]
    assert ack["confirmed"] is True
    assert ack["proc_exited"] is True
    assert ack["group_empty"] is True
    assert ack["pid"] == pid
    assert ack["signals_sent"]
    if remote_lib.IS_WINDOWS:
        # No killpg on Windows: cancellation must go through the pid tree.
        assert ack["signals_sent"][0] == "TREE_TERMINATE"
    else:
        # POSIX keeps signalling the whole process group.
        assert ack["signals_sent"][0] == "SIGTERM"
    if remote_lib.IS_WINDOWS:
        # os.kill(pid, 0) would *terminate* the process on Windows.
        assert not remote_lib.process_alive(pid)
    else:
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
    kinds = [event["kind"] for event in store.events("cancel-1")]
    for expected in ("cancel_unreachable", "cancel_unconfirmed", "cancel_confirmed"):
        assert expected in kinds


def test_a6_same_job_id_with_different_input_is_rejected(ledger):
    """T-A6-3: conflict on the same job_id, locally and on the host."""

    store, root = ledger
    first = _spec("conflict-1", _py("import time;time.sleep(1)"))
    second = _spec("conflict-1", _py("import time;time.sleep(2)"))
    transport = LocalTransport(str(SCRIPTS), job_root=root)
    service.submit(store, transport, first)
    with pytest.raises(service.JobConflict):
        service.submit(store, transport, second)
    with pytest.raises(RemoteConflict):
        transport.submit(second)
    assert len(list((Path(root) / "jobs").iterdir())) == 1
    _cleanup(transport, "conflict-1")


def test_a6_fake_sleep_lifecycle(ledger):
    """The whole lifecycle for a fake job: accepted -> running -> succeeded."""

    store, root = ledger
    spec = _spec(
        "life-1",
        _py("import time,os;time.sleep(1);open(os.environ['JOB_ARTIFACTS']+'/result.txt','w').write('done')"),
    )
    transport = LocalTransport(str(SCRIPTS), job_root=root)
    accepted = service.submit(store, transport, spec)
    assert accepted["state"] == "accepted"

    remote = _wait(transport, "life-1", ("succeeded",))
    assert remote["status"]["state"] == "succeeded"
    assert remote["status"]["exit_code"] == 0
    assert remote["heartbeat_age"] < 5
    assert [f["path"] for f in remote["result"]["files"]] == ["result.txt"]

    final = service.status(store, transport, "life-1")
    assert final["state"] == "succeeded"
    assert final["last_heartbeat"] is not None


def test_a6_lost_connection_marks_unreachable_then_recovers(ledger):
    """③ the local side shows 失联 while the detached worker keeps running."""

    store, root = ledger
    spec = _spec("drop-1", _py("import time;time.sleep(3)"))
    transport = LocalTransport(str(SCRIPTS), job_root=root)
    service.submit(store, transport, spec)
    _wait(transport, "drop-1", ("running",))

    class _Dropped(LocalTransport):
        def status(self, job_id):
            raise TransportUnreachable("ssh: connection closed by remote host")

    dropped = service.status(store, _Dropped(str(SCRIPTS), job_root=root), "drop-1")
    assert dropped["state"] == "unreachable"
    assert "connection closed" in dropped["last_error"]

    # Reconnect and ask about the *same* job: the worker never stopped.
    recovered = service.status(store, transport, "drop-1")
    assert recovered["state"] in ("running", "succeeded")
    assert recovered["remote_status"]["state"] in ("running", "succeeded")
    assert recovered["job_id"] == "drop-1"
    _wait(transport, "drop-1", ("succeeded",))
