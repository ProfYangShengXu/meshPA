"""A29d: a queued ticket must not starve behind the one workspace slot.

The observed failure was silent: five events admitted in one pass, ``a29d`` and
``a29e`` walked through to ``waiting_review``, and ``a29b`` / ``a29c`` /
``a29f`` stayed ``queued`` with no rejection row anywhere.

The gate is the slot (``SlotBoard.from_tickets`` -- one writer per canonical
workspace), not ``Ticket.may_start_round`` and not the graph.  The slot itself
is by design; what was broken is *who gets it*: every ticket admitted in one
pass carries the same ``created_at``, so the dispatch sort fell back to
``(created_at, ticket.id)`` and a sha256 fragment decided the order.  These
tests pin the fix -- FIFO order plus a ``slot_busy`` row so a wait is
auditable -- and the invariant that lets the queue drain at all: a ticket
waiting for review does not hold the execution slot.
"""

from __future__ import annotations

import json
import types
from pathlib import Path

from xys_superagent.adapters.mcp_entry_file import McpEntryRegistry
from xys_superagent.app.loop import Loop
from xys_superagent.core.types import Report

from conftest import FakeExecutor, ScriptedSource, make_app, make_event

WORKSPACE = "demo"


def _events(count: int) -> list:
    """Events admitted in one pass: identical ``created_at``, distinct threads."""

    return [
        make_event(
            external_id=f"e{i}",
            text=f"work {i}",
            workspace=WORKSPACE,
            scope=("src",),
            thread=f"t{i}",
            created_at=1000.0,
        )
        for i in range(count)
    ]


def _answer(executor: FakeExecutor, clock: list[float]) -> None:
    """Every fresh hand-off answers ``ready`` on its next probe."""

    for index in range(len(executor.handed)):
        handle = f"A{index + 1}"
        if handle not in executor.reports:
            executor.reports[handle] = [
                Report(status="ready", summary=f"done {handle}", at=clock[0])
            ]


def _ticket(loop: Loop, external_id: str):
    return next(t for t in loop.tickets.values() if t.external_id == external_id)


def _entry_names(config: Path) -> set[str]:
    servers = json.loads(config.read_text(encoding="utf-8")).get("mcpServers") or {}
    return {name for name in servers if name.startswith("aio-")}


# ---------------------------------------------------------------------------
# (a) one slot, three tickets, none left queued
# ---------------------------------------------------------------------------


def test_three_tickets_one_slot_all_reach_waiting_review_in_arrival_order(store):
    executor = FakeExecutor()
    clock = [1000.0]
    app = make_app(
        store, {"local": ScriptedSource(_events(3))}, executor, clock=lambda: clock[0]
    )
    loop = Loop(app)

    for _ in range(12):
        if loop.tickets and all(
            t.stage.value == "waiting_review" for t in loop.tickets.values()
        ):
            break
        loop.pass_once()
        _answer(executor, clock)
        clock[0] += 1.0

    stages = {t.external_id: t.stage.value for t in loop.tickets.values()}
    assert stages == {
        "e0": "waiting_review",
        "e1": "waiting_review",
        "e2": "waiting_review",
    }, f"a ticket must not be parked in queued forever: {stages}"
    # The regression: with the hash tie-break the handed-off order was 2, 1, 0.
    assert [work.summary for _, work in executor.handed] == [
        "work 0",
        "work 1",
        "work 2",
    ], "dispatch order must be arrival order, not ticket-id order"


def test_a_slot_wait_is_written_down_once_per_holder(store):
    """Silence was half the bug: the old bare ``continue`` left no trace at all."""

    executor = FakeExecutor()
    clock = [1000.0]
    app = make_app(
        store, {"local": ScriptedSource(_events(3))}, executor, clock=lambda: clock[0]
    )
    loop = Loop(app)

    loop.pass_once()  # one ticket dispatched, two queue behind it
    holder = _ticket(loop, "e0").id

    waits = [r for r in store.since(None) if r.kind == "slot_busy"]
    assert [(row.payload["ticket_id"], row.payload["holder"]) for row in waits] == [
        (_ticket(loop, "e1").id, holder),
        (_ticket(loop, "e2").id, holder),
    ]

    loop.pass_once()  # same holder: an episode is recorded once, not per pass
    assert len([r for r in store.since(None) if r.kind == "slot_busy"]) == 2


# ---------------------------------------------------------------------------
# (b) waiting for review is not holding the execution slot
# ---------------------------------------------------------------------------


def test_a_waiting_review_ticket_does_not_hold_the_slot(store):
    """The "unreviewed tickets eat the slot" hypothesis is false -- and must stay so.

    If it were true no queue could ever drain: every finished ticket would keep
    the workspace claimed until a person spoke.
    """

    executor = FakeExecutor()
    clock = [1000.0]
    app = make_app(
        store, {"local": ScriptedSource(_events(2))}, executor, clock=lambda: clock[0]
    )
    loop = Loop(app)

    loop.pass_once()
    first = _ticket(loop, "e0")
    second = _ticket(loop, "e1")
    assert first.stage.value == "working"
    assert second.stage.value == "queued", "one writer: e1 waits its turn"

    executor.reports["A1"] = [Report(status="ready", summary="done", at=clock[0])]
    clock[0] += 1.0
    loop.pass_once()
    assert first.stage.value == "waiting_review", "e0 must be waiting for a person"
    assert second.stage.value == "queued"

    clock[0] += 1.0
    loop.pass_once()
    assert first.stage.value == "waiting_review", "e0 is still unreviewed"
    assert second.stage.value == "working", (
        "a waiting_review ticket must release the slot; holding it would starve "
        "the queue as soon as one ticket needs a human"
    )
    assert second.assignment is not None


# ---------------------------------------------------------------------------
# (c) e2e in one process: queued -> working -> waiting_review, entry lifecycle
# ---------------------------------------------------------------------------


class _StubRuntime:
    """Just enough ``ProfileRuntime`` for the entry lifecycle.

    The subject here is ``mcp.json`` on disk; the binding registry is A26/A27's
    job.  A hand-built lease keeps this test independent of the gateway repo.
    """

    def __init__(self) -> None:
        self.released: list[str] = []

    def lease_for(self, *, session_binding_id, **_kw):
        return types.SimpleNamespace(
            profile=types.SimpleNamespace(profile_id="coding", revision=2),
            binding=types.SimpleNamespace(
                binding_id=f"b-{session_binding_id}", generation=1
            ),
            to_dict=lambda: {"binding": {"binding_id": f"b-{session_binding_id}"}},
        )

    def release(self, session_binding_id: str) -> None:
        self.released.append(session_binding_id)


def test_new_event_walks_queued_to_waiting_review_and_drops_its_entry(store, tmp_path):
    config = tmp_path / "mcp.json"
    config.write_text(
        json.dumps(
            {"mcpServers": {"keepme": {"command": "bash", "args": ["-c", "true"]}}}
        ),
        encoding="utf-8",
    )
    registry = McpEntryRegistry(
        config,
        repo="/repo",
        python="/py",
        objects_path="/repo/data/capability_objects.toml",
        ttl=600,
    )

    executor = FakeExecutor()
    clock = [1000.0]
    app = make_app(
        store, {"local": ScriptedSource(_events(2))}, executor, clock=lambda: clock[0]
    )
    app.profile_runtime = _StubRuntime()
    app.mcp_entries = registry
    loop = Loop(app)
    walk: list[str] = []

    def step() -> None:
        clock[0] += 1.0
        loop.pass_once()
        if "e1" in {t.external_id for t in loop.tickets.values()}:
            stage = _ticket(loop, "e1").stage.value
            if not walk or walk[-1] != stage:
                walk.append(stage)

    # pass 1: e0 goes queued -> working and gets its identity entry; e1 waits.
    step()
    first, second = _ticket(loop, "e0"), _ticket(loop, "e1")
    assert (first.stage.value, second.stage.value) == ("working", "queued")
    assert _entry_names(config) == {f"aio-{first.id}:r1"}

    # pass 2: e0 reports ready -> waiting_review and its entry goes away.  The
    # slot is only free once that report has been collected, so e1 is still
    # queued here (dispatch runs before collect within a pass).
    executor.reports["A1"] = [Report(status="ready", summary="done 1", at=clock[0])]
    step()
    assert first.stage.value == "waiting_review"
    assert second.stage.value == "queued"
    assert _entry_names(config) == set(), (
        "the finished session's aio-* entry must be gone as soon as ready lands"
    )

    # pass 3: e1 walks queued -> working in the same process and gets its own
    # entry; e0 is still waiting for review and holds nothing.
    step()
    assert (first.stage.value, second.stage.value) == ("waiting_review", "working")
    assert _entry_names(config) == {f"aio-{second.id}:r1"}

    # pass 4: e1 reports ready -> waiting_review in this same process.
    executor.reports["A2"] = [Report(status="ready", summary="done 2", at=clock[0])]
    step()
    assert second.stage.value == "waiting_review"
    assert walk == ["queued", "working", "waiting_review"], (
        f"one process must carry a ticket through the whole walk: {walk}"
    )
    assert _entry_names(config) == set(), "ready must leave no aio-* entry behind"

    served = json.loads(config.read_text(encoding="utf-8"))["mcpServers"]
    assert served == {"keepme": {"command": "bash", "args": ["-c", "true"]}}, (
        "cleanup must never touch foreign servers"
    )
    assert [r.kind for r in store.since(None)].count("identity_entry_issued") == 2
