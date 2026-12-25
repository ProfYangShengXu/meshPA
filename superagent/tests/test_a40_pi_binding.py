"""CU-36: PiExecutor carries the frozen binding, env identity and anchor.

The capability gate blocks a lease-needing ticket when the executor does not
declare ``supports_binding``.  pi now declares it, returns the execution-side
receipt from the lease it actually received, and passes the same identity facts
(``XYS_PROFILE`` / ``XYS_TICKET_ID`` / workspace anchor) as the CLI adapter.
"""

from __future__ import annotations

import io
import json
import sys
from pathlib import Path
from types import SimpleNamespace

from xys_superagent.adapters.exec_pi import PiExecutor
from xys_superagent.app.build import build_app
from xys_superagent.app.loop import BRIDGE_CANNOT_CARRY_BINDING, Loop
from xys_superagent.core.ticket import Mandate
from xys_superagent.core.types import Assignment, WorkRef

TICKET = "a1b2c3d4e5"


class FakeProcess:
    def __init__(self) -> None:
        self.stdin = io.StringIO()
        self.stdout = io.StringIO("")
        self.stderr = io.StringIO("")

    def poll(self):
        return 0

    def terminate(self) -> None:
        return None

    def wait(self, timeout=None):
        return 0

    def kill(self) -> None:
        return None


def _fake_popen(captured: list[dict]):
    def popen(argv, **kwargs):
        captured.append({"argv": argv, **kwargs})
        return FakeProcess()

    return popen


def _work(tmp_path: Path, *, dispatch_key: str = f"{TICKET}:r1") -> WorkRef:
    return WorkRef(
        workspace=str(tmp_path),
        scope_paths=("src",),
        summary="pi binding test",
        dispatch_key=dispatch_key,
    )


def _mandate() -> Mandate:
    return Mandate(scope_paths=("src",), allowed_actions=["read", "write"], max_rounds=1)


def _lease(profile_id: str = "coding", binding_id: str = "b-pi-1", generation: int = 4):
    return SimpleNamespace(
        profile=SimpleNamespace(profile_id=profile_id),
        binding=SimpleNamespace(
            binding_id=binding_id,
            generation=generation,
            native_session_id="native-pi-1",
        ),
    )


# a) PiExecutor declares binding support
def test_pi_executor_supports_binding():
    assert PiExecutor.supports_binding is True


# b) lease with binding -> Assignment.receipt carries binding_id / generation
def test_hand_off_session_returns_receipt_from_lease(tmp_path: Path):
    captured: list[dict] = []
    executor = PiExecutor(
        [sys.executable, "-c", "pass"], mode="text", cwd=str(tmp_path), popen=_fake_popen(captured)
    )
    try:
        assignment = executor.hand_off_session(_mandate(), _work(tmp_path), _lease())
    finally:
        executor.close()
    assert isinstance(assignment, Assignment)
    assert assignment.receipt is not None
    assert assignment.receipt["binding_id"] == "b-pi-1"
    assert assignment.receipt["generation"] == 4
    assert assignment.receipt["native_session_id"] == "native-pi-1"


# c) no lease / lease without binding -> receipt stays None, never fabricated
def test_no_binding_means_no_receipt(tmp_path: Path):
    captured: list[dict] = []
    executor = PiExecutor(
        [sys.executable, "-c", "pass"], mode="text", cwd=str(tmp_path), popen=_fake_popen(captured)
    )
    try:
        plain = executor.hand_off(_mandate(), _work(tmp_path))
        no_binding = executor.hand_off_session(
            _mandate(), _work(tmp_path), SimpleNamespace(profile=SimpleNamespace(profile_id="coding"))
        )
        no_lease = executor.hand_off_session(_mandate(), _work(tmp_path), None)
    finally:
        executor.close()
    assert getattr(plain, "receipt", None) is None
    assert isinstance(no_binding, Assignment) and no_binding.receipt is None
    assert isinstance(no_lease, Assignment) and no_lease.receipt is None


# d) hand_off passes XYS_PROFILE / XYS_TICKET_ID and writes the anchor
def test_hand_off_injects_profile_and_ticket_environment(tmp_path: Path):
    captured: list[dict] = []
    executor = PiExecutor(
        [sys.executable, "-c", "pass"], mode="text", cwd=str(tmp_path), popen=_fake_popen(captured)
    )
    try:
        executor.hand_off_session(_mandate(), _work(tmp_path), _lease("review"))
    finally:
        executor.close()
    assert captured, "executor process was not started"
    env = captured[0]["env"]
    assert env["XYS_TICKET_ID"] == TICKET
    assert env["XYS_PROFILE"] == "review"
    payload = json.loads((tmp_path / ".xys-handoff.json").read_text(encoding="utf-8"))
    assert payload["ticket_id"] == TICKET
    assert payload["profile"] == "review"


# e) end-to-end: build kind="pi" + lease -> dispatched, never bridge_blocked
def test_build_pi_executor_with_lease_is_not_blocked(tmp_path: Path):
    events = tmp_path / "events.jsonl"
    events.write_text(
        json.dumps(
            {
                "external_id": "e1",
                "actor": "alice",
                "actor_kind": "person",
                "text": "do the work",
                "workspace": str(tmp_path),
                "scope_paths": [str(tmp_path)],
                "mentions_agent": True,
                "created_at": 1000.0,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    objects = tmp_path / "objects.toml"
    objects.write_text(
        "[[profile]]\n"
        'profile_id = "coding"\n'
        "revision = 1\n"
        "base_capabilities = []\n"
        "callable_capabilities = []\n"
        'provider_policy = "any"\n'
        'workspace_mode = "read-write"\n'
        'model_policy = "code-default"\n',
        encoding="utf-8",
    )
    app = build_app(
        {
            "app": {"database": str(tmp_path / "ledger.db"), "batch_size": 10},
            "policy": {
                "allowed_people": ["alice"],
                "allowed_actions": ["read", "write", "test"],
                "allowed_scope_roots": [str(tmp_path)],
                "default_scope_paths": ["."],
                "max_rounds": 2,
            },
            "sources": {
                "local": {
                    "kind": "file",
                    "path": str(events),
                    "workspace": str(tmp_path),
                }
            },
            "executor": {
                "kind": "pi",
                "mode": "text",
                "cwd": str(tmp_path),
                "command": [sys.executable, "-c", "print('accepted')"],
            },
            "profiles": {"objects": str(objects), "default": "coding"},
        }
    )
    try:
        assert isinstance(app.executor, PiExecutor)
        loop = Loop(app)
        stats = loop.pass_once()
        assert stats.dispatched >= 1
        records = list(app.store.since(None))
        assert not [r for r in records if r.kind == BRIDGE_CANNOT_CARRY_BINDING]
        assert [r for r in records if r.kind == "session_bound"]
        ticket = next(iter(loop.tickets.values()))
        assert ticket.blocked_reason != BRIDGE_CANNOT_CARRY_BINDING
    finally:
        app.close()
