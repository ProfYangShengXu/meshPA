"""CU-16: the contactor bridge cannot carry a binding -> block, never go anonymous.

The contactor bridge's flat dialect has no field for an opaque binding
reference, and its code lives in another repository.  So the adapter declares
``supports_binding = False`` and the loop refuses a lease-needing ticket
*before* any hand-off (blocked, reason ``bridge_cannot_carry_binding``)
instead of letting it run anonymously and discovering the gap from an empty
receipt.

The contract has five faces, one test group each:

a) an adapter that says it cannot carry a binding blocks a lease-needing ticket
   before hand-off is ever called;
b) an adapter that can carry it returns a receipt whose ``binding_id`` matches
   the lease, and ``observed`` is non-empty;
c) an old bridge with no ``supports_binding`` attribute at all is treated as
   "cannot" -- never silently allowed through;
d) the block is idempotent: a re-scheduled ticket is not blocked a second time
   and does not re-mint leases or write duplicate rows;
e) a plain ticket (no lease) crosses the bridge exactly as before, and the
   adapter returns a legal :class:`Assignment` with an explicit empty receipt.
"""

from __future__ import annotations

from xys_superagent.adapters.exec_cli import CliExecutor
from xys_superagent.adapters.exec_contactor import ContactorExecutor
from xys_superagent.adapters.exec_session import SessionExecutor
from xys_superagent.app.loop import (
    BRIDGE_CANNOT_CARRY_BINDING,
    Loop,
)
from xys_superagent.app.profile_runtime import ProfileRuntime
from xys_superagent.core.capabilities import CapabilityTable
from xys_superagent.core.profiles import ProfileTable
from xys_superagent.core.stage import stage_of
from xys_superagent.core.ticket import Mandate
from xys_superagent.core.types import Assignment, Delivery, Stage, WorkRef

from conftest import ScriptedSource, make_app, make_event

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
        catalog_digest="sha256:catalog-a33",
        default_profile="coding",
    )


def _app(store, executor, clock: list[float], *, with_runtime: bool = True):
    app = make_app(
        store,
        {"local": ScriptedSource([make_event(scope=("src",), created_at=1000.0)])},
        executor,
        clock=lambda: clock[0],
    )
    if with_runtime:
        app.profile_runtime = _runtime()
    return app


def _records(store, kind: str) -> list:
    return [record for record in store.since(None) if record.kind == kind]


class FakeBridge:
    """Adapter double that declares it cannot carry a binding.

    Counts hand-off calls so "blocked before dispatch" is observable as a zero.
    """

    supports_binding = False

    def __init__(self) -> None:
        self.handoff_calls = 0

    def hand_off(self, mandate, work) -> Assignment:
        self.handoff_calls += 1
        return Assignment(f"task-{self.handoff_calls}", receipt={})

    def deliver(self, assignment, message) -> Delivery:
        return Delivery(True, "probe", None)

    def stop(self, assignment, reason) -> None:
        return None


class BindingBridge(FakeBridge):
    """Adapter double that can carry the frozen lease and reports a receipt."""

    supports_binding = True

    def __init__(self) -> None:
        super().__init__()
        self.session_calls = 0
        self.receipts: list[dict] = []

    def hand_off_session(self, mandate, work, lease) -> Assignment:
        self.session_calls += 1
        binding = lease.binding
        receipt = {
            "binding_id": binding.binding_id,
            "generation": binding.generation,
            "native_session_id": binding.native_session_id,
        }
        self.receipts.append(dict(receipt))
        return Assignment(f"task-{self.session_calls}", receipt=receipt)


class OldBridge:
    """An older bridge double that predates the ``supports_binding`` declaration."""

    def __init__(self) -> None:
        self.handoff_calls = 0

    def hand_off(self, mandate, work) -> str:
        self.handoff_calls += 1
        return f"task-{self.handoff_calls}"

    def deliver(self, assignment, message) -> Delivery:
        return Delivery(True, "probe", None)

    def stop(self, assignment, reason) -> None:
        return None


# -- a) bridge cannot carry a binding + ticket needs a lease -> blocked -----


def test_bridge_without_binding_support_blocks_before_hand_off(store):
    clock = [1000.0]
    bridge = FakeBridge()
    loop = Loop(_app(store, bridge, clock))
    loop.pass_once()

    assert bridge.handoff_calls == 0, "hand_off must never run for an anonymous dispatch"
    tickets = list(loop.tickets.values())
    assert len(tickets) == 1
    ticket = tickets[0]
    assert ticket.stage is Stage.BLOCKED
    assert ticket.blocked_reason == BRIDGE_CANNOT_CARRY_BINDING == "bridge_cannot_carry_binding"
    assert ticket.assignment is None, "a blocked ticket has no assignment to probe"

    blocked = _records(store, BRIDGE_CANNOT_CARRY_BINDING)
    assert len(blocked) == 1
    payload = blocked[0].payload
    assert payload["ticket_id"] == ticket.id
    assert payload["reason"] == "bridge_cannot_carry_binding"
    assert payload["executor"] == "FakeBridge"
    # The ticket really did need a lease: the expected binding existed.
    assert payload["expected_binding_id"]
    # And no dispatch row exists for it.
    assert not _records(store, "session_bound")


# -- b) bridge supports binding -> receipt matches lease, observed non-empty -


def test_bridge_with_binding_support_reports_receipt_matching_lease(store):
    clock = [1000.0]
    bridge = BindingBridge()
    loop = Loop(_app(store, bridge, clock))
    loop.pass_once()

    assert bridge.session_calls == 1
    assert bridge.handoff_calls == 0
    bound = _records(store, "session_bound")
    assert len(bound) == 1
    payload = bound[0].payload
    assert bridge.receipts, "bridge returned no receipt"
    assert payload["expected_binding_id"]
    assert payload["observed_binding_id"]
    assert payload["observed_binding_id"] == payload["expected_binding_id"]
    assert payload["observed_binding_id"] == bridge.receipts[0]["binding_id"]
    assert payload["confirmed_at"] == 1000.0 > 0
    assert not _records(store, BRIDGE_CANNOT_CARRY_BINDING)

    ticket = next(iter(loop.tickets.values()))
    assert ticket.stage is not Stage.BLOCKED
    assert ticket.blocked_reason == ""
    assert ticket.assignment == "task-1"


# -- c) old bridge without the attribute is treated as "cannot" --------------


def test_old_bridge_without_supports_binding_attribute_is_blocked(store):
    clock = [1000.0]
    bridge = OldBridge()
    assert not hasattr(bridge, "supports_binding")
    loop = Loop(_app(store, bridge, clock))
    loop.pass_once()

    assert bridge.handoff_calls == 0, "a missing declaration must not be read as support"
    ticket = next(iter(loop.tickets.values()))
    assert ticket.stage is Stage.BLOCKED
    assert ticket.blocked_reason == BRIDGE_CANNOT_CARRY_BINDING
    assert ticket.assignment is None
    blocked = _records(store, BRIDGE_CANNOT_CARRY_BINDING)
    assert len(blocked) == 1
    assert blocked[0].payload["executor"] == "OldBridge"


# -- d) re-scheduling a blocked ticket does not block it again ---------------


def test_blocked_ticket_is_not_blocked_twice_and_releases_its_lease(store):
    clock = [1000.0]
    bridge = FakeBridge()
    app = _app(store, bridge, clock)
    loop = Loop(app)
    loop.pass_once()

    first = _records(store, BRIDGE_CANNOT_CARRY_BINDING)
    assert len(first) == 1
    expected_binding_id = first[0].payload["expected_binding_id"]
    events_after_first = len(app.profile_runtime.audit())
    ticket_id = next(iter(loop.tickets))

    # Next pass, later clock: the ticket is re-scheduled (stage recomputed) but
    # must not be blocked a second time, re-leased, or re-dispatched.
    clock[0] = 1100.0
    loop.pass_once()
    clock[0] = 1200.0
    loop.pass_once()

    assert bridge.handoff_calls == 0
    assert len(_records(store, BRIDGE_CANNOT_CARRY_BINDING)) == 1
    assert len(app.profile_runtime.audit()) == events_after_first, (
        "a blocked ticket must not mint a fresh lease on every pass"
    )
    assert app.profile_runtime.audit()[-1]["event"] == "close", (
        "the lease minted before the refusal must be released"
    )
    assert app.profile_runtime.audit()[-1]["binding_id"] == expected_binding_id
    ticket = loop.tickets[ticket_id]
    assert ticket.stage is Stage.BLOCKED
    assert ticket.blocked_reason == BRIDGE_CANNOT_CARRY_BINDING
    assert ticket.assignment is None

    # Once an executor that can carry the binding is wired in, the same ticket
    # is scheduled normally instead of staying wedged forever.  A new Loop over
    # the same ledger is the restart path: the block is durable, the refusal
    # is not a life sentence.
    capable = BindingBridge()
    clock[0] = 1300.0
    Loop(_app(store, capable, clock)).pass_once()
    assert capable.session_calls == 1
    assert _records(store, BRIDGE_CANNOT_CARRY_BINDING)[0].payload["ticket_id"] == ticket_id
    restored = [
        record
        for record in store.since(None)
        if record.kind == "batch"
        for payload in record.payload.get("tickets", [])
        if payload.get("id") == ticket_id
    ]
    assert restored
    assert restored[-1].payload["tickets"][0]["assignment"] == "task-1"
    assert restored[-1].payload["tickets"][0]["blocked_reason"] == ""


# -- e) a plain ticket (no lease) is handed off exactly as before ------------


def test_plain_ticket_without_lease_through_bridge_is_unchanged(store):
    clock = [1000.0]
    bridge = FakeBridge()
    # No profile runtime -> no lease -> no binding to carry.
    loop = Loop(_app(store, bridge, clock, with_runtime=False))
    loop.pass_once()

    assert bridge.handoff_calls == 1
    ticket = next(iter(loop.tickets.values()))
    assert ticket.assignment == "task-1"
    ticket.refresh_stage(stage_of(ticket.snapshot()), clock[0])
    assert ticket.stage is not Stage.BLOCKED
    assert ticket.blocked_reason == ""
    assert not _records(store, BRIDGE_CANNOT_CARRY_BINDING)
    assert not _records(store, "session_bound")

    # Second pass does not hand off again (the existing one-handoff contract).
    loop.pass_once()
    assert bridge.handoff_calls == 1


def test_contactor_adapter_declares_no_binding_and_returns_legal_assignment():
    assert ContactorExecutor.supports_binding is False
    assert CliExecutor.supports_binding is True
    assert SessionExecutor.supports_binding is True

    calls: list[tuple[str, dict]] = []
    executor = ContactorExecutor("http://127.0.0.1:1/", agent="dsh")

    def fake_rpc(method, params):
        calls.append((method, dict(params)))
        return {"task": {"taskId": "task-9"}}

    executor._rpc = fake_rpc  # type: ignore[method-assign]
    assignment = executor.hand_off(
        Mandate(scope_paths=("src",)),
        WorkRef(
            workspace="demo",
            scope_paths=("src",),
            summary="echo",
            dispatch_key="t1:r1",
            ticket_id="t1",
        ),
    )
    assert isinstance(assignment, Assignment)
    assert assignment == "task-9"
    assert assignment.receipt == {}, "an explicit empty receipt, never None"

    # The wire shape stays flat: agent/text/messageId plus the 2026-12-21
    # gate's required ticketId work key; no binding key.
    assert [method for method, _ in calls] == ["message/send"]
    params = calls[0][1]
    assert set(params) == {"agent", "text", "messageId", "ticketId"}
    assert params["agent"] == "dsh"
    assert params["messageId"] == "t1:r1"
    assert params["ticketId"] == "t1"
    assert "workspace: demo" in params["text"]
