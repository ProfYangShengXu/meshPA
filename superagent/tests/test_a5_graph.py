"""A5: the static DAG -- validation plus a pure ready set.

Source: the architecture review's section 13.2 ("一个真实可用的图") and the
minimal change in section 13.1 ("保留单写者循环，新增纯函数计算就绪节点").

The first version is static, not dynamic: fixed nodes, no conditions, no loops,
no runtime expansion.  The four assertions from the work order, one test each:

1. 环拒绝零派发 -- a cycle (and the other malformed shapes) is refused before
   any node can reach ``hand_off``; the loop dispatches nothing.
2. 菱形图汇合只启动一次 -- the join node waits for both upstreams, starts
   once, and a repeated pass over the same schedule does not start it again.
3. 旧票回归一致 -- an old ticket maps to one node named ``main`` and keeps the
   exact dispatch behaviour: one hand-off, same stable dispatch key, no graph
   detail in the work reference the executor sees.
4. 上游失败下游 skipped_upstream -- a failed node marks its descendants
   ``skipped_upstream`` with the reason; an independent sibling still runs and
   the failed branch is never started.
"""

from __future__ import annotations

import pytest

import xys_superagent.app.loop as loop_module
from xys_superagent.app.loop import Loop
from xys_superagent.core.graph import (
    ACCEPTED,
    DISPATCHED,
    FAILED,
    PENDING,
    SKIPPED_UPSTREAM,
    Graph,
    GraphError,
    GraphSchedule,
    Node,
    graph_for_ticket,
    plan_dispatch,
    ready_nodes,
)
from xys_superagent.core.types import Stage

from conftest import FakeExecutor, ScriptedSource, make_app, make_event, ticket_fixture


def _node(
    node_id: str,
    *,
    depends_on=(),
    inputs=(),
    outputs=(),
    resources=(),
    max_attempts: int = 1,
) -> Node:
    return Node(
        node_id=node_id,
        depends_on=tuple(depends_on),
        inputs=tuple(inputs),
        outputs=tuple(outputs),
        resources=tuple(resources),
        max_attempts=max_attempts,
    )


def _graph(*nodes: Node, ticket_id: str = "t1", revision: int = 1) -> Graph:
    return Graph(ticket_id=ticket_id, nodes=tuple(nodes), graph_revision=revision)


# -- 1. a cycle is refused; nothing is dispatched ----------------------------


def test_a5_cycle_is_rejected_before_any_node_is_dispatched(monkeypatch, store):
    a = _node("a", depends_on=("b",))
    b = _node("b", depends_on=("a",))
    cycle = _graph(a, b)

    problems = cycle.validate()
    assert any("cycle" in problem for problem in problems), problems
    with pytest.raises(GraphError):
        GraphSchedule(cycle)
    with pytest.raises(GraphError):
        plan_dispatch(cycle, {})

    # The other malformed shapes from section 13.2 item 1 are refused too.
    checks = {
        "duplicate node id": _graph(_node("a"), _node("a")).validate(),
        "unknown node": _graph(_node("a", depends_on=("ghost",))).validate(),
        "depends on itself": _graph(_node("a", depends_on=("a",))).validate(),
        "no upstream output": _graph(
            _node("a", outputs=("artifact",)),
            _node("b", depends_on=("a",), inputs=("missing",)),
        ).validate(),
        "illegal resource": _graph(
            _node("a", resources=(("", "write"), ("demo", "rw")))
        ).validate(),
    }
    for phrase, found in checks.items():
        assert any(phrase in problem for problem in found), (phrase, found)

    # Integration: an invalid graph never reaches the executor, and the loop
    # reports the refusal instead of dispatching.
    source = ScriptedSource([make_event(external_id="e1")])
    executor = FakeExecutor()
    app = make_app(store, {"local": source}, executor)
    monkeypatch.setattr(loop_module, "graph_for_ticket", lambda ticket: cycle)
    loop = Loop(app)
    stats = loop.pass_once()
    assert stats.dispatched == 0
    assert executor.handed == []
    assert stats.errors == 1
    kinds = [record.kind for record in app.store.since(None)]
    assert "graph_invalid" in kinds


# -- 2. a diamond join starts exactly once -----------------------------------


def test_a5_diamond_join_starts_once_after_both_upstreams_accept():
    diamond = _graph(
        _node("A", outputs=("frozen",)),
        _node("B", depends_on=("A",), inputs=("frozen",)),
        _node("C", depends_on=("A",), inputs=("frozen",)),
        _node("D", depends_on=("B", "C"), inputs=("frozen",)),
    )
    schedule = GraphSchedule(diamond)
    handed: list[str] = []

    assert schedule.ready() == ("A",)
    assert schedule.start_ready(handed.append) == ("A",)
    # A was started; repeated passes must not start it again.
    for _ in range(3):
        assert schedule.start_ready(handed.append) == ()
    schedule.accept("A")

    assert schedule.ready() == ("B", "C")
    assert schedule.start_ready(handed.append) == ("B", "C")
    schedule.accept("B")
    assert schedule.ready() == (), "the join must wait for both upstreams"
    schedule.accept("C")

    assert schedule.ready() == ("D",)
    assert schedule.start_ready(handed.append) == ("D",)
    assert schedule.states["D"] == DISPATCHED
    for _ in range(3):
        assert schedule.start_ready(handed.append) == ()
        assert schedule.ready() == ()
    assert handed == ["A", "B", "C", "D"]
    assert schedule.started.count("D") == 1


# -- 3. an old ticket maps to ``main`` and dispatches as before ---------------


def test_a5_legacy_ticket_maps_to_main_and_keeps_old_dispatch(store):
    ticket = ticket_fixture(id="legacy", stage=Stage.QUEUED)
    graph = graph_for_ticket(ticket)
    assert [node.node_id for node in graph.nodes] == ["main"]
    assert graph.validate() == ()
    assert plan_dispatch(graph, {}) == ("main",)

    source = ScriptedSource(
        [make_event(external_id="e1", workspace="demo", scope=("src/parser",))]
    )
    executor = FakeExecutor()
    app = make_app(store, {"local": source}, executor)
    loop = Loop(app)

    first = loop.pass_once()
    assert first.dispatched == 1
    assert len(executor.handed) == 1
    _mandate, work = executor.handed[0]
    created = next(iter(loop.tickets.values()))
    assert work.dispatch_key == f"{created.id}:r1"
    assert work.workspace == "demo"
    assert work.scope_paths == ("src/parser",)
    # Contactor sees one ordinary WorkRef; it never learns about the graph.
    assert "graph" not in work.__dict__
    assert "node" not in work.__dict__

    # The same old-ticket invariant: a second pass does not dispatch again.
    second = loop.pass_once()
    assert second.dispatched == 0
    assert len(executor.handed) == 1
    assert created.rounds == 1


# -- 4. an upstream failure skips only its downstream ------------------------


def test_a5_upstream_failure_marks_downstream_skipped_upstream():
    diamond = _graph(
        _node("A"),
        _node("B", depends_on=("A",)),
        _node("C", depends_on=("A",)),
        _node("D", depends_on=("B", "C")),
    )
    schedule = GraphSchedule(diamond)
    handed: list[str] = []
    schedule.start_ready(handed.append)
    schedule.accept("A")
    schedule.start("B")

    schedule.fail("B", "baseline replay crashed")

    assert schedule.states["B"] == FAILED
    assert schedule.states["D"] == SKIPPED_UPSTREAM
    assert "B" in schedule.reasons["D"]
    assert "baseline replay crashed" in schedule.reasons["D"]
    # The sibling branch is independent and still runs.
    assert schedule.states["C"] == PENDING
    assert schedule.ready() == ("C",)
    assert "D" not in schedule.started

    schedule.start_ready(handed.append)
    schedule.accept("C")
    assert handed == ["A", "C"]
    assert schedule.started == ["A", "B", "C"]
    assert schedule.ready() == ()
    assert schedule.states["D"] == SKIPPED_UPSTREAM
    assert schedule.started.count("D") == 0
