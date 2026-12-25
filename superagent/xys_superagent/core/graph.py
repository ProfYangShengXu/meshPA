"""A static task graph: validate a DAG, then compute the ready set.

Source: the architecture review's section 13.2 ("一个真实可用的图") and the
minimal change in section 13.1.  The first version is deliberately small:

* **static** -- the nodes are fixed when the graph is submitted.  There are no
  conditions, no loops, no scripted edges and no runtime expansion.
* **all dependencies accepted** -- a node becomes ready only after every
  upstream node was *accepted*.  Ready means "the dependencies are satisfied",
  nothing more; budget, sessions and resources are still the scheduler's job.
* **one node per legacy ticket** -- a ticket that predates the graph maps to a
  single node called ``main``, so the graph-aware path and the old path share
  one representation.
* **contactor stays unaware** -- the graph lives above the executor port.  A
  node's dispatch is still one ordinary ``hand_off``; nothing in the work
  reference names a graph or a node.

Everything in this module is pure: no clock, no I/O, no sleeps.  The only
mutable object is :class:`GraphSchedule`, a short-lived bookkeeping aid for the
caller that owns the loop; restart durability is the caller's ledger, not a
hidden cache here.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping

from .slot import MODES, WRITE, resource_id

#: A node the dependencies have not made runnable yet.
PENDING = "pending"
#: The dispatch was committed and handed to an executor; never start it again.
DISPATCHED = "dispatched"
#: The upstream node's output was verified; dependants may now become ready.
ACCEPTED = "accepted"
#: The node's own work failed after its attempts; its dependants are skipped.
FAILED = "failed"
#: A node whose upstream failed.  It is never dispatched and keeps the reason.
SKIPPED_UPSTREAM = "skipped_upstream"
#: A person cancelled the work.  Kept as a terminal state for the same reason.
CANCELLED = "cancelled"

NODE_STATES = frozenset(
    {PENDING, DISPATCHED, ACCEPTED, FAILED, SKIPPED_UPSTREAM, CANCELLED}
)

#: States from which a node may still be started (only pending is).
STARTABLE = frozenset({PENDING})
#: States that never change again.
TERMINAL = frozenset({ACCEPTED, FAILED, SKIPPED_UPSTREAM, CANCELLED})


class GraphError(ValueError):
    """A graph the loop must refuse before it dispatches anything."""

    def __init__(self, problems: Iterable[str]) -> None:
        self.problems = tuple(problems)
        super().__init__("; ".join(self.problems) or "invalid graph")


@dataclass(frozen=True)
class Node:
    """One static unit in the graph.

    ``depends_on`` names other nodes in the same graph.  ``inputs`` names
    artifacts the node consumes; every one of them must be produced by an
    upstream node (a missing output reference is a submission error, not a
    runtime surprise).  ``resources`` is a tuple of ``(resource, mode)`` pairs
    with ``mode`` in ``{"read", "write"}``; the resource id is canonicalised by
    :func:`xys_superagent.core.slot.resource_id` so aliases meet.
    """

    node_id: str
    depends_on: tuple[str, ...] = ()
    executor: str = ""
    inputs: tuple[str, ...] = ()
    outputs: tuple[str, ...] = ()
    resources: tuple[tuple[str, str], ...] = ()
    max_attempts: int = 1

    def __post_init__(self) -> None:
        object.__setattr__(self, "depends_on", tuple(self.depends_on))
        object.__setattr__(self, "inputs", tuple(self.inputs))
        object.__setattr__(self, "outputs", tuple(self.outputs))
        normalised: list[tuple[str, str]] = []
        for entry in self.resources:
            if isinstance(entry, str):
                normalised.append((entry, WRITE))
            else:
                normalised.append((str(entry[0]), str(entry[1])))
        object.__setattr__(self, "resources", tuple(normalised))


@dataclass(frozen=True)
class Graph:
    """A fixed set of nodes for one ticket, at one revision."""

    ticket_id: str
    nodes: tuple[Node, ...]
    graph_revision: int = 1

    def __post_init__(self) -> None:
        object.__setattr__(self, "nodes", tuple(self.nodes))

    # -- shape -------------------------------------------------------------

    def node(self, node_id: str) -> Node | None:
        for node in self.nodes:
            if node.node_id == node_id:
                return node
        return None

    def validate(self) -> tuple[str, ...]:
        """Return every reason this graph must be refused (empty means valid)."""

        problems: list[str] = []
        if not isinstance(self.ticket_id, str) or not self.ticket_id.strip():
            problems.append("graph ticket_id must be a non-empty string")
        if int(self.graph_revision) < 1:
            problems.append("graph_revision must be >= 1")
        if not self.nodes:
            problems.append("graph must contain at least one node")

        by_id: dict[str, Node] = {}
        for node in self.nodes:
            if not isinstance(node.node_id, str) or not node.node_id.strip():
                problems.append("node id must be a non-empty string")
                continue
            if node.node_id in by_id:
                problems.append(f"duplicate node id: {node.node_id}")
                continue
            by_id[node.node_id] = node
            if int(node.max_attempts) < 1:
                problems.append(
                    f"node {node.node_id}: max_attempts must be >= 1"
                )
            problems.extend(_node_resource_problems(node))

        # Every declared output has one unambiguous producer.
        producers: dict[str, str] = {}
        for node in self.nodes:
            if node.node_id not in by_id:
                continue
            for output in node.outputs:
                if not isinstance(output, str) or not output.strip():
                    problems.append(
                        f"node {node.node_id}: output names must be non-empty"
                    )
                    continue
                if output in producers and producers[output] != node.node_id:
                    problems.append(
                        f"output {output!r} is produced by both "
                        f"{producers[output]} and {node.node_id}"
                    )
                else:
                    producers[output] = node.node_id

        for node in self.nodes:
            if node.node_id not in by_id:
                continue
            for dependency in node.depends_on:
                if dependency == node.node_id:
                    problems.append(f"node {node.node_id} depends on itself")
                elif dependency not in by_id:
                    problems.append(
                        f"node {node.node_id} depends on unknown node {dependency!r}"
                    )
            upstream = self.ancestors(node.node_id)
            available = {
                output
                for upstream_id in upstream
                if upstream_id in by_id
                for output in by_id[upstream_id].outputs
            }
            for name in node.inputs:
                if not isinstance(name, str) or not name.strip():
                    problems.append(
                        f"node {node.node_id}: input names must be non-empty"
                    )
                elif name not in available:
                    problems.append(
                        f"node {node.node_id}: input {name!r} has no upstream output"
                    )

        cycle = self._cycle()
        if cycle is not None:
            problems.append("dependency cycle: " + " -> ".join(cycle))
        return tuple(problems)

    def ensure_valid(self) -> None:
        """Raise :class:`GraphError` unless :meth:`validate` is empty."""

        problems = self.validate()
        if problems:
            raise GraphError(problems)

    # -- derived views -----------------------------------------------------

    def ancestors(self, node_id: str) -> set[str]:
        """Every node reachable by following ``depends_on`` upwards."""

        found: set[str] = set()
        stack = list(self.node(node_id).depends_on) if self.node(node_id) else []
        by_id = {node.node_id: node for node in self.nodes}
        while stack:
            current = stack.pop()
            if current in found or current == node_id:
                continue
            found.add(current)
            parent = by_id.get(current)
            if parent is not None:
                stack.extend(parent.depends_on)
        return found

    def descendants(self, node_id: str) -> set[str]:
        """Every node that depends on ``node_id``, directly or transitively."""

        found: set[str] = set()
        changed = True
        while changed:
            changed = False
            for node in self.nodes:
                if node.node_id in found:
                    continue
                if node.node_id != node_id and any(
                    parent in found or parent == node_id
                    for parent in node.depends_on
                ):
                    found.add(node.node_id)
                    changed = True
        return found

    def _cycle(self) -> list[str] | None:
        """Return one dependency cycle as a node path, or ``None``."""

        by_id = {node.node_id: node for node in self.nodes}
        colour: dict[str, int] = {node.node_id: 0 for node in self.nodes}
        stack: list[str] = []

        def visit(node_id: str) -> list[str] | None:
            colour[node_id] = 1
            stack.append(node_id)
            for parent in by_id[node_id].depends_on:
                if parent not in by_id:
                    continue
                if colour[parent] == 1:
                    return stack[stack.index(parent) :] + [parent]
                if colour[parent] == 0:
                    found = visit(parent)
                    if found is not None:
                        return found
            stack.pop()
            colour[node_id] = 2
            return None

        for node in self.nodes:
            if colour[node.node_id] == 0:
                found = visit(node.node_id)
                if found is not None:
                    return found
        return None

    # -- identity ----------------------------------------------------------

    @property
    def spec_digest(self) -> str:
        """Stable digest of the submitted spec; changes when the DAG changes."""

        material = {
            "ticket_id": self.ticket_id,
            "graph_revision": int(self.graph_revision),
            "nodes": [
                {
                    "node_id": node.node_id,
                    "depends_on": list(node.depends_on),
                    "executor": node.executor,
                    "inputs": list(node.inputs),
                    "outputs": list(node.outputs),
                    "resources": [list(entry) for entry in node.resources],
                    "max_attempts": int(node.max_attempts),
                }
                for node in self.nodes
            ],
        }
        return hashlib.sha256(
            json.dumps(material, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()


def _node_resource_problems(node: Node) -> list[str]:
    problems: list[str] = []
    seen: set[str] = set()
    for entry in node.resources:
        resource, mode = entry
        canonical = resource_id(resource)
        if not canonical:
            problems.append(f"node {node.node_id}: illegal resource {resource!r}")
            continue
        if mode not in MODES:
            problems.append(
                f"node {node.node_id}: resource {resource!r} has illegal mode {mode!r}"
            )
        if canonical in seen:
            problems.append(
                f"node {node.node_id}: duplicate resource {canonical!r}"
            )
        seen.add(canonical)
    return problems


def validate_graph(graph: Graph) -> tuple[str, ...]:
    """Pure alias for :meth:`Graph.validate`."""

    return graph.validate()


def ensure_valid(graph: Graph) -> None:
    """Pure alias for :meth:`Graph.ensure_valid`."""

    graph.ensure_valid()


def ready_nodes(graph: Graph, states: Mapping[str, str]) -> tuple[str, ...]:
    """Nodes whose dependencies are all accepted, in declaration order.

    Pure: the result depends only on ``graph`` and ``states``.  A node is
    ready when it is ``pending`` (missing states count as pending) and every
    dependency is ``accepted``.  ``ready`` is not a dispatch: the caller still
    checks budget, sessions and resources, and a node that was started is no
    longer pending, so it is not returned a second time.
    """

    ready: list[str] = []
    for node in graph.nodes:
        if states.get(node.node_id, PENDING) != PENDING:
            continue
        if all(states.get(parent, PENDING) == ACCEPTED for parent in node.depends_on):
            ready.append(node.node_id)
    return tuple(ready)


def plan_dispatch(graph: Graph, states: Mapping[str, str]) -> tuple[str, ...]:
    """Validate first, then return the ready set.

    This is the only gateway the loop uses.  An invalid graph (a cycle, an
    unknown dependency, a missing output reference, an illegal resource)
    raises before any node id is returned, so nothing can be dispatched from
    it.  Validation is cheap and depends only on the immutable spec.
    """

    graph.ensure_valid()
    return ready_nodes(graph, states)


def graph_for_ticket(ticket: Any) -> Graph:
    """Map a ticket to the one-node graph the first version understands.

    Old tickets carry no graph.  They all become the same shape -- one node
    named ``main`` -- so dispatch has one representation to reason about and
    the legacy path is a special case rather than a second code path.  The
    executor name is copied for audit; no graph or node field is added to the
    work reference sent to contactor.
    """

    ticket_id = str(getattr(ticket, "id", "") or "")
    executor = str(getattr(ticket, "executor", "") or "")
    return Graph(
        ticket_id=ticket_id,
        nodes=(Node(node_id="main", executor=executor),),
    )


@dataclass
class GraphSchedule:
    """In-memory scheduling aid for one :class:`Graph`.

    It validates on construction, tracks node states, and offers the two
    transitions the loop needs: ``start`` (commit a dispatch) and either
    ``accept`` or ``fail``.  A failed node marks every descendant
    ``skipped_upstream`` with the reason, so the downstream is never started;
    independent branches keep running.  This object is *not* durable: the
    caller's ledger remains the source of truth, and reconstructing a schedule
    from it is a later ticket, not a hidden cache here.
    """

    graph: Graph
    states: dict[str, str] = field(default_factory=dict)
    reasons: dict[str, str] = field(default_factory=dict)
    started: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        # The gate is here: an invalid graph never becomes a schedule, so no
        # callback can be reached through it.
        self.graph.ensure_valid()
        for node in self.graph.nodes:
            self.states.setdefault(node.node_id, PENDING)
            if self.states[node.node_id] not in NODE_STATES:
                raise ValueError(
                    f"node {node.node_id}: unknown state {self.states[node.node_id]!r}"
                )

    def ready(self) -> tuple[str, ...]:
        return ready_nodes(self.graph, self.states)

    def start(self, node_id: str) -> None:
        """Mark a ready node as dispatched.  A second call is refused."""

        if node_id not in self.ready():
            raise ValueError(
                f"node {node_id!r} is not ready: state={self.states.get(node_id)!r}"
            )
        self.states[node_id] = DISPATCHED
        self.started.append(node_id)

    def accept(self, node_id: str) -> None:
        """Record that an upstream output was verified (``accepted``)."""

        if self.states.get(node_id) != DISPATCHED:
            raise ValueError(
                f"node {node_id!r} cannot be accepted from "
                f"{self.states.get(node_id)!r}"
            )
        self.states[node_id] = ACCEPTED

    def fail(self, node_id: str, reason: str = "") -> None:
        """Final failure: the node fails and every descendant is skipped.

        ``failed`` and ``skipped_upstream`` are terminal.  A node that was
        already accepted keeps its result; the loop only calls ``fail`` on a
        pending or dispatched node.
        """

        state = self.states.get(node_id)
        if state not in (PENDING, DISPATCHED):
            raise ValueError(f"node {node_id!r} cannot fail from {state!r}")
        self.states[node_id] = FAILED
        if reason:
            self.reasons[node_id] = reason
        for downstream in self.graph.descendants(node_id):
            if self.states.get(downstream) in TERMINAL:
                continue
            self.states[downstream] = SKIPPED_UPSTREAM
            self.reasons[downstream] = (
                f"upstream {node_id} failed" + (f": {reason}" if reason else "")
            )

    def start_ready(self, dispatch: Callable[[str], None]) -> tuple[str, ...]:
        """Call ``dispatch`` for each ready node, exactly once per node.

        The dispatch callback runs only after the graph was validated in
        ``__post_init__`` and only for node ids from ``ready()``.  A node is
        marked started immediately, so a second pass over the same schedule
        cannot start it again.
        """

        started_now: list[str] = []
        for node_id in self.ready():
            dispatch(node_id)
            self.start(node_id)
            started_now.append(node_id)
        return tuple(started_now)


__all__ = [
    "ACCEPTED",
    "CANCELLED",
    "DISPATCHED",
    "FAILED",
    "Graph",
    "GraphError",
    "GraphSchedule",
    "NODE_STATES",
    "Node",
    "PENDING",
    "SKIPPED_UPSTREAM",
    "STARTABLE",
    "TERMINAL",
    "ensure_valid",
    "graph_for_ticket",
    "plan_dispatch",
    "ready_nodes",
    "validate_graph",
]
