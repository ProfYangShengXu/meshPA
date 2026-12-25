"""A12: resource claims, rebuilt from live attempts.

Source: the architecture review's section 13.1 ("为什么要改现有槽位模型"):
``core/slot.py`` keys occupancy by workspace, rebuilds only from ``WORKING``
tickets, and lets the same ticket re-enter.  Section 13.2 says a
``resource_claim`` is a canonical resource ID with a holding attempt, and
different aliases of one workspace must normalise to the same claim.

The three assertions from the work order, one test each:

1. 争同一目录要拒绝 -- two tickets whose workspace strings are aliases of one
   directory contend for one claim; the second is refused.  A second *write
   node of the same ticket* is also not the same holder.
2. 旧数据可读 -- a ledger written before attempts (a bare ``working``
   snapshot, or a raw ``{workspace: ticket}`` board) still rebuilds its claim.
3. 重启前后一致 -- the board before a restart, the rebuild after it, and the
   board the new loop uses are the same claim set.
"""

from __future__ import annotations

import pytest

from xys_superagent.app.loop import Loop
from xys_superagent.core.rebuild import (
    ATTEMPT_DISPATCHED,
    ATTEMPT_DONE,
    Attempt,
    rebuild,
)
from xys_superagent.core.slot import (
    READ,
    WRITE,
    Claim,
    SlotBoard,
    resource_id,
)
from xys_superagent.core.types import Record, Report, Stage

from conftest import FakeExecutor, ScriptedSource, make_app, make_event, ticket_fixture


# -- 1. contending for one directory is refused ------------------------------


def test_a12_contending_for_the_same_directory_is_refused():
    busy = ticket_fixture(
        id="t1",
        workspace="demo",
        stage=Stage.WORKING,
        rounds=1,
        assignment="A1",
    )
    board = SlotBoard.from_tickets([busy])

    # Every spelling of the same directory contends for the same resource.
    assert board.holder("demo") == "t1"
    assert board.holder("./demo/") == "t1"
    assert board.holder("demo\\") == "t1"

    other = ticket_fixture(id="t2", workspace="./demo/", stage=Stage.QUEUED)
    assert board.try_acquire(other.workspace, other.id, claim_id="t2:r1") is False, (
        "a different ticket spelling the same directory must not get the lock"
    )

    # A sibling directory is a different resource and may run in parallel.
    sibling = ticket_fixture(id="t3", workspace="demo-two", stage=Stage.QUEUED)
    assert board.try_acquire(sibling.workspace, sibling.id, claim_id="t3:r1") is True


def test_a12_second_write_node_of_the_same_ticket_is_not_the_holder():
    board = SlotBoard()
    assert board.try_acquire("demo", "t1", claim_id="t1:r1") is True
    # Same node retrying is idempotent ...
    assert board.try_acquire("demo", "t1", claim_id="t1:r1") is True
    # ... but a second write node of the same ticket is a different writer.
    assert board.try_acquire("demo", "t1", claim_id="t1:r2") is False, (
        "the old board treated equal ticket ids as one holder; two write nodes "
        "of one ticket must not hold the same resource at once"
    )
    assert board.try_acquire("demo", "t2", claim_id="t2:r1") is False
    board.release_claim("t1", "t1:r1")
    assert board.try_acquire("demo", "t2", claim_id="t2:r1") is True


def test_a12_resource_id_normalises_workspace_aliases():
    assert resource_id("demo") == "demo"
    assert resource_id("./demo/") == "demo"
    assert resource_id("demo\\") == "demo"
    assert resource_id("demo//") == "demo"
    assert resource_id("demo/./sub/../") == "demo"
    assert resource_id("C:/work") == resource_id("c:\\work") == "c:/work"
    assert resource_id("C:\\Work\\") == "c:/work"
    assert resource_id("//Server/Share") == resource_id("//server/share")
    assert resource_id("demo") != resource_id("demo-two")
    assert resource_id("") == ""
    assert resource_id(None) == ""


# -- 2. old data still rebuilds its claim ------------------------------------


def test_a12_old_working_row_without_attempts_still_holds(store):
    legacy = ticket_fixture(
        id="t1",
        key="file:e1",
        workspace="demo",
        stage=Stage.WORKING,
        rounds=0,
        assignment=None,
    )
    store.append(Record(key=legacy.key, kind="ticket", payload=legacy.to_dict()))

    snapshot = rebuild(store.since(None))
    assert snapshot.held_resources == {"demo": "t1"}, (
        "a pre-attempt working row is still a claim; an upgrade must not free "
        "a directory that a running ticket is writing"
    )
    assert SlotBoard.from_tickets(snapshot.tickets.values()).holder("demo") == "t1"
    assert SlotBoard.from_attempts(
        snapshot.tickets.values(), snapshot.attempts
    ).holder("./demo/") == "t1"


def test_a12_old_board_mapping_is_still_readable():
    legacy = SlotBoard(holders={"demo": "t1"})
    assert legacy.holder("./demo/") == "t1"
    assert legacy.holders["demo"] == Claim("demo", "t1", "t1", WRITE)


# -- 3. before and after a restart are the same claim set --------------------


def test_a12_board_is_the_same_before_and_after_a_restart(store):
    event = make_event("e1", thread="t1")
    executor = FakeExecutor()
    app = make_app(
        store,
        {"s": ScriptedSource([event])},
        executor,
        clock=lambda: 1000.0,
    )
    loop = Loop(app)
    loop.pass_once()

    ticket = next(iter(loop.tickets.values()))
    before = SlotBoard.from_tickets(loop.tickets.values()).held_resources()
    assert before == {"demo": ticket.id}

    restarted = Loop(
        make_app(
            store,
            {"s": ScriptedSource([])},
            executor,
            clock=lambda: 1000.0,
        )
    )
    snapshot = rebuild(store.since(None))

    assert snapshot.held_resources == before, (
        "the rebuild must reconstruct exactly the claim the live loop held"
    )
    assert restarted.held_resources == before
    assert (
        SlotBoard.from_tickets(restarted.tickets.values()).held_resources()
        == before
    ), "the restarted loop must seed the same claim"

    restarted.pass_once()
    assert len(executor.handed) == 1, "a rebuilt live attempt is never re-sent"


# -- the stage-table defect A12 removes -------------------------------------


def test_a12_background_work_after_ready_keeps_the_resource(store):
    background = ticket_fixture(
        id="t1",
        key="file:e1",
        workspace="demo",
        stage=Stage.WAITING_REVIEW,
        rounds=1,
        assignment="A1",
        assignment_done=True,
        last_report=Report(status="ready", background_running=True),
    )
    store.append(
        Record(key=background.key, kind="ticket", payload=background.to_dict())
    )

    snapshot = rebuild(store.since(None))
    assert snapshot.attempts["t1:r1"].status == ATTEMPT_DISPATCHED, (
        "a background process keeps the attempt non-terminal"
    )
    assert snapshot.held_resources == {"demo": "t1"}, (
        "the old rule only looked at stage == working and would have freed the "
        "directory while the background build was still writing"
    )
    assert SlotBoard.from_tickets([background]).holder("demo") == "t1"

    contender = ticket_fixture(id="t2", workspace="./demo", stage=Stage.QUEUED)
    board = SlotBoard.from_tickets([background, contender])
    assert board.try_acquire(contender.workspace, contender.id, "t2:r1") is False


def test_a12_ready_with_background_still_blocks_a_second_ticket(store):
    """End-to-end version of the old ``stage == working`` defect."""

    first = make_event("e1", workspace="demo", thread="t1")
    second = make_event("e2", workspace="./demo/", thread="t2", created_at=1001.0)
    executor = FakeExecutor(
        {"A1": [Report(status="ready", summary="ok", background_running=True)]}
    )
    loop = Loop(
        make_app(
            store,
            {"s": ScriptedSource([first, second])},
            executor,
            clock=lambda: 1000.0,
        )
    )

    one = loop.pass_once()
    assert one.dispatched == 1, "t2 must wait: both tickets name the same directory"

    two = loop.pass_once()
    assert two.dispatched == 0, (
        "t1 is waiting_review but its background build still writes; the "
        "second ticket must not enter the same worktree"
    )
    assert [work.workspace for _, work in executor.handed] == ["demo"]


def test_a12_terminal_attempt_frees_the_resource():
    finished = ticket_fixture(
        id="t1",
        workspace="demo",
        stage=Stage.IDLE,
        rounds=1,
        assignment="A1",
        assignment_done=True,
        last_report=Report(status="waiting", background_running=False),
    )
    attempts = {
        "t1:r1": Attempt("t1", 1, "t1:r1", "A1", ATTEMPT_DONE),
    }
    board = SlotBoard.from_tickets([finished], attempts)
    assert board.free("demo"), "a terminated attempt no longer holds the resource"


def test_a12_claim_mode_is_explicit_and_exclusive():
    board = SlotBoard()
    assert board.try_acquire("demo", "t1", "t1:r1", mode=READ) is True
    # The board models one holder per resource; readers are not shared yet.
    assert board.try_acquire("demo", "t2", "t2:r1", mode=READ) is False
    with pytest.raises(ValueError):
        board.try_acquire("demo", "t2", "t2:r1", mode="exclusive")
