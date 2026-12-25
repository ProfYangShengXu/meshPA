"""CU-15b: dispatch records separate the expected binding from the observed one.

The execution-side receipt is evidence, not a copy of the host's expectation.
When an adapter returns no receipt, ``observed_binding_id`` must remain empty
and ``confirmed_at`` must remain 0 -- never backfilled from ``expected``.
"""

from __future__ import annotations

import sys
from types import SimpleNamespace

from xys_superagent.adapters.exec_cli import CliExecutor
from xys_superagent.adapters.exec_session import SessionExecutor
from xys_superagent.app.loop import Loop
from xys_superagent.app.profile_runtime import ProfileRuntime
from xys_superagent.core.capabilities import CapabilityTable
from xys_superagent.core.profiles import ProfileTable
from xys_superagent.core.ticket import Mandate
from xys_superagent.core.types import Assignment, WorkRef

from conftest import FakeExecutor, ScriptedSource, make_app, make_event

PROFILE_TABLE = ProfileTable.from_mapping(
    {
        "profile": [
            {
                "profile_id": "coding",
                "revision": 2,
                "base_capabilities": [],
                "callable_capabilities": [],
                "provider_policy": "any",
                "workspace_mode": "read-write",
                "model_policy": "code-default",
            }
        ],
        "agent": [],
    }
)


def _runtime() -> ProfileRuntime:
    return ProfileRuntime(
        PROFILE_TABLE,
        CapabilityTable(),
        catalog_digest="sha256:catalog-a31",
        default_profile="coding",
    )


def _app(store, executor, clock: list[float], *, events=None):
    app = make_app(
        store,
        {"local": ScriptedSource(events or [make_event()])},
        executor,
        clock=lambda: clock[0],
    )
    app.profile_runtime = _runtime()
    return app


def _events(count: int, *, workspaces: bool = False) -> list:
    return [
        make_event(
            external_id=f"e{i}",
            text=f"work {i}",
            workspace=f"ws-{i}" if workspaces else "demo",
            scope=("src",),
            thread=f"t{i}",
            created_at=1000.0,
        )
        for i in range(count)
    ]


def _records(store, kind: str) -> list:
    return [record for record in store.since(None) if record.kind == kind]


def _required_fields(record) -> dict:
    payload = record.payload
    for field in (
        "expected_binding_id",
        "observed_binding_id",
        "attempt_id",
        "native_session_id",
        "generation",
        "profile_digest",
        "catalog_digest",
        "expires_at",
        "confirmed_at",
    ):
        assert field in payload, f"missing dispatch field {field!r}: {payload}"
    return payload


class ReceiptExecutor(FakeExecutor):
    """Fake executor that returns an execution-side receipt from hand_off_session."""

    def __init__(self, mutate=None) -> None:
        super().__init__()
        self.mutate = mutate
        self.receipts: list[dict] = []

    def hand_off_session(self, mandate, work, lease):
        handle = f"A{len(self.handed) + 1}"
        self.handed.append((mandate, work))
        binding = lease.binding
        receipt = {
            "binding_id": binding.binding_id,
            "generation": binding.generation,
            "native_session_id": binding.native_session_id,
        }
        if self.mutate is not None:
            self.mutate(receipt, lease)
        self.receipts.append(dict(receipt))
        return Assignment(handle, receipt=receipt)


class NoReceiptExecutor(FakeExecutor):
    """Fake executor that receives the lease but does not report a receipt."""

    def hand_off_session(self, mandate, work, lease):
        handle = f"A{len(self.handed) + 1}"
        self.handed.append((mandate, work))
        return Assignment(handle)  # receipt defaults to None


# a) adapter returns a receipt -> observed is exactly that value, confirmed_at > 0
def test_receipt_from_executor_is_recorded_as_observed(store):
    clock = [1000.0]
    executor = ReceiptExecutor()
    loop = Loop(_app(store, executor, clock))
    loop.pass_once()

    bound = _records(store, "session_bound")
    assert len(bound) == 1
    payload = _required_fields(bound[0])
    assert payload["expected_binding_id"]
    assert executor.receipts
    assert payload["observed_binding_id"] == executor.receipts[0]["binding_id"]
    assert payload["observed_binding_id"] == payload["expected_binding_id"]
    assert payload["confirmed_at"] == 1000.0 > 0
    assert payload["attempt_id"] == f"{bound[0].payload['ticket_id']}:r1"
    assert payload["profile_digest"]
    assert payload["catalog_digest"] == "sha256:catalog-a31"
    assert payload["expires_at"] > 0


# b) no receipt -> observed stays empty and confirmed_at stays 0 (no backfill)
def test_no_receipt_leaves_observed_empty_and_unconfirmed(store):
    clock = [1000.0]
    loop = Loop(_app(store, NoReceiptExecutor(), clock))
    loop.pass_once()

    payload = _required_fields(_records(store, "session_bound")[0])
    assert payload["expected_binding_id"]
    assert payload["observed_binding_id"] == ""
    assert payload["observed_binding_id"] != payload["expected_binding_id"]
    assert payload["confirmed_at"] == 0
    assert not _records(store, "binding_mismatch")


# c) two tickets on the same profile get distinct expected binding ids
def test_two_tickets_same_profile_record_distinct_expected_bindings(store):
    clock = [1000.0]
    executor = ReceiptExecutor()
    loop = Loop(_app(store, executor, clock, events=_events(2, workspaces=True)))
    loop.pass_once()

    bound = _records(store, "session_bound")
    assert len(bound) == 2
    payloads = [_required_fields(record) for record in bound]
    assert {payload["profile_id"] for payload in payloads} == {"coding"}
    first, second = payloads
    assert first["expected_binding_id"]
    assert second["expected_binding_id"]
    assert first["expected_binding_id"] != second["expected_binding_id"]
    assert first["observed_binding_id"] == first["expected_binding_id"]
    assert second["observed_binding_id"] == second["expected_binding_id"]
    assert first["attempt_id"] != second["attempt_id"]


# d) generation mismatch -> keep lease generation, add one auditable mismatch row
def test_generation_mismatch_is_recorded_without_overwriting_expected(store):
    clock = [1000.0]
    wrong_generation = 99

    def corrupt(receipt, lease):
        receipt["generation"] = wrong_generation

    executor = ReceiptExecutor(mutate=corrupt)
    loop = Loop(_app(store, executor, clock))
    loop.pass_once()

    bound = _records(store, "session_bound")
    assert len(bound) == 1
    payload = _required_fields(bound[0])
    assert payload["generation"] == 1, "lease generation must not be silently overwritten"
    assert payload["observed_binding_id"] == payload["expected_binding_id"]
    assert payload["confirmed_at"] == 1000.0

    mismatches = _records(store, "binding_mismatch")
    assert len(mismatches) == 1
    mismatch = mismatches[0].payload
    assert mismatch["ticket_id"] == payload["ticket_id"]
    assert mismatch["attempt_id"] == payload["attempt_id"]
    assert mismatch["lease_generation"] == 1
    assert mismatch["receipt_generation"] == wrong_generation
    assert mismatch["differences"]["generation"] == {
        "expected": 1,
        "observed": wrong_generation,
    }


# e) existing dispatch behaviour is unchanged: one handoff per ticket, FIFO order
def test_dispatch_handoff_count_and_order_unchanged_without_lease(store):
    clock = [1000.0]
    executor = FakeExecutor()
    app = make_app(
        store,
        {"local": ScriptedSource(_events(3, workspaces=True))},
        executor,
        clock=lambda: clock[0],
    )
    loop = Loop(app)
    loop.pass_once()

    assert len(executor.handed) == 3
    assert [work.summary for _, work in executor.handed] == [
        "work 0",
        "work 1",
        "work 2",
    ]
    loop.pass_once()
    assert len(executor.handed) == 3, "already assigned tickets must not be handed off twice"


# adapter side: exec_cli / exec_session fill receipt from the lease they receive
def test_cli_executor_fills_receipt_from_lease_and_leaves_it_empty_without_lease(tmp_path):
    lease = SimpleNamespace(
        profile=SimpleNamespace(profile_id="coding"),
        binding=SimpleNamespace(
            binding_id="b-cli-1", generation=4, native_session_id="native-cli-1"
        ),
    )
    work = WorkRef(
        workspace=str(tmp_path),
        scope_paths=("src",),
        summary="echo",
        dispatch_key="t1:r1",
    )
    executor = CliExecutor([sys.executable, "-c", "pass"], cwd=str(tmp_path))
    try:
        with_receipt = executor.hand_off_session(
            Mandate(scope_paths=("src",)), work, lease
        )
        no_lease = executor.hand_off(Mandate(scope_paths=("src",)), work)
    finally:
        executor.close()
    assert isinstance(with_receipt, Assignment)
    assert with_receipt.receipt == {
        "binding_id": "b-cli-1",
        "generation": 4,
        "native_session_id": "native-cli-1",
    }
    assert no_lease.receipt is None


def test_session_executor_fills_receipt_from_lease():
    runtime = _runtime()
    lease = runtime.lease_for(
        session_binding_id="sess-a31",
        profile_id="coding",
        caller="superagent",
        native_session_id="native-session-a31",
    )
    executor = SessionExecutor(["unused"])
    executor._round_trip = lambda request: {"op": "session_result", "ok": True}
    handle = executor.hand_off_session(
        Mandate(scope_paths=("src",)),
        WorkRef(workspace="demo", scope_paths=("src",), summary="echo", dispatch_key="t1:r1"),
        lease,
    )
    assert isinstance(handle, Assignment)
    assert handle.receipt == {
        "binding_id": lease.binding.binding_id,
        "generation": lease.binding.generation,
        "native_session_id": "native-session-a31",
    }
