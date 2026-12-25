"""The identity map of review §4.1 (身份与幂等).

Eight kinds of identity address the same piece of work from different systems:

``ticket_id`` -> ``attempt_id`` / ``dispatch_key`` -> contactor ``taskId`` ->
``run_id`` -> ``block_id`` + ``commit`` -> ``asset_id``, plus the entrance event
(``source_id`` + ``external_id``) and ``question_id`` / ``answer_id``.

This module is the *pure* half: it says how one observed association is
represented, and how several associations become one connected identity
(``IdentityCluster``).  It has no clock, no I/O and knows nothing about SQLite;
:mod:`xys_superagent.adapters.identity_map_sqlite` is the persistence half.

Two rules are enforced here rather than in a prompt:

* **exact keys only** -- two records join only when an id string is equal.
  ``summary``/``title`` is metadata; it is never a join key.  Two tickets with
  the same title therefore stay two clusters.
* **a missing key is not a guess** -- a record whose explicit reference cannot
  be interpreted (an ``originMessageId`` that is not ``ticket:rN``, a block
  without its commit) is kept as an *unmatched* link with a reason.  It is not
  dropped and it is not merged into a neighbour.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Sequence

#: The eight identity families of §4.1.  ``block`` is one family carried by two
#: columns (``block_id`` + ``commit``); both must be present to be an identity.
KINDS: tuple[str, ...] = (
    "ticket",
    "attempt",
    "task",
    "run",
    "block",
    "asset",
    "event",
    "question",
    "answer",
)

#: An attempt id is ``<ticket_id>:r<round>`` (§4.1: "沿用 ticket.id:rN").
#: The ticket part may not contain ``:`` or whitespace, so two different pairs
#: cannot collide on one string.
_ATTEMPT_RE = re.compile(r"^(?P<ticket>[^:\s]+):r(?P<round>[1-9][0-9]*)$")

MATCHED = "matched"
UNMATCHED = "unmatched"


def parse_attempt_ref(value: Any) -> tuple[str, str] | None:
    """Return ``(ticket_id, attempt_id)`` for a ``ticket:rN`` reference.

    ``None`` means "this is not the documented shape"; callers must mark the
    record unmatched instead of coining a ticket id out of an arbitrary string
    (the real ``wave-all-A17-...`` dispatch keys are exactly this case).
    """

    if not isinstance(value, str):
        return None
    match = _ATTEMPT_RE.match(value.strip())
    if match is None:
        return None
    return match.group("ticket"), value.strip()


def make_attempt_id(ticket_id: str, round_no: int) -> str:
    """Build ``ticket.id:rN`` and refuse values that would not round-trip."""

    ticket = (ticket_id or "").strip()
    if not ticket or ":" in ticket or re.search(r"\s", ticket):
        raise ValueError(f"ticket_id is not usable in an attempt id: {ticket_id!r}")
    if int(round_no) < 1:
        raise ValueError("round_no must be >= 1")
    return f"{ticket}:r{int(round_no)}"


def asset_id_for_parts(parts: Sequence[Mapping[str, Any]]) -> str:
    """SHA-256 of the bytes an artifact declares (§4.1: "对实际字节").

    For a plain text artifact the bytes are the concatenated UTF-8 text parts.
    An artifact that carries anything other than text is frozen as its
    canonical JSON list (the "versioned manifest" branch of the same sentence),
    so the digest is reproducible without re-creating the transport wrapper.
    """

    text_parts: list[str] = []
    only_text = True
    for part in parts:
        if not isinstance(part, Mapping) or part.get("kind") != "text":
            only_text = False
            break
        text_parts.append(str(part.get("text") or ""))
    if only_text:
        return hashlib.sha256("".join(text_parts).encode("utf-8")).hexdigest()
    material = json.dumps(
        list(parts), ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(material).hexdigest()


def _clean(value: Any) -> str | None:
    """Normalise an id to a stripped non-empty string, or ``None``."""

    if value is None:
        return None
    text = str(value).strip()
    return text or None


@dataclass(frozen=True)
class IdentityLink:
    """One durable association observed in one source system.

    A link is a row of the mapping table before clustering: the ids that one
    record proves belong together, who produced the record and when.  A link
    with a single id is legal (an isolated record); :func:`cluster_links` will
    surface it as a cluster missing the other families.
    """

    source_system: str
    relation: str
    ticket_id: str | None = None
    attempt_id: str | None = None
    task_id: str | None = None
    #: Which bridge instance issued ``task_id``.  §4.1 line 104 says a task is
    #: located by *bridge instance + taskId*: the same 16-hex id from two
    #: bridges is two tasks.  Recorded as provenance; clustering refuses to
    #: merge the same task id seen on two different bridges.
    bridge_id: str = ""
    run_id: str | None = None
    block_id: str | None = None
    commit_id: str | None = None
    asset_id: str | None = None
    source_id: str | None = None
    external_id: str | None = None
    question_id: str | None = None
    answer_id: str | None = None
    #: The opaque handle the executor returned for this attempt.  For the
    #: contactor bridge it equals ``task_id``; for a local CLI executor it is
    #: ``cli-...`` and is *not* a taskId, which is why it is not folded in.
    executor_handle: str = ""
    dispatched_by: str = ""
    scope: str = ""
    observed_at: float | None = None
    acceptance: Mapping[str, Any] | None = None
    #: Stable key of the observed record inside its source (dedup key).
    raw_ref: str = ""
    match: str = MATCHED
    unmatched_reason: str = ""

    def normalised(self) -> "IdentityLink":
        """Strip ids and derive the two composite keys that are not columns.

        ``event`` is ``source_id + external_id`` and ``block`` is
        ``block_id + commit``; neither family has its own single column.
        """

        block_id = _clean(self.block_id)
        commit_id = _clean(self.commit_id)
        reason = self.unmatched_reason
        match = self.match
        if (block_id is None) != (commit_id is None):
            match = UNMATCHED
            reason = (
                "block_id 与 commit 必须同时存在才能定位一个块；"
                f"只看到 block_id={block_id!r} commit={commit_id!r}"
            )
        if match not in (MATCHED, UNMATCHED):
            raise ValueError(f"unknown match state: {match!r}")
        return IdentityLink(
            source_system=str(self.source_system).strip(),
            relation=str(self.relation).strip(),
            ticket_id=_clean(self.ticket_id),
            attempt_id=_clean(self.attempt_id),
            task_id=_clean(self.task_id),
            bridge_id=str(self.bridge_id or "").strip(),
            run_id=_clean(self.run_id),
            block_id=block_id,
            commit_id=commit_id,
            asset_id=_clean(self.asset_id),
            source_id=_clean(self.source_id),
            external_id=_clean(self.external_id),
            question_id=_clean(self.question_id),
            answer_id=_clean(self.answer_id),
            executor_handle=str(self.executor_handle or "").strip(),
            dispatched_by=str(self.dispatched_by or "").strip(),
            scope=str(self.scope or "").strip(),
            observed_at=self.observed_at,
            acceptance=dict(self.acceptance) if self.acceptance else None,
            raw_ref=str(self.raw_ref or "").strip(),
            match=match,
            unmatched_reason=reason,
        )

    def nodes(self) -> tuple[tuple[str, str], ...]:
        """The ``(kind, value)`` identities this link proves belong together."""

        found: list[tuple[str, str]] = []
        for kind, value in (
            ("ticket", self.ticket_id),
            ("attempt", self.attempt_id),
            ("task", self.task_id),
            ("run", self.run_id),
            ("asset", self.asset_id),
            ("question", self.question_id),
            ("answer", self.answer_id),
        ):
            if value:
                found.append((kind, value))
        if self.source_id and self.external_id:
            found.append(("event", f"{self.source_id}:{self.external_id}"))
        if self.block_id and self.commit_id:
            found.append(("block", f"{self.block_id}@{self.commit_id}"))
        return tuple(found)

    def is_isolated(self) -> bool:
        return len(self.nodes()) < 2


class _UnionFind:
    def __init__(self) -> None:
        self._parent: dict[tuple[str, str], tuple[str, str]] = {}

    def find(self, node: tuple[str, str]) -> tuple[str, str]:
        self._parent.setdefault(node, node)
        root = node
        while self._parent[root] != root:
            root = self._parent[root]
        while self._parent[node] != root:  # path compression
            parent = self._parent[node]
            self._parent[node] = root
            node = parent
        return root

    def union(self, left: tuple[str, str], right: tuple[str, str]) -> None:
        left_root, right_root = self.find(left), self.find(right)
        if left_root != right_root:
            self._parent[right_root] = left_root


@dataclass
class IdentityCluster:
    """All identities that one or more links prove are the same work."""

    members: dict[str, list[str]] = field(default_factory=dict)
    link_ids: list[int] = field(default_factory=list)
    acceptance: list[dict[str, Any]] = field(default_factory=list)
    dispatched_by: list[str] = field(default_factory=list)
    scope: list[str] = field(default_factory=list)
    first_seen: float | None = None
    #: ``kind -> reason`` for every family this cluster has no record of.
    #: "任务缺关联键" is reported here; it is never filled by a title match.
    unmatched: dict[str, str] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "members": {kind: list(values) for kind, values in self.members.items()},
            "acceptance": list(self.acceptance),
            "dispatched_by": list(self.dispatched_by),
            "scope": list(self.scope),
            "first_seen": self.first_seen,
            "unmatched": dict(self.unmatched),
        }


def cluster_links(links: Iterable[Mapping[str, Any] | IdentityLink]) -> list[IdentityCluster]:
    """Group normalised links into connected identities (exact keys only).

    ``links`` may be :class:`IdentityLink` objects or mappings; a mapping must
    already carry a ``link_id`` (the persistence layer's row id), which is
    copied into ``IdentityCluster.link_ids`` so a caller can fetch provenance.
    """

    prepared: list[tuple[int, IdentityLink]] = []
    for index, raw in enumerate(links):
        if isinstance(raw, IdentityLink):
            link_id = index
            link = raw.normalised()
        else:
            link_id = int(raw.get("link_id") or index)
            link = _link_from_mapping(raw).normalised()
        prepared.append((link_id, link))

    uf = _UnionFind()
    for _, link in prepared:
        nodes = link.nodes()
        for node in nodes:
            uf.find(node)
        for left, right in zip(nodes, nodes[1:]):
            uf.union(left, right)

    buckets: dict[tuple[str, str], list[tuple[int, IdentityLink]]] = {}
    for link_id, link in prepared:
        nodes = link.nodes()
        root = uf.find(nodes[0]) if nodes else ("orphan", link.raw_ref or str(link_id))
        buckets.setdefault(root, []).append((link_id, link))

    clusters: list[IdentityCluster] = []
    for _, members in buckets.items():
        clusters.append(_build_cluster(members))
    clusters.sort(key=lambda cluster: _cluster_sort_key(cluster))
    return clusters


_LINK_FIELDS = (
    "ticket_id",
    "attempt_id",
    "task_id",
    "run_id",
    "block_id",
    "commit_id",
    "asset_id",
    "source_id",
    "external_id",
    "question_id",
    "answer_id",
    "executor_handle",
    "bridge_id",
    "dispatched_by",
    "scope",
    "observed_at",
    "acceptance",
    "raw_ref",
    "match",
    "unmatched_reason",
)


def _link_from_mapping(raw: Mapping[str, Any]) -> IdentityLink:
    """Build a link from a storage row, ignoring storage-only columns."""

    values = {key: raw[key] for key in _LINK_FIELDS if key in raw}
    return IdentityLink(
        source_system=str(raw.get("source_system", "")),
        relation=str(raw.get("relation", "")),
        **values,
    )


def _cluster_sort_key(cluster: IdentityCluster) -> tuple:
    tickets = cluster.members.get("ticket") or [""]
    return (tickets[0], cluster.first_seen or 0.0)


def _build_cluster(members: list[tuple[int, IdentityLink]]) -> IdentityCluster:
    clusters = IdentityCluster()
    seen: dict[str, set[str]] = {kind: set() for kind in KINDS}
    for link_id, link in members:
        clusters.link_ids.append(link_id)
        for kind, value in link.nodes():
            seen.setdefault(kind, set()).add(value)
        if link.acceptance:
            clusters.acceptance.append(
                {
                    "source_system": link.source_system,
                    "relation": link.relation,
                    "observed_at": link.observed_at,
                    "data": dict(link.acceptance),
                }
            )
        if link.dispatched_by and link.dispatched_by not in clusters.dispatched_by:
            clusters.dispatched_by.append(link.dispatched_by)
        if link.scope and link.scope not in clusters.scope:
            clusters.scope.append(link.scope)
        if link.observed_at is not None and link.observed_at > 0:
            if clusters.first_seen is None or link.observed_at < clusters.first_seen:
                clusters.first_seen = link.observed_at

    clusters.members = {
        kind: sorted(values) for kind, values in seen.items() if values
    }
    for kind in KINDS:
        if kind not in clusters.members:
            clusters.unmatched[kind] = f"未匹配（没有任何记录提供 {kind} 关联键）"
    for _, link in members:
        if link.match == UNMATCHED:
            label = link.unmatched_reason or "关联键无法解释"
            clusters.unmatched[link.relation] = f"未匹配（{label}）"
    return clusters
