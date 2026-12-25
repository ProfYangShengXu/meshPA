"""A25 / §16 T19: a restart in the middle of a static graph.

T19 (review §16): "一支等人、另一支通过，主循环中途重启 -> 已过分支不重跑，
待答仍指原会话，依赖未满足的节点不启动"。

A5 deliberately kept ``GraphSchedule`` pure and left durability to the caller's
ledger.  A restart therefore means: read the node states back from the ledger
and build a new schedule from them.  This test drives exactly that transition,
using the state a restart would persist.  The session identity of the waiting
branch ("待答仍指原会话") is *not* modelled by the pure graph, so this file
asserts the part the graph owns: the waiting node keeps its original dispatch
state instead of being started again.
"""

from __future__ import annotations

from xys_superagent.core.graph import (
    ACCEPTED,
    DISPATCHED,
    PENDING,
    Graph,
    GraphSchedule,
    Node,
)


def _graph() -> Graph:
    """Diamond with one branch that waits for a person (B) and one that passes (C)."""

    return Graph(
        ticket_id="t19",
        nodes=(
            Node(node_id="A"),
            Node(node_id="B", depends_on=("A",)),
            Node(node_id="C", depends_on=("A",)),
            Node(node_id="D", depends_on=("B", "C")),
        ),
    )


def test_t19_restart_keeps_accepted_branch_and_waits_for_the_answer():
    first = GraphSchedule(_graph())
    handed: list[str] = []

    assert first.start_ready(handed.append) == ("A",)
    first.accept("A")
    assert first.start_ready(handed.append) == ("B", "C")
    first.accept("C")  # this branch passed
    assert first.states["B"] == DISPATCHED  # this branch is waiting for a person
    assert handed == ["A", "B", "C"]

    # A restart rebuilds the schedule from the states the ledger persisted; it
    # must not start an accepted node and must not start a dispatched node.
    restarted = GraphSchedule(_graph(), states=dict(first.states))
    assert restarted.states["A"] == ACCEPTED
    assert restarted.states["C"] == ACCEPTED
    assert restarted.states["B"] == DISPATCHED
    assert restarted.states["D"] == PENDING

    # D's dependency B is still unaccepted, so D is not ready; nothing starts.
    assert restarted.ready() == ()
    assert restarted.start_ready(handed.append) == ()
    assert handed == ["A", "B", "C"], (
        "a restart must not re-run the accepted branch or re-dispatch the "
        "branch that is still waiting for an answer"
    )

    # The person answers B.  Only now does the join become ready, and it starts
    # exactly once even if the caller passes over the schedule again.
    restarted.accept("B")
    assert restarted.ready() == ("D",)
    assert restarted.start_ready(handed.append) == ("D",)
    assert restarted.start_ready(handed.append) == ()
    assert handed == ["A", "B", "C", "D"]
