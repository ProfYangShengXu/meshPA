"""The pass loop: one pass, then the next, never two at once.

Ordering is chosen for crash safety, not for the numbers in the design
document.  The ledger commit (cursor + triggers + tickets + decisions) happens
*before* anything is handed to an executor, so a crash can at worst replay an
event; it can never dispatch work the ledger does not know about.  Dispatching
again after such a crash is safe because the executor receives a stable
``dispatch_key`` (the bridge deduplicates on it).

The eight steps below mirror section 7.1 of the architecture document, with
steps 5 and 8 collapsed into "commit before dispatch" + "commit then publish".
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import socket
import time
from dataclasses import dataclass
from typing import Any, Mapping

from ..core import identity
from ..core.identity_map import make_attempt_id
from ..core.abstractions import (
    Authorizer,
    CallerIdentity,
    CallerMixup,
    ContextItem,
    ContextMixup,
    ContextPack,
    ContextScope,
    ExecutedEffect,
    EntranceId,
    HostId,
    Observation,
    OutcomeLedger,
    OutcomeMixup,
    TaskScope,
    WorkflowMixup,
    WorkflowRun,
    WorkflowSpec,
    bind_caller,
    checkpoints_for_rebuild,
)
from ..adapters import host_stats
from ..adapters.skill_releases import (
    SkillReleaseError,
    resolve_release,
)
from ..adapters.trace_store import locate_transcript
from ..core.admit import admit
from ..core.graph import GraphError, graph_for_ticket, plan_dispatch
from ..core.heartbeat import Liveness, progress_overdue, progress_stalled
from ..core.lease import (
    DEFAULT_LEASE_TTL_S,
    LoopLease,
    acquire_lease,
    heartbeat_lease,
    release_lease,
)
from ..core.notify import should_notify
from ..core.profiles import ProfileError
from ..core.panel import attention_view
from ..core.types import AttentionView
from ..core.rebuild import Attempt, Snapshot as RebuildSnapshot, rebuild
from ..core.slot import SlotBoard
from ..core.stage import stage_of
from ..core.ticket import Mandate, Ticket, covers_path
from ..core.usage import DEFAULT_PRICE_BOOK, UsageError, settle_final_usage
from ..core.types import (
    DECISION_CANDIDATE,
    DECISION_REJECT,
    PERSON,
    REPORT_BLOCKED,
    REPORT_FAILED,
    REPORT_OUT_OF_SCOPE,
    REPORT_READY,
    Cursor,
    Decision,
    Message,
    Record,
    Report,
    Stage,
    Trigger,
    WorkRef,
)
from .notify import ledger_evidence_for


@dataclass
class PassStats:
    fetched: int = 0
    duplicate_triggers: int = 0
    rejected: int = 0
    candidates: int = 0
    admitted: int = 0
    tickets_created: int = 0
    dispatched: int = 0
    reports: int = 0
    handbacks: int = 0
    waited: int = 0
    notified: int = 0
    usage: int = 0
    errors: int = 0

    @property
    def quiet(self) -> bool:
        return not (
            self.tickets_created
            or self.dispatched
            or self.reports
            or self.rejected
            or self.handbacks
            or self.usage
            or self.errors
        )


def _describe(exc: BaseException) -> str:
    text = str(exc)
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__


def _canon(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True)


#: Fields the loop refreshes on every poll without anything having happened.
#: Persisting them made one unchanged ticket a ~100 KB ``batch`` row every
#: three seconds (the ledger reached 8 GB this way), so change detection
#: ignores them: they are read-side bookkeeping, not ledger facts.
_VOLATILE_TICKET_FIELDS = {
    "last_report": ("at",),
    "liveness": ("last_contact_at", "last_beat_at"),
}


def _stable_ticket(payload: Mapping[str, Any]) -> dict[str, Any]:
    """The part of a ticket snapshot worth a ledger write."""

    stable = dict(payload)
    for name, fields in _VOLATILE_TICKET_FIELDS.items():
        value = payload.get(name)
        if isinstance(value, dict):
            stable[name] = {k: v for k, v in value.items() if k not in fields}
    return stable


#: Blocked reason for a ticket that needs a lease but whose executor cannot
#: carry the binding.  Named once so the dispatch check and the tests agree on
#: the exact word.
BRIDGE_CANNOT_CARRY_BINDING = "bridge_cannot_carry_binding"

#: Two consecutive host samples strictly above this percentage trigger one
#: edge-triggered ``host_pressure`` ledger record (no QQ/outbox coupling).
HOST_PRESSURE_PCT = 90.0


def _supports_binding(executor: Any) -> bool:
    """True only when the adapter *declares* it can carry the binding.

    A missing attribute (an older bridge/adapter that predates the
    declaration) counts as "cannot", never as "probably fine": dispatching
    anonymously and finding out from an empty receipt is the probe-style
    go-live this gate exists to forbid.
    """

    return getattr(executor, "supports_binding", False) is True


#: A whole message that only picks one of the short numbers listed when two
#: questions wait in the same thread.  Deliberately anchored: prose such as
#: "用 2 个 worker" still answers with words, not with a choice.
_ANSWER_CHOICE = re.compile(
    r"(?:(?:选(?:择)?|回复|答|第)\s*)?"
    r"[#＃]?\s*([1-9]\d{0,2})\s*(?:个|号)?"
)


def trigger_fingerprint(trigger: Trigger) -> str:
    """Content-derived identity of one event.

    ``trigger_key`` answers *which* event a redelivery is about; this answers
    *what it said*.  Without the second half, an event re-sent under the same
    ``(source_id, external_id)`` with an edited body is treated as the old
    request and the edit is lost — the idempotency-key-with-a-different-payload
    case that has to be refused, not silently swallowed.  Canonical JSON with
    sorted keys makes the value stable across processes and restarts.

    ``created_at`` is deliberately absent: it is the time the event was *read*,
    not something it said.  A source that stamps it at read time (the GitHub
    source does) would otherwise turn every re-fetch of an unchanged issue into
    a "different payload" conflict.
    """

    work = trigger.work
    material = {
        "source_id": trigger.source_id,
        "external_id": trigger.external_id,
        "actor": trigger.actor,
        "actor_kind": trigger.actor_kind,
        "text": trigger.text,
        "thread": trigger.thread,
        "workspace": work.workspace,
        "branch": work.branch,
        "scope_paths": list(work.scope_paths),
        "summary": work.summary,
        "needs": list(work.needs),
        "executor": work.executor,
        "mentions_agent": trigger.mentions_agent,
    }
    return hashlib.sha256(_canon(material).encode("utf-8")).hexdigest()


def replay_tickets(store: Any) -> dict[str, Ticket]:
    """Rebuild the tickets from the ledger alone.

    Kept as the small public surface tests and callers already use; the state
    function itself lives in :mod:`xys_superagent.core.rebuild`, so a restart
    reconstructs attempts, dispatch intents, held workspaces and cancellations
    in the same pass instead of only the ticket snapshots.
    """

    return rebuild(store.since(None)).tickets


class Loop:
    def __init__(self, app: Any, *, lease_owner: str | None = None) -> None:
        self.app = app
        self.store = app.store
        self.tickets: dict[str, Ticket] = {}
        self.cursors: dict[str, Cursor | None] = {}
        #: Everything below is a projection of the ledger, rebuilt by
        #: ``core.rebuild`` at startup and then maintained by the loop.
        self.attempts: dict[str, Attempt] = {}
        self.pending_dispatch: tuple[str, ...] = ()
        self.held_resources: dict[str, str] = {}
        self.cancelled_keys: frozenset[str] = frozenset()
        #: Ticket keys/ids a person explicitly stopped.  Unlike cancellation
        #: this is not reconstructed as a ticket state by core.rebuild, so the
        #: loop keeps the audit fact here from the same ledger pass.
        self.stopped_keys: frozenset[str] = frozenset()
        self._saved: dict[str, str] = {}
        #: The last stage this loop settled and persisted, per ticket.  A stage
        #: change against this map is what earns a notification; the outbox's
        #: own key still guards against a duplicate across restarts.
        self._stage_seen: dict[str, Stage] = {}
        #: Keep a persistent failure from writing one ledger row per pass; the
        #: same error is recorded once and cleared when a pass succeeds.
        self._last_notify_error: str | None = None
        self._notify_failed: set[str] = set()
        #: Host telemetry state.  Sampling is throttled to
        #: ``[metrics].sample_interval_s`` and its storage/alert failures are
        #: swallowed so telemetry can never break an orchestration pass.
        self._host_last_sample_at: float | None = None
        self._host_pressure_streak: dict[str, int] = {}
        self._host_pressure_active: set[str] = set()
        self._host_pressure_started: dict[str, float] = {}
        #: §17.4 pair 5: per-ticket observation/effect/acceptance records.  A
        #: replayed report is idempotent here, so a retry does not re-collect
        #: the same fact.
        self._outcomes: dict[str, OutcomeLedger] = {}
        #: ticket id -> the holder it is queued behind, so a slot wait is
        #: recorded once per episode instead of once per pass.
        self._slot_busy: dict[str, str] = {}
        #: §19 live session leases for this process: ticket id -> (claim key,
        #: lease).  They are process-local on purpose: a restart is a new
        #: generation, so an old binding is not resurrected.
        self._leases: dict[str, tuple[str, Any]] = {}
        #: Single-writer lease.  Default on; ``[app] single_writer = false``
        #: (or ``lease_owner`` for a same-process test double) disables the
        #: refusal without touching the rest of the loop.
        config = getattr(app, "config", None) or {}
        app_cfg = config.get("app", {}) if isinstance(config, Mapping) else {}
        self._single_writer = bool(
            app_cfg.get("single_writer", True)
            if isinstance(app_cfg, Mapping)
            else True
        )
        self._lease_ttl_s = (
            float(app_cfg.get("lease_ttl_s", DEFAULT_LEASE_TTL_S))
            if isinstance(app_cfg, Mapping)
            else DEFAULT_LEASE_TTL_S
        )
        self._lease_owner = lease_owner or f"{socket.gethostname()}:{os.getpid()}"
        self._writer_lease: LoopLease | None = None
        self.recover()
        self._acquire_writer_lease(self.app.clock())

    # -- recovery ----------------------------------------------------------

    def recover(self) -> None:
        # One pure pass over the ledger: tickets, attempts, pending dispatch
        # intents, held workspaces and cancellations all come from the same
        # events, so none of them can be forgotten on one restart path only.
        events = self.store.since(None)
        snapshot: RebuildSnapshot = rebuild(events)
        self.tickets = dict(snapshot.tickets)
        self.stopped_keys = frozenset(self._stopped_keys_from_events(events))
        self.attempts = dict(snapshot.attempts)
        # A rebuild may take task checkpoints only.  The pending-dispatch
        # intents are exactly those checkpoints; a cursor or a transient
        # session note is not one and must not resurrect work after a restart.
        self.pending_dispatch = self._pending_from_checkpoints(snapshot)
        self.held_resources = dict(snapshot.held_resources)
        self.cancelled_keys = snapshot.cancelled_keys
        now = self.app.clock()
        for name, source in self.app.sources.items():
            source_id = self.app.source_ids.get(name, getattr(source, "source_id", name))
            found = self.store.find(f"cursor:{source_id}")
            if found is not None:
                self.cursors[source_id] = found.payload.get("value")
        for ticket in self.tickets.values():
            # The three clocks are persisted with the ticket, so a restart
            # resumes the same windows.  The old single ``heartbeat_at`` is
            # migrated to ``last_progress_at`` by ``Ticket.from_dict``; a
            # ticket that never showed progress starts its window now instead
            # of being declared stalled on the first pass after a restart.
            if ticket.last_progress_at is None and ticket.created_at:
                ticket.liveness = ticket.liveness.progressed(
                    min(ticket.created_at, now)
                )
            self._saved[ticket.id] = _canon(_stable_ticket(ticket.to_dict()))
            # A pushed stage is re-evaluated once after a restart: the outbox
            # key, not this map, is the "already announced" record.  That
            # closes the crash window between the stage commit and the packet
            # write; a ticket that really was announced is deduped by the
            # outbox.  Quiet stages are seeded normally so they stay silent.
            if not should_notify(ticket.stage):
                self._stage_seen[ticket.id] = ticket.stage

    @staticmethod
    def _pending_from_checkpoints(snapshot: RebuildSnapshot) -> tuple[str, ...]:
        """Only task checkpoints survive a rebuild (§17.4 pair 3).

        The pack deliberately holds one transient item as well; it is dropped
        by :func:`checkpoints_for_rebuild`, which is the behaviour being
        exercised rather than a re-implementation of "filter by kind".
        """

        pack = ContextPack()
        for ticket_id in snapshot.pending_dispatch:
            try:
                pack.add(
                    ContextItem(
                        ContextScope.TASK_CHECKPOINT,
                        f"pending:{ticket_id}",
                        ticket_id,
                        source="ledger",
                    )
                )
            except ContextMixup as exc:  # pragma: no cover - duplicate ids only
                raise ContextMixup(f"rebuild checkpoint for {ticket_id}: {exc}") from exc
        pack.add(
            ContextItem(
                ContextScope.TRANSIENT_SESSION,
                "cursor-projection",
                "not inherited",
                source="runtime",
            )
        )
        rebuilt = checkpoints_for_rebuild(pack)
        return tuple(item.value for item in rebuilt.items)

    # -- single-writer lease --------------------------------------------------

    def _acquire_writer_lease(self, now: float) -> None:
        """Claim the loop lease; a fresh lease held elsewhere raises.

        A same-owner lease (hostname:pid, including a restart in the same
        process) is refreshed rather than refused.  A different owner with a
        fresh heartbeat is refused loudly so a second loop never runs silently.
        """

        if not self._single_writer:
            return
        lease, action = acquire_lease(
            self.store, self._lease_owner, now, ttl_s=self._lease_ttl_s
        )
        if action == "disabled":
            return
        self._writer_lease = lease
        if action in ("acquired", "taken_over"):
            self._record(
                "loop_lease",
                f"loop_lease:{action}:{lease.owner}:{int(now * 1000)}",
                {
                    "owner": lease.owner,
                    "action": action,
                    "acquired_at": lease.acquired_at,
                    "heartbeat_at": lease.heartbeat_at,
                    "ttl_s": self._lease_ttl_s,
                    "at": now,
                },
            )

    def _refresh_writer_lease(self, now: float) -> None:
        """Refresh the lease heartbeat once per pass."""

        if not self._single_writer or self._writer_lease is None:
            return
        self._writer_lease = heartbeat_lease(
            self.store, self._lease_owner, now, ttl_s=self._lease_ttl_s
        )

    def release_writer_lease(self, now: float | None = None) -> bool:
        """Release the lease on a normal exit (idempotent).

        A crash leaves the heartbeat to expire and a later loop takes over;
        a graceful exit removes the lease immediately.
        """

        if self._writer_lease is None:
            return False
        at = self.app.clock() if now is None else float(now)
        released = release_lease(self.store, self._lease_owner)
        self._writer_lease = None
        if released:
            self._record(
                "loop_lease_released",
                f"loop_lease_released:{self._lease_owner}:{int(at * 1000)}",
                {"owner": self._lease_owner, "at": at},
            )
        return released

    # -- one pass ------------------------------------------------------------

    def pass_once(self) -> PassStats:
        now = self.app.clock()
        self._refresh_writer_lease(now)
        stats = PassStats()

        # 1. take one batch from every source, keeping each cursor
        incoming: list[tuple[str, list[Trigger], Cursor]] = []
        for name in sorted(self.app.sources):
            source = self.app.sources[name]
            source_id = self.app.source_ids.get(name, name)
            try:
                triggers, new_cursor = source.next_batch(self.cursors.get(source_id))
            except Exception as exc:  # noqa: BLE001 - one source must not stop the rest
                self._record(
                    "source_error",
                    f"source_error:{source_id}:{now}",
                    {"source_id": source_id, "error": _describe(exc), "at": now},
                )
                stats.errors += 1
                continue
            for message in getattr(source, "errors", ()) or ():
                self._record(
                    "source_event_error",
                    f"source_event_error:{source_id}:{now}",
                    {"source_id": source_id, "error": str(message), "at": now},
                )
                stats.errors += 1
            stats.fetched += len(triggers)
            incoming.append((source_id, triggers, new_cursor))

        # 2. identity and deduplication, 3. admission, 4. tickets
        seen: dict[str, Trigger] = {}
        trigger_rows: list[dict[str, Any]] = []
        ticket_rows: list[dict[str, Any]] = []
        rejection_rows: list[dict[str, Any]] = []
        decision_rows: list[dict[str, Any]] = []
        rejected: list[tuple[Trigger, Decision]] = []
        resume_records: list[tuple[str, str, dict[str, Any]]] = []

        for source_id, triggers, _ in incoming:
            for trigger in triggers:
                try:
                    key = identity.trigger_key(trigger.source_id, trigger.external_id)
                except (TypeError, ValueError) as exc:
                    self._record(
                        "trigger_error",
                        f"trigger_error:{source_id}:{trigger.external_id}:{now}",
                        {"error": _describe(exc), "at": now},
                    )
                    stats.errors += 1
                    continue

                prior = seen.get(key)
                if prior is not None:
                    stats.duplicate_triggers += 1
                    if trigger_fingerprint(prior) != trigger_fingerprint(trigger):
                        # The same key twice inside one batch, with different
                        # bodies: the store lookup below would never see it, so
                        # check the conflict here or the second body is lost.
                        rejection_rows.append(
                            self._rejection_row(
                                trigger,
                                "duplicate_key_different_payload",
                                now,
                                where=(
                                    f"source={trigger.source_id} "
                                    f"thread={trigger.thread or '-'} "
                                    f"actor={trigger.actor}"
                                ),
                            )
                        )
                        stats.rejected += 1
                    continue
                seen[key] = trigger

                # Idempotency comes first: a redelivery of an event that
                # already produced a ticket must not be mistaken for a new
                # message in the thread.
                existing = self.store.find(key)
                if existing is not None:
                    stats.duplicate_triggers += 1
                    if existing.kind == "trigger" and not self._same_trigger(
                        existing.payload, trigger
                    ):
                        rejection_rows.append(
                            self._rejection_row(
                                trigger,
                                "duplicate_key_different_payload",
                                now,
                                where=(
                                    f"source={trigger.source_id} "
                                    f"thread={trigger.thread or '-'} "
                                    f"actor={trigger.actor}"
                                ),
                            )
                        )
                        stats.rejected += 1
                    continue

                # A message in a ticket's thread is context, not a new request:
                # it may answer a question, it may never widen a mandate.  A
                # person's message with no active ticket resumes the most
                # recent normally-ended ticket under its original Mandate.
                thread_tickets = self._tickets_by_thread(trigger.thread)
                if thread_tickets:
                    ticket_id, refusal = self._thread_message(
                        thread_tickets,
                        trigger,
                        key,
                        now,
                        stats,
                        resume_records,
                        ticket_rows,
                    )
                    row = self._trigger_row(trigger, key)
                    row["ticket_id"] = ticket_id
                    trigger_rows.append(row)
                    if refusal:
                        where = (
                            f"source={trigger.source_id} "
                            f"thread={trigger.thread or '-'} "
                            f"actor={trigger.actor}"
                        )
                        decision = Decision(DECISION_REJECT, refusal, where)
                        decision_rows.append(
                            {
                                "key": key,
                                "kind": DECISION_REJECT,
                                "reason": refusal,
                                "where": where,
                                "missing": [],
                                "thread": trigger.thread,
                            }
                        )
                        rejection_rows.append(
                            self._rejection_row(trigger, refusal, now, where)
                        )
                        rejected.append((trigger, decision))
                    continue

                decision = admit(
                    trigger,
                    self.app.policy,
                    getattr(self.app, "capabilities", None),
                )
                decision_rows.append(
                    {
                        "key": key,
                        "kind": decision.kind,
                        "reason": decision.reason,
                        "where": decision.where,
                        "missing": list(decision.missing),
                        "thread": trigger.thread,
                    }
                )
                row = self._trigger_row(trigger, key)
                if decision.kind == DECISION_REJECT:
                    stats.rejected += 1
                    rejection_rows.append(
                        self._rejection_row(
                            trigger,
                            decision.reason,
                            now,
                            decision.where,
                            decision.missing,
                        )
                    )
                    rejected.append((trigger, decision))
                    trigger_rows.append(row)
                elif decision.kind == DECISION_CANDIDATE:
                    stats.candidates += 1
                    trigger_rows.append(row)
                else:
                    try:
                        caller = self._bind_caller(trigger)
                    except CallerMixup as exc:
                        # The display entrance and the authorizing subject are
                        # different roles.  A request whose four roles cannot
                        # be kept apart is refused here, before a ticket exists.
                        reason = f"caller_mixup:{exc}"
                        stats.rejected += 1
                        rejection_rows.append(
                            self._rejection_row(trigger, reason, now)
                        )
                        rejected.append(
                            (trigger, Decision(DECISION_REJECT, reason, ""))
                        )
                        trigger_rows.append(row)
                        continue
                    stats.admitted += 1
                    row["caller"] = caller.to_dict()
                    ticket = self._make_ticket(key, trigger, now)
                    self.tickets[ticket.id] = ticket
                    self._assert_single_active_thread(ticket.thread)
                    ticket_rows.append(ticket.to_dict())
                    stats.tickets_created += 1
                    row["ticket_id"] = ticket.id
                    trigger_rows.append(row)

        # 5. one transaction: new cursor + everything it produced
        cursor_map: dict[str, Any] = {
            source_id: new_cursor for source_id, _, new_cursor in incoming
        }
        if trigger_rows or rejection_rows or cursor_map:
            self.store.append(
                Record(
                    key=f"pass:{int(now * 1000)}",
                    kind="pass",
                    payload={
                        "cursor": cursor_map,
                        "triggers": trigger_rows,
                        "tickets": ticket_rows,
                        "rejections": rejection_rows,
                        "decisions": decision_rows,
                        "at": now,
                    },
                )
            )
            self.cursors.update(cursor_map)

        # A resume record follows the same committed state it describes, but
        # still lands before dispatch/settlement so a crash can rebuild it.
        for kind, record_key, payload in resume_records:
            self._record(kind, record_key, payload)

        # 6. a refusal always goes back to where the request came from
        for trigger, decision in rejected:
            note = f"xys_superagent refused this request: {decision.reason} ({decision.where})"
            self._reply(trigger, note, now, stats)

        # 7. hand off work that can start, then collect reports
        self._dispatch(now, stats)
        self._collect(now, stats)

        # 8. settle stages, persist one snapshot, publish
        self._settle(now, stats)
        # 9. throttled host telemetry: separate SQLite, never the ledger;
        #    any failure here is swallowed so it cannot interrupt the pass.
        self._sample_host(now)
        return stats

    # -- steps ---------------------------------------------------------------

    def _dispatch(self, now: float, stats: PassStats) -> None:
        board = SlotBoard.from_tickets(self.tickets.values())
        # FIFO, not a lottery.  Every ticket admitted in the same pass carries
        # the *same* ``created_at`` (one pass, one clock), so a tie-break on
        # ``id`` -- a sha256 fragment -- was the real scheduler: the arbitrary
        # hash decided who got the single workspace slot.  That is how a29d /
        # a29e kept taking turns while a29b / a29c (older, same batch) never
        # started.  The sort is stable and ``self.tickets`` is in admission
        # order (trigger order within a pass, ledger order after a rebuild), so
        # ties fall back to "first admitted, first dispatched".
        ordered = sorted(self.tickets.values(), key=lambda t: t.created_at)
        for ticket in ordered:
            if ticket.done or self._is_cancelled(ticket):
                continue
            # A persisted assignment is an attempt the executor already
            # received.  Never turn a stale queued snapshot into a second
            # hand_off; a failed delivery is the only retry path.
            if ticket.assignment and not ticket.undelivered:
                continue
            # Idempotent block: a ticket already parked on
            # ``bridge_cannot_carry_binding`` stays parked while the executor
            # still cannot carry a binding.  It must not re-acquire the slot,
            # mint a fresh lease, or write a second block row on every pass.
            if (
                ticket.blocked_reason == BRIDGE_CANNOT_CARRY_BINDING
                and not _supports_binding(self.app.executor)
            ):
                self._refresh_stage(
                    ticket, Stage.BLOCKED, now, "bridge_cannot_carry_binding"
                )
                continue
            retrying = ticket.undelivered and now >= ticket.retry_at
            if ticket.undelivered and not retrying:
                continue
            need_stage = Stage.QUEUED if not ticket.undelivered else Stage.UNDELIVERED
            self._refresh_stage(ticket, stage_of(ticket.snapshot()), now, "dispatch")
            if ticket.stage != need_stage:
                continue
            # The graph gate.  A ticket that predates the graph maps to one
            # node named ``main``; ``plan_dispatch`` validates before it
            # returns any node id, so a malformed graph (a cycle, an unknown
            # dependency, a missing output reference) can never reach
            # ``hand_off``.  Section 13.1 keeps this a single-writer loop:
            # ready is a pure answer, not a second scheduler thread.
            graph = graph_for_ticket(ticket)
            try:
                ready = plan_dispatch(graph, {})
                # §17.4 pair 2: the definition is pinned as an immutable
                # WorkflowSpec; dispatch starts an attempt on a run, it never
                # rewrites the graph.
                spec = WorkflowSpec.from_graph(graph)
            except (GraphError, WorkflowMixup) as exc:
                ticket.blocked_reason = f"invalid graph: {exc}"
                self._refresh_stage(ticket, Stage.BLOCKED, now, "graph_invalid")
                problems = list(getattr(exc, "problems", ())) or [str(exc)]
                self._record(
                    "graph_invalid",
                    f"graph_invalid:{ticket.id}:{now}",
                    {
                        "ticket_id": ticket.id,
                        "problems": problems,
                        "at": now,
                    },
                )
                stats.errors += 1
                continue
            # §17.4 pair 2: the graph is the definition; keep one immutable
            # ledger record per (workflow_id, revision) so later multi-node
            # workflows have a single source of truth for their node table.
            spec_key = f"workflow_spec:{spec.workflow_id}:r{spec.revision}"
            if self.store.find(spec_key) is None:
                self._record(
                    "workflow_spec",
                    spec_key,
                    {
                        "workflow_id": spec.workflow_id,
                        "revision": spec.revision,
                        "spec_digest": spec.spec_digest,
                        "ticket_id": ticket.id,
                        "nodes": [
                            {
                                "node_id": node.node_id,
                                "executor": node.executor,
                                "depends_on": list(node.depends_on),
                                "inputs": list(node.inputs),
                                "outputs": list(node.outputs),
                                "resources": [
                                    [resource, mode]
                                    for resource, mode in node.resources
                                ],
                                "max_attempts": int(node.max_attempts),
                            }
                            for node in graph.nodes
                        ],
                        "at": now,
                    },
                )
            if "main" not in ready:
                continue
            if not ticket.may_start_round():
                ticket.blocked_reason = (
                    f"max_rounds {ticket.mandate.max_rounds} reached; "
                    "stopping instead of retrying forever"
                )
                self._refresh_stage(ticket, Stage.BLOCKED, now, "rounds_exhausted")
                self._record(
                    "rounds_exhausted",
                    f"rounds:{ticket.id}:{now}",
                    {"ticket_id": ticket.id, "at": now},
                )
                stats.errors += 1
                continue
            refusal = self._capability_refusal(ticket)
            if refusal:
                ticket.blocked_reason = refusal
                self._refresh_stage(ticket, Stage.BLOCKED, now, "capability_refused")
                self._record(
                    "capability_refused",
                    f"capability_refused:{ticket.id}:{now}",
                    {
                        "ticket_id": ticket.id,
                        "needs": list(ticket.needs),
                        "reason": refusal,
                        "at": now,
                    },
                )
                stats.errors += 1
                continue
            claim_key = f"{ticket.id}:r{ticket.rounds + 1}"
            if not board.try_acquire(
                ticket.workspace, ticket.id, claim_id=claim_key
            ):
                # Waiting behind another writer of the same workspace is the
                # design; waiting *silently* is what made this look like
                # "nothing happened" (no rejection, no row, no queue).  One
                # ``slot_busy`` row per (ticket, holder) episode makes the wait
                # auditable without writing a row on every pass.
                holder = board.holder(ticket.workspace) or ""
                if self._slot_busy.get(ticket.id) != holder:
                    self._slot_busy[ticket.id] = holder
                    self._record(
                        "slot_busy",
                        f"slot_busy:{ticket.id}:{holder}:{now}",
                        {
                            "ticket_id": ticket.id,
                            "workspace": ticket.workspace,
                            "holder": holder,
                            "at": now,
                        },
                    )
                continue
            run = WorkflowRun(
                run_id=claim_key, spec=spec, started_at=now, ticket_id=ticket.id
            )
            attempt = run.start_attempt("main", assignment=claim_key, at=now)
            work = WorkRef(
                workspace=ticket.workspace,
                scope_paths=ticket.mandate.scope_paths,
                summary=self._round_summary(ticket),
                dispatch_key=claim_key,
                profile=ticket.profile,
                agent=ticket.agent,
                ticket_id=ticket.id,
            )
            lease = None
            runtime = getattr(self.app, "profile_runtime", None)
            if runtime is not None:
                try:
                    lease = runtime.lease_for(
                        session_binding_id=claim_key,
                        profile_id=ticket.profile,
                        agent_id=ticket.agent,
                        caller=self._host_name(),
                        node_id="main",
                        native_session_id="",
                    )
                except ProfileError as exc:
                    board.release(ticket.id)
                    ticket.blocked_reason = f"profile_refused:{exc.code}"
                    self._refresh_stage(
                        ticket, Stage.BLOCKED, now, "profile_refused"
                    )
                    self._record(
                        "profile_refused",
                        f"profile_refused:{ticket.id}:{now}",
                        {
                            "ticket_id": ticket.id,
                            "profile": ticket.profile,
                            "agent": ticket.agent,
                            "error": str(exc),
                            "at": now,
                        },
                    )
                    stats.errors += 1
                    continue
                self._leases[ticket.id] = (claim_key, lease)
                self._ensure_identity_entry(ticket, claim_key, lease, now)
            # A ticket with a lease needs the executor to receive its binding.
            # Checked here -- before any hand-off -- so an adapter that cannot
            # carry it (the contactor bridge, or an older bridge with no
            # ``supports_binding`` declaration at all) blocks the ticket instead
            # of running it anonymously.
            if lease is not None and not _supports_binding(self.app.executor):
                board.release(ticket.id)
                self._leases.pop(ticket.id, None)
                if runtime is not None:
                    runtime.release(claim_key)
                self._drop_identity_entry(claim_key)
                ticket.blocked_reason = BRIDGE_CANNOT_CARRY_BINDING
                self._refresh_stage(
                    ticket, Stage.BLOCKED, now, "bridge_cannot_carry_binding"
                )
                block_key = f"{BRIDGE_CANNOT_CARRY_BINDING}:{ticket.id}"
                if self.store.find(block_key) is None:
                    self._record(
                        BRIDGE_CANNOT_CARRY_BINDING,
                        block_key,
                        {
                            "ticket_id": ticket.id,
                            "run_id": claim_key,
                            "executor": type(self.app.executor).__name__,
                            "expected_binding_id": getattr(
                                getattr(lease, "binding", None), "binding_id", ""
                            ),
                            "reason": BRIDGE_CANNOT_CARRY_BINDING,
                            "at": now,
                        },
                    )
                stats.errors += 1
                continue
            # A ticket that was parked on the bridge gate and now gets a
            # capable executor is scheduled normally; the old refusal word is
            # not left on the ticket to masquerade as a live block.
            if ticket.blocked_reason == BRIDGE_CANNOT_CARRY_BINDING:
                ticket.blocked_reason = ""
            try:
                hand_off_session = getattr(self.app.executor, "hand_off_session", None)
                if lease is not None and callable(hand_off_session):
                    assignment = hand_off_session(ticket.mandate, work, lease)
                else:
                    assignment = self.app.executor.hand_off(ticket.mandate, work)
            except Exception as exc:  # noqa: BLE001 - recorded, never swallowed
                board.release(ticket.id)
                if lease is not None:
                    self._leases.pop(ticket.id, None)
                    runtime.release(claim_key)
                    self._drop_identity_entry(claim_key)
                ticket.mark_undelivered(now, self.app.retry_base_s)
                self._refresh_stage(ticket, Stage.UNDELIVERED, now, "dispatch_error")
                self._record(
                    "dispatch_error",
                    f"dispatch_error:{ticket.id}:{now}",
                    {
                        "ticket_id": ticket.id,
                        "workspace": ticket.workspace,
                        "error": _describe(exc),
                        "at": now,
                    },
                )
                stats.errors += 1
                continue
            # The receipt is what the *execution side* observed.  It is kept
            # apart from the lease expectation: when no receipt came back the
            # observed id stays empty -- never a copy of expected -- and
            # confirmed_at stays 0.  The loop only reads this dictionary.
            observed_raw = getattr(assignment, "receipt", None)
            observed = observed_raw if isinstance(observed_raw, dict) else {}
            observed_binding_id = observed.get("binding_id", "")
            if observed_binding_id is None:
                observed_binding_id = ""
            confirmed_at = now if observed else 0
            binding = getattr(lease, "binding", None) if lease is not None else None
            expected_binding_id = getattr(binding, "binding_id", "") if binding is not None else ""
            lease_generation = getattr(binding, "generation", 0) if binding is not None else 0
            lease_native_session_id = (
                getattr(binding, "native_session_id", "") if binding is not None else ""
            )
            profile = getattr(lease, "profile", None) if lease is not None else None
            profile_digest = getattr(profile, "digest", "") if profile is not None else ""
            if not profile_digest and binding is not None:
                profile_digest = getattr(binding, "profile_digest", "")
            catalog_digest = getattr(binding, "catalog_digest", "") if binding is not None else ""
            expires_at = getattr(binding, "expires_at", 0) if binding is not None else 0
            binding_fields = {
                "expected_binding_id": expected_binding_id,
                "observed_binding_id": observed_binding_id,
                "attempt_id": claim_key,
                "native_session_id": lease_native_session_id,
                "generation": lease_generation,
                "profile_digest": profile_digest,
                "catalog_digest": catalog_digest,
                "expires_at": expires_at,
                "confirmed_at": confirmed_at,
            }
            differences: dict[str, dict[str, Any]] = {}
            if lease is not None and binding is not None and observed:
                if (
                    observed_binding_id
                    and expected_binding_id
                    and observed_binding_id != expected_binding_id
                ):
                    differences["binding_id"] = {
                        "expected": expected_binding_id,
                        "observed": observed_binding_id,
                    }
                if "generation" in observed and observed.get("generation") != lease_generation:
                    differences["generation"] = {
                        "expected": lease_generation,
                        "observed": observed.get("generation"),
                    }
            if differences:
                # The expected lease value stays in the dispatch record; the
                # disagreement is written as its own auditable row instead of
                # silently replacing it.
                self._record(
                    "binding_mismatch",
                    f"binding_mismatch:{claim_key}",
                    {
                        "ticket_id": ticket.id,
                        "run_id": claim_key,
                        "attempt_id": claim_key,
                        "expected_binding_id": expected_binding_id,
                        "observed_binding_id": observed_binding_id,
                        "lease_generation": lease_generation,
                        "receipt_generation": observed.get("generation"),
                        "generation": lease_generation,
                        "differences": differences,
                        "at": now,
                    },
                )
            if lease is not None:
                self._record(
                    "session_bound",
                    f"session_bound:{claim_key}",
                    {
                        "ticket_id": ticket.id,
                        "run_id": claim_key,
                        **lease.to_dict(),
                        **binding_fields,
                        "at": now,
                    },
                )
            ticket.begin_round(assignment, now)
            pending: list[Record] = []
            change = self._stage_change(
                ticket, stage_of(ticket.snapshot()), now, "begin_round"
            )
            if change is not None:
                pending.append(change)
            attempt_key = f"workflow_attempt:{claim_key}:main"
            if self.store.find(attempt_key) is None:
                node = graph.node(attempt.node_id)
                executor_name = (
                    node.executor if node is not None and node.executor else ticket.executor
                )
                pending.append(
                    Record(
                        key=attempt_key,
                        kind="workflow_attempt",
                        payload={
                            "ticket_id": ticket.id,
                            "run_id": run.run_id,
                            "workflow_id": spec.workflow_id,
                            "spec_revision": spec.revision,
                            "spec_digest": spec.spec_digest,
                            "node_id": attempt.node_id,
                            "attempt_no": attempt.attempt_no,
                            "assignment": assignment,
                            "executor": executor_name,
                            "agent": ticket.agent,
                            **binding_fields,
                            "at": now,
                        },
                    )
                )
            self._append_many(pending)
            self._slot_busy.pop(ticket.id, None)
            stats.dispatched += 1

    def _refresh_stage(
        self, ticket: Ticket, stage: Stage, now: float, reason: str = ""
    ) -> None:
        """Move a ticket to ``stage`` and record the transition once.

        ``Ticket.refresh_stage`` keeps its own side effects (the wait clock);
        this wrapper adds the ledger fact.  A pass re-evaluates the same stage
        every time, so only a real ``from != to`` transition is written.
        """

        record = self._stage_change(ticket, stage, now, reason)
        if record is not None:
            self.store.append(record)

    def _stage_change(
        self, ticket: Ticket, stage: Stage, now: float, reason: str
    ) -> Record | None:
        previous = ticket.stage
        ticket.refresh_stage(stage, now)
        if previous == ticket.stage:
            return None
        return Record(
            key=(
                f"stage_changed:{ticket.id}:r{ticket.rounds}:"
                f"{previous.value}->{ticket.stage.value}"
            ),
            kind="stage_changed",
            payload={
                "ticket_id": ticket.id,
                "from": previous.value,
                "to": ticket.stage.value,
                "at": now,
                "round": ticket.rounds,
                "reason": reason,
            },
        )

    def _append_many(self, records: list[Record]) -> None:
        if not records:
            return
        append_many = getattr(self.store, "append_many", None)
        if callable(append_many):
            append_many(records)
            return
        for record in records:
            self.store.append(record)

    def _note_report(self, ticket: Ticket, report: Report, now: float) -> bool:
        """Fold one report and archive it when it is a new revision.

        ``Ticket.note_report`` only bumps ``report_seq`` when the report says
        something new.  A repeated probe is contact, not a new report, so it
        writes no ``report`` row.  Returns ``True`` when a row was written.
        """

        before = ticket.report_seq
        ticket.note_report(report, now)
        if ticket.report_seq == before:
            return False
        self._record_once(
            "report",
            f"report:{ticket.id}:r{ticket.rounds}:{ticket.report_seq}",
            {
                "ticket_id": ticket.id,
                "round": ticket.rounds,
                "report_seq": ticket.report_seq,
                "status": report.status,
                "raw_status": report.raw_status,
                "summary": report.summary,
                "requested_action": report.requested_action,
                "requested_path": report.requested_path,
                "segments_done": report.segments_done,
                "code": report.code,
                "retryable": report.retryable,
                "at": now,
            },
        )
        return True

    def _collect(self, now: float, stats: PassStats) -> None:
        for ticket in list(self.tickets.values()):
            if not ticket.assignment or ticket.done:
                continue
            snapshot = ticket.snapshot()
            if (
                snapshot.last_report_status == REPORT_READY
                and snapshot.assignment_done
                and not snapshot.background_running
                and snapshot.pending_question is None
            ):
                # The executor already finished this round and is waiting for
                # human review.  Polling it again fetches the full task row
                # (including artifacts) only to receive the same READY
                # report, so skip the probe until the ticket is resumed.
                continue
            try:
                delivery = self.app.executor.deliver(
                    ticket.assignment, Message(intent="probe")
                )
            except Exception as exc:  # noqa: BLE001 - recorded, and the contact counts as lost
                self._record(
                    "executor_error",
                    f"executor_error:{ticket.id}:{now}",
                    {
                        "ticket_id": ticket.id,
                        "assignment": ticket.assignment,
                        "error": _describe(exc),
                        "at": now,
                    },
                )
                stats.errors += 1
                # A probe that blew up is not contact.  Consecutive misses are
                # a bridge problem, not a stuck task (§4.4 rows 1 and 3).
                ticket.liveness = ticket.liveness.contact_failed()
                self._bridge_unreachable(ticket, now, exc)
                continue

            if not delivery.ok:
                ticket.liveness = ticket.liveness.contact_failed()
                self._bridge_unreachable(ticket, now, delivery.note)
                continue

            # The RPC came back: contact advances, and nothing else does.
            ticket.liveness = ticket.liveness.contacted(now)
            self._bridge_recovered(ticket, now)

            report = delivery.report
            if report is None:
                # The bridge answered and had nothing new to say.  This is
                # contact, not progress and not a worker beat.  The old code
                # advanced the heartbeat here, which let an executor that kept
                # replying "same, nothing" pass the stall check forever.
                continue

            stats.reports += 1
            # §17.4 pair 5: a successful script / a relayed report is an
            # observation, the delivery is an executed effect, and only the
            # ready+accepted pair produces acceptance evidence.  They stay in
            # three tables so a retried delivery cannot re-count a fact.
            self._record_outcome(ticket, report, now)
            # Usage settles at the point the model client's final report is
            # received, not when the ticket ends: a retry or a subtask may
            # never produce another report, and an unknown amount must still
            # be recorded as unknown (NULL), never as 0.
            self._record_usage(ticket, report, now, stats)
            if report.status == REPORT_OUT_OF_SCOPE:
                self._handback(ticket, report, now, stats)
                continue

            new_report = self._note_report(ticket, report, now)
            # One pointer per attempt: where the executor's process transcript
            # lives is a fact about the attempt, not a fact refreshed on every
            # probe (the key includes the round, never the clock).
            self._record_attempt_trace(ticket, now)
            # A one-shot executor's session ends with its final report: the
            # process is gone, so the identity entry has nobody to serve.  Drop
            # it now instead of waiting for TTL -- a code reader that keeps a
            # dead entry around will eventually pick up a stale profile.
            if report.status in (REPORT_READY, REPORT_FAILED):
                self._drop_identity_entry_for_ticket(ticket.id)
            if report.status == REPORT_READY:
                stats.waited += 1
            elif (
                report.status in (REPORT_BLOCKED, REPORT_FAILED) and new_report
            ):
                self._record_once(
                    "blocked_report",
                    f"blocked:{ticket.id}:r{ticket.rounds}:{ticket.report_seq}",
                    {
                        "ticket_id": ticket.id,
                        "status": report.status,
                        "summary": report.summary,
                        "code": report.code,
                        "retryable": report.retryable,
                        "at": now,
                    },
                )

    def _record_attempt_trace(self, ticket: Ticket, now: float) -> None:
        """Point the ledger at this attempt's process transcript, once.

        The report says what the executor found; it never says where the raw
        process stream (pi's JSONL) is kept.  ``locate_transcript`` reads the
        contactor store read-only and returns ``None`` on any failure; in that
        case no row is written (nothing is invented) and a later pass may try
        again.  A deterministic ``(ticket, round)`` key collapses repeated
        probes and replays onto one row.
        """

        try:
            attempt_id = make_attempt_id(ticket.id, ticket.rounds)
        except ValueError:
            return
        key = f"attempt_trace:{ticket.id}:r{ticket.rounds}"
        if self.store.find(key) is not None:
            return
        located = locate_transcript(
            getattr(self.app, "config", {}) or {}, ticket.assignment or ""
        )
        if not located:
            return
        self._record(
            "attempt_trace",
            key,
            {
                "ticket_id": ticket.id,
                "round": ticket.rounds,
                "attempt_id": attempt_id,
                "assignment": ticket.assignment,
                "agent": located.get("agent") or ticket.agent,
                "session_id": located.get("session_id", ""),
                "artifact_id": located.get("artifact_id", ""),
                "bytes": located.get("bytes", 0),
                "lines": located.get("lines", 0),
                "cwd": located.get("cwd", ""),
                "at": now,
            },
        )

    def _record_usage(
        self, ticket: Ticket, report: Report, now: float, stats: PassStats
    ) -> None:
        """Settle one final usage report; a streaming chunk is ignored.

        ``report.usage`` is the executor's relay of the model client's final
        usage.  ``settle_final_usage`` returns ``None`` for a non-final chunk,
        and the ledger's unique ``(provider, request_id)`` index makes a
        repeated final report cost exactly one row.
        """

        payload = report.usage
        if not payload:
            return
        attempt_id = None
        try:
            attempt_id = make_attempt_id(ticket.id, ticket.rounds)
        except ValueError:
            attempt_id = None
        try:
            usage = settle_final_usage(
                payload,
                price_book=getattr(self.app, "price_book", DEFAULT_PRICE_BOOK),
                ticket_id=ticket.id,
                attempt_id=attempt_id,
                now=now,
            )
        except UsageError as exc:
            self._record(
                "usage_error",
                f"usage_error:{ticket.id}:{now}",
                {
                    "ticket_id": ticket.id,
                    "assignment": ticket.assignment,
                    "error": _describe(exc),
                    "at": now,
                },
            )
            stats.errors += 1
            return
        if usage is None:
            return
        try:
            if self.store.record_usage(usage):
                stats.usage += 1
        except Exception as exc:  # noqa: BLE001 - scored and visible, never fatal
            self._record(
                "usage_error",
                f"usage_error:{ticket.id}:{now}",
                {
                    "ticket_id": ticket.id,
                    "assignment": ticket.assignment,
                    "error": _describe(exc),
                    "at": now,
                },
            )
            stats.errors += 1

    def _handback(self, ticket: Ticket, report: Report, now: float, stats: PassStats) -> None:
        """A request outside the mandate is returned, never turned into work."""

        previous = ticket.assignment
        if previous:
            try:
                self.app.executor.stop(previous, "out_of_scope")
            except Exception as exc:  # noqa: BLE001 - the handback itself still stands
                self._record(
                    "stop_error",
                    f"stop_error:{ticket.id}:{now}",
                    {"ticket_id": ticket.id, "error": _describe(exc), "at": now},
                )
                stats.errors += 1
        if ticket.id in self._leases:
            claim_key, lease = self._leases.pop(ticket.id)
            runtime = getattr(self.app, "profile_runtime", None)
            if runtime is not None:
                runtime.release(claim_key)
            self._record(
                "session_released",
                f"session_released:{ticket.id}:{now}",
                {
                    "ticket_id": ticket.id,
                    "run_id": claim_key,
                    "binding_id": lease.binding.binding_id,
                    "generation": lease.binding.generation,
                    "reason": "out_of_scope",
                    "at": now,
                },
            )
        ticket.note_handback(report)
        # A returned request is a state change, not a heartbeat: the work is
        # over, so progress is stamped once and the ticket then waits for a
        # person (and is exempt from the stall clock).
        ticket.liveness = ticket.liveness.progressed(now)
        stats.handbacks += 1
        self._record(
            "handback",
            f"handback:{ticket.id}:{now}",
            {
                "ticket_id": ticket.id,
                "requested_action": report.requested_action,
                "requested_path": report.requested_path,
                "reason": report.summary,
                "at": now,
            },
        )
        synthetic = Trigger(
            source_id=ticket.source_id,
            external_id=ticket.external_id,
            actor="",
            actor_kind="person",
            text=ticket.work_summary,
            work=WorkRef(workspace=ticket.workspace),
            thread=ticket.thread,
        )
        self._reply(
            synthetic,
            f"the executor asked for {report.requested_action or 'an action'} "
            f"at {report.requested_path or 'an out-of-scope path'}; "
            "that is outside this ticket and was returned",
            now,
            stats,
        )

    def _ensure_identity_entry(self, ticket: Ticket, claim_key: str, lease: Any, now: float) -> None:
        """Materialise the session's identity where the executor can see it.

        A27 gives every session a frozen binding; a CLI executor (pi) reads its
        MCP servers from a file, so the binding has to appear as an ``aio-*``
        entry whose command pins ``--profile <id>@<revision>``.  Failure to
        write that file must not abort the handoff -- the ticket still has a
        valid binding, it just cannot *see* the gateway -- so it is recorded and
        the dispatch continues.
        """

        registry = getattr(self.app, "mcp_entries", None)
        if registry is None:
            return
        profile = getattr(getattr(lease, "profile", None), "profile_id", "")
        revision = int(getattr(getattr(lease, "profile", None), "revision", 0) or 0)
        try:
            registry.gc(apply=True)  # cheap: two JSON reads; keeps the file from growing
            issued = registry.ensure(
                session=claim_key,
                profile=profile,
                revision=revision,
                ticket_id=ticket.id,
            )
        except Exception as exc:  # noqa: BLE001 - recorded, dispatch continues
            self._record(
                "identity_entry_failed",
                f"identity_entry_failed:{ticket.id}:{now}",
                {"ticket_id": ticket.id, "session": claim_key, "error": _describe(exc), "at": now},
            )
            return
        self._record(
            "identity_entry_issued",
            f"identity_entry_issued:{claim_key}:{issued.expires_at}",
            {
                "ticket_id": ticket.id,
                "session": claim_key,
                "server": issued.server,
                "profile": f"{issued.profile}@{issued.revision}",
                "expires_at": issued.expires_at,
                "at": now,
            },
        )

    def _drop_identity_entry_for_ticket(self, ticket_id: str) -> None:
        """Drop by ticket id, not by in-memory lease.

        ``self._leases`` is process-local: a restart during a ticket leaves the
        executor-visible entry behind while the ticket is still in the ledger.
        The sidecar lease carries ``ticket_id`` precisely so this path can find
        it without the old process.
        """

        registry = getattr(self.app, "mcp_entries", None)
        if registry is None:
            return
        try:
            for lease in registry.leases():
                if lease.ticket_id and lease.ticket_id == ticket_id:
                    registry.drop(lease.session)
        except Exception:  # noqa: BLE001 - cleanup must never break settlement
            return

    def _drop_identity_entry(self, claim_key: str) -> None:
        """Remove the executor-visible entry for a session that just ended."""

        registry = getattr(self.app, "mcp_entries", None)
        if registry is None:
            return
        try:
            registry.drop(claim_key)
            registry.gc(apply=True)
        except Exception:  # noqa: BLE001 - cleanup must never break settlement
            return

    def _settle(self, now: float, stats: PassStats) -> None:
        changed: list[dict[str, Any]] = []
        fresh: list[Ticket] = []
        fresh_ids: set[str] = set()
        for ticket in self.tickets.values():
            previous = self._stage_seen.get(ticket.id, Stage.QUEUED)
            # The stage is computed first so "waiting for a person" can pause
            # the progress clock; the verdict may itself write a report, so the
            # stage is read again afterwards.
            self._judge_liveness(ticket, self._stage_for(ticket), now, stats)
            self._refresh_stage(ticket, self._stage_for(ticket), now, "settle")
            # §19: a finished or blocked session releases its binding.  The
            # lease is process-local; a restart is already a new generation.
            if ticket.id in self._leases and (
                ticket.done or ticket.stage is Stage.BLOCKED
            ):
                claim_key, lease = self._leases.pop(ticket.id)
                runtime = getattr(self.app, "profile_runtime", None)
                if runtime is not None:
                    runtime.release(claim_key)
                # The executor's MCP entry is issued per session; when the
                # session ends the entry must go with it, or the next process
                # still sees an identity nobody owns.
                self._drop_identity_entry(claim_key)
                self._drop_identity_entry_for_ticket(ticket.id)
                self._record(
                    "session_released",
                    f"session_released:{ticket.id}:{now}",
                    {
                        "ticket_id": ticket.id,
                        "run_id": claim_key,
                        "binding_id": lease.binding.binding_id,
                        "generation": lease.binding.generation,
                        "reason": "done" if ticket.done else "blocked",
                        "at": now,
                    },
                )
            # A restart forgets ``_leases`` but not the ledger: a ticket that
            # settles on this process may still own an entry written by the
            # previous one.
            if ticket.done or ticket.stage is Stage.BLOCKED:
                self._drop_identity_entry_for_ticket(ticket.id)
            if previous != ticket.stage and should_notify(ticket.stage):
                # A stage changed into one of the four pushed stages: this is
                # the settlement moment the notification is for.  Rendering and
                # dedupe stay in the notifier; this only decides *when*.
                fresh.append(ticket)
                fresh_ids.add(ticket.id)
            payload = ticket.to_dict()
            canonical = _canon(_stable_ticket(payload))
            if self._saved.get(ticket.id) != canonical:
                changed.append(payload)
                self._saved[ticket.id] = canonical

        if changed:
            self.store.append(
                Record(
                    key=f"tickets:{int(now * 1000)}",
                    kind="batch",
                    payload={"tickets": changed, "at": now},
                )
            )

        # The stage snapshot is committed above; the outbox entry is written
        # next, and only then may the channel run.  That order is the design's
        # "先落文件，再调 hermes send".
        notify_ok = self._notify(fresh, now, stats)

        # Advance the seen stage only when the packet reached the outbox.  If
        # the write failed, keep the old value so the next pass retries this
        # settlement instead of silently losing the notification.
        for ticket in self.tickets.values():
            if not notify_ok and ticket.id in fresh_ids:
                continue
            self._stage_seen[ticket.id] = ticket.stage

        views = [ticket.view() for ticket in self.tickets.values()]
        view = attention_view(views)
        # Announce each ticket once per (stage, waiting_on).  Re-printing a list
        # the reader has already seen is how a panel trains its reader to ignore
        # it; a ticket that comes back to attention is announced again.
        announced = getattr(self, "_announced", None)
        if announced is None:
            announced = self._announced = {}
        to_announce = []
        for item in view.items:
            mark = (item.stage.value, item.waiting_on)
            if announced.get(item.short_name) != mark:
                announced[item.short_name] = mark
                to_announce.append(item)
        if to_announce:
            self.app.panel.publish(AttentionView(items=tuple(to_announce)))
        stats.waited = max(stats.waited, len(view.items))

    # -- liveness: three clocks, never one impersonating another -------------

    def note_worker_beat(
        self, ticket_id: str, seq: int, now: float | None = None
    ) -> bool:
        """Fold one worker beat: "still running", carrying its own counter.

        This is the only entry point for a beat.  A probe reply is *contact*
        and an empty reply is nothing at all, so neither can stand in for it
        (that substitution was the bug this ticket exists to fix).  The
        sequence, not a timestamp, decides whether the beat is new: two beats
        of one probe share an ``at``, and a replayed number must not extend
        liveness.  Returns ``True`` when the beat was accepted.
        """

        ticket = self.tickets.get(ticket_id)
        if ticket is None or ticket.done:
            return False
        at = self.app.clock() if now is None else float(now)
        folded = ticket.liveness.beat(at, seq)
        if folded is None:
            return False
        ticket.liveness = folded
        return True

    def _stage_for(self, ticket: Ticket) -> Stage:
        """The stage table's answer, plus the host-side binding gate.

        A ticket parked because the executor cannot carry its binding has no
        executor report to be ``blocked`` on, so the table alone would call it
        ``queued`` and the panel would hide why it is not moving.  The refusal
        is a host-side fact; it reads as ``blocked`` for as long as the
        executor still cannot carry the binding.
        """

        if (
            ticket.blocked_reason == BRIDGE_CANNOT_CARRY_BINDING
            and not _supports_binding(self.app.executor)
        ):
            return Stage.BLOCKED
        return stage_of(ticket.snapshot())

    def _judge_liveness(
        self, ticket: Ticket, stage: Stage, now: float, stats: PassStats
    ) -> None:
        """Only progress decides a stall; contact never does; a live beat defers.

        * no assignment (or done): nothing to watch, and the episode is over;
        * waiting for a person: the clock is paused (review §4.4, row 3) --
          there is nothing to progress while the question is open;
        * silent progress past the reminder window: exactly one ``no_progress``
          row, and one ``progress_recovered`` row when progress resumes;
        * silent progress past the stall threshold with no live beat: a stall,
          surfaced the same way the old heartbeat loss was (a blocked report).
        """

        policy = self.app.heartbeat_policy
        if ticket.done or not ticket.assignment:
            if ticket.progress_alarm:
                # The attempt ended; no recovery notice for work that simply
                # finished.  Clearing the flag keeps a later round quiet.
                ticket.progress_alarm = False
            return
        if stage.waits_for_person:
            self._clear_progress_alarm(ticket, now, "waiting_for_person")
            return
        started = ticket.has_started
        if progress_stalled(
            ticket.last_progress_at,
            ticket.last_beat_at,
            now,
            policy,
            started=started,
        ):
            if ticket.stalled:
                return
            ticket.stalled = True
            # The escalation is the news now; a reminder that is superseded by
            # the blocked report must not also emit a "recovered" row when the
            # synthetic report moves the progress clock.
            ticket.progress_alarm = False
            # The blocked report is the loop's own verdict, not something the
            # executor said, so it must not move the executor's progress clock.
            before = ticket.liveness
            self._note_report(
                ticket,
                Report(
                    status=REPORT_BLOCKED,
                    summary=(
                        "no progress for more than "
                        f"{policy.stall_after_s:.0f}s and no live beat "
                        "(progress and beat clocks, not file time)"
                    ),
                    at=now,
                ),
                now,
            )
            ticket.liveness = before
            self._record(
                "stall",
                f"stall:{ticket.id}:r{ticket.rounds}",
                {
                    "ticket_id": ticket.id,
                    "last_progress_at": ticket.last_progress_at,
                    "last_beat_at": ticket.last_beat_at,
                    "last_contact_at": ticket.last_contact_at,
                    "stall_after_s": policy.stall_after_s,
                    "at": now,
                },
            )
            stats.errors += 1
            return
        if progress_overdue(
            ticket.last_progress_at,
            ticket.last_beat_at,
            now,
            policy,
            started=started,
        ):
            if ticket.progress_alarm:
                return  # one reminder per episode
            ticket.progress_alarm = True
            self._record(
                "no_progress",
                f"no_progress:{ticket.id}:r{ticket.rounds}",
                {
                    "ticket_id": ticket.id,
                    "last_progress_at": ticket.last_progress_at,
                    "last_contact_at": ticket.last_contact_at,
                    "warn_after_s": policy.progress_warn_after_s,
                    "at": now,
                },
            )
            return
        self._clear_progress_alarm(ticket, now, "progress")

    def _clear_progress_alarm(
        self, ticket: Ticket, now: float, reason: str
    ) -> None:
        if not ticket.progress_alarm or ticket.stalled:
            return
        ticket.progress_alarm = False
        self._record(
            "progress_recovered",
            f"progress_recovered:{ticket.id}:{int(now * 1000)}",
            {
                "ticket_id": ticket.id,
                "reason": reason,
                "last_progress_at": ticket.last_progress_at,
                "at": now,
            },
        )

    def _bridge_unreachable(
        self, ticket: Ticket, now: float, error: Any
    ) -> None:
        """Report the bridge (not the task) once, after N consecutive misses."""

        policy = self.app.heartbeat_policy
        if ticket.liveness.contact_misses < policy.contact_misses:
            return
        if ticket.bridge_alarm:
            return  # one alarm per outage
        ticket.bridge_alarm = True
        self._record(
            "bridge_unreachable",
            f"bridge_unreachable:{ticket.id}:{int(now * 1000)}",
            {
                "ticket_id": ticket.id,
                "assignment": ticket.assignment,
                "contact_misses": ticket.liveness.contact_misses,
                "last_contact_at": ticket.last_contact_at,
                "error": _describe(error) if isinstance(error, BaseException) else str(error),
                "at": now,
            },
        )

    def _bridge_recovered(self, ticket: Ticket, now: float) -> None:
        if not ticket.bridge_alarm:
            return
        ticket.bridge_alarm = False
        self._record(
            "bridge_recovered",
            f"bridge_recovered:{ticket.id}:{int(now * 1000)}",
            {
                "ticket_id": ticket.id,
                "last_contact_at": ticket.last_contact_at,
                "at": now,
            },
        )

    def _notify(self, tickets: list[Ticket], now: float, stats: PassStats) -> bool:
        """Turn freshly settled stages into outbox files, then optionally send.

        ``Notifier.run`` does the rendering and the per-key dedupe, so this
        method only supplies *which* tickets just settled.  With ``send`` on,
        the notifier drains everything pending, which also retries a send that
        failed on an earlier pass.

        Return ``True`` when the outbox queue write did not fail.  A failure is
        returned (not swallowed) so ``_settle`` can keep the ticket eligible and
        retry on the next pass instead of losing the notice.
        """

        notifier = getattr(self.app, "notifier", None)
        if notifier is None:
            return True
        send = bool(getattr(self.app, "notify_send", False))
        if not tickets:
            if not send:
                return True
            # With send on, only a known failed packet needs an idle drain.
            # Draining an unrelated/global outbox every pass would block the
            # loop on someone else's backlog.
            if not self._notify_failed:
                return True
        ledger = getattr(self.store, "path", "") or ""
        try:
            report = notifier.run(
                tickets,
                send=send,
                quiet=True,
                evidence_for=ledger_evidence_for(ledger),
            )
        except Exception as exc:  # noqa: BLE001 - a broken channel must not stop the loop
            # The packet may already be on disk (the channel is called after
            # the write), so the next pass, or a manual `notify --send`, can
            # still deliver it.  Record a persistent error once, not per pass.
            message = _describe(exc)
            if message != self._last_notify_error:
                self._last_notify_error = message
                self._record(
                    "notify_error",
                    f"notify_error:{now}",
                    {"error": message, "at": now},
                )
            stats.errors += 1
            return False
        self._last_notify_error = None
        stats.notified += len(report.new)
        self._notify_failed.difference_update(packet.key for packet in report.sent)
        for packet, note in report.failed:
            stats.errors += 1
            if packet.key in self._notify_failed:
                continue  # one row per packet that is stuck, not one per pass
            self._notify_failed.add(packet.key)
            self._record(
                "notify_send_failed",
                f"notify_send_failed:{packet.key}:{now}",
                {"key": packet.key, "error": note, "at": now},
            )
        return True

    # -- helpers -------------------------------------------------------------

    def _host_name(self) -> str:
        """The process that binds the caller (never the display entrance)."""

        config = getattr(self.app, "config", {}) or {}
        app_cfg = config.get("app", {}) if hasattr(config, "get") else {}
        host = app_cfg.get("host", "") if hasattr(app_cfg, "get") else ""
        return str(host or "local")

    def _bind_caller(self, trigger: Trigger) -> CallerIdentity:
        """Bind the four caller roles from the request, not from its display.

        ``source_id`` is the entrance a person sees; the authorizer is the
        event's actor, bound by the host.  Passing one into the other's slot is
        what :class:`CallerIdentity` refuses.
        """

        return bind_caller(
            EntranceId(trigger.source_id or "unknown-entrance"),
            HostId(self._host_name()),
            Authorizer(trigger.actor, trigger.actor_kind),
            TaskScope(trigger.work.workspace, project=trigger.work.executor),
        )

    def _capability_refusal(self, ticket: Ticket) -> str | None:
        """Why this ticket may not be dispatched, or ``None``.

        The binding map exists only when :func:`build_app` assembled it; a
        hand-built ``App`` in a unit test has no contract view and is left
        alone.  A skill-backed need additionally has to resolve to a published
        ``(skill_id, digest, revision)``; an unreadable or tampered release is
        a refusal, never a silent fallback to the latest version.
        """

        needs = tuple(getattr(ticket, "needs", ()) or ())
        if not needs:
            return None
        bindings = getattr(self.app, "capability_bindings", None) or {}
        if not bindings:
            return None
        for need in needs:
            binding = bindings.get(need)
            if binding is None:
                return f"capability_not_bound:{need}"
            if not binding.provider.healthy:
                return f"provider_unhealthy:{need}"
            provider_id = binding.provider.provider_id
            if not provider_id.startswith("skill:"):
                continue
            registry = getattr(self.app, "skill_release_registry", "") or ""
            catalog = getattr(self.app, "skill_catalog", "") or ""
            if not registry or not catalog:
                return f"skill_release_unreadable:{need}"
            try:
                resolve_release(registry, catalog, provider_id[len("skill:"):])
            except SkillReleaseError as exc:
                return f"skill_release_refused:{need}:{exc}"
        return None

    def _record_outcome(
        self, ticket: Ticket, report: Report, now: float
    ) -> None:
        """Keep observation, executed effect and acceptance as three records.

        A report is what the executor *saw*; the probe's delivery is the
        executed effect; only a ready report whose channel accepted it may be
        folded into an acceptance evidence.  Replaying the same report does not
        count the same fact twice.
        """

        ledger = self._outcomes.setdefault(ticket.id, OutcomeLedger())
        round_no = max(int(ticket.rounds), 1)
        summary = (report.summary or report.status or "report").strip()
        stamp = hashlib.sha256(
            f"{report.status}:{summary}".encode("utf-8")
        ).hexdigest()[:12]
        observation = Observation(
            observation_id=f"{ticket.id}:r{round_no}:obs:{stamp}",
            what=summary,
            source="executor-report",
            at=now,
        )
        observed = ledger.observe(observation)
        effect_id = f"{ticket.id}:r{round_no}:delivery"
        effect = ExecutedEffect(
            effect_id=effect_id,
            what=f"deliver report ({report.status})",
            channel=ticket.source_id or "executor",
            accepted=True,
            note=summary,
            at=now,
        )
        prior = ledger.effects.get(effect_id)
        effect_changed = prior is None or (
            prior.accepted != effect.accepted or prior.note != effect.note
        )
        ledger.execute(effect)
        accepted_new = False
        if report.status == REPORT_READY:
            acceptance_id = f"acc:{ticket.id}:r{round_no}"
            if acceptance_id not in ledger.acceptances:
                try:
                    ledger.accept(
                        ledger.effects[effect_id],
                        verified_by="executor-report",
                        result=f"reported ready: {summary}",
                        acceptance_id=acceptance_id,
                        at=now,
                    )
                    accepted_new = True
                except OutcomeMixup:
                    # A channel that did not accept cannot produce evidence;
                    # the observation above still stands on its own.
                    accepted_new = False
        if not (observed or effect_changed or accepted_new):
            return
        self._record(
            "outcome",
            f"outcome:{ticket.id}:r{round_no}:{stamp}",
            {
                "ticket_id": ticket.id,
                "round": round_no,
                "report_status": report.status,
                "observed": observed,
                "acceptance_recorded": accepted_new,
                "counts": ledger.counts(),
                "at": now,
            },
        )

    def _make_ticket(self, key: str, trigger: Trigger, now: float) -> Ticket:
        policy = self.app.policy
        scope = trigger.work.scope_paths or policy.default_scope_paths
        ticket_id = hashlib.sha256(key.encode("utf-8")).hexdigest()[:10]
        mandate = Mandate(
            scope_paths=tuple(scope),
            allowed_actions=policy.allowed_actions,
            max_rounds=policy.max_rounds,
            stop_conditions=("out_of_scope", "max_rounds", "heartbeat_lost"),
        )
        return Ticket(
            id=ticket_id,
            key=key,
            source_id=trigger.source_id,
            external_id=trigger.external_id,
            workspace=trigger.work.workspace,
            mandate=mandate,
            work_summary=trigger.work.summary,
            created_at=trigger.created_at or now,
            thread=trigger.thread,
            needs=tuple(trigger.work.needs),
            executor=trigger.work.executor,
            profile=trigger.work.profile,
            agent=trigger.work.agent,
        )

    @staticmethod
    def _trigger_row(trigger: Trigger, key: str) -> dict[str, Any]:
        return {
            "source_id": trigger.source_id,
            "external_id": trigger.external_id,
            "key": key,
            "ticket_id": None,
            "actor": trigger.actor,
            "actor_kind": trigger.actor_kind,
            "created_at": trigger.created_at,
            # The thread view needs to show what the event belonged to and
            # said; ``text`` is kept whole here and truncated only on display.
            "thread": trigger.thread,
            "text": trigger.text,
            # What the event *said*, not just which event it is.  The key
            # alone cannot tell a redelivery from an edited event, and a
            # "different payload under the same key" must be refused instead
            # of silently dropped.
            "fingerprint": trigger_fingerprint(trigger),
        }

    def _thread_message(
        self,
        thread_tickets: list[Ticket],
        trigger: Trigger,
        key: str,
        now: float,
        stats: PassStats,
        resume_records: list[tuple[str, str, dict[str, Any]]],
        ticket_rows: list[dict[str, Any]],
    ) -> tuple[str | None, str | None]:
        """Route one message on a thread that already has tickets.

        ``active`` means ``not done`` (working, queued, waiting for an answer).
        A message while one is active never opens a second ticket; it takes the
        existing context/answer path.  With no active ticket, a person's
        message resumes the most recent normally-ended ticket unless it was
        cancelled, stopped, or the current Policy no longer allows it.
        """

        active = [ticket for ticket in thread_tickets if not ticket.done]
        if active:
            self._answer_context(active, trigger, key, now, stats)
            waiting = [t for t in active if t.pending_question is not None]
            primary = waiting[0] if waiting else active[0]
            return primary.id, None

        latest = max(
            enumerate(thread_tickets),
            key=lambda pair: (pair[1].created_at, pair[0]),
        )[1]
        if trigger.actor_kind != PERSON:
            # Bots and CI do not resume ended work; keep the old context fold
            # (which does not revive anything).
            self._answer_context([latest], trigger, key, now, stats)
            return latest.id, None
        if self._is_cancelled(latest):
            # Keep the wall at _answer_context: a late message must not revive
            # cancelled work; redoing it needs a new ticket elsewhere.
            self._answer_context([latest], trigger, key, now, stats)
            return latest.id, None
        if self._is_stopped(latest):
            return self._refuse_resume(
                latest, trigger, key, now, stats, resume_records, "stopped"
            )

        reason = self._resume_policy_refusal(latest, trigger)
        if reason:
            return self._refuse_resume(
                latest, trigger, key, now, stats, resume_records, reason
            )

        context_key = f"context:{key}"
        if self.store.find(context_key) is not None:
            stats.duplicate_triggers += 1
            return latest.id, None
        self._revive_done_ticket(latest, trigger, now)
        # Persist the revived snapshot in the *same* pass transaction as its
        # trigger row.  A crash after this commit and before settlement still
        # restarts with done=False, resume_count and resume_inputs intact.
        ticket_rows.append(latest.to_dict())
        resume_records.append(
            (
                "ticket_resumed",
                context_key,
                {
                    "ticket_id": latest.id,
                    "resume_count": latest.resume_count,
                    "actor": trigger.actor,
                    "trigger": key,
                    "trigger_key": key,
                    "at": now,
                },
            )
        )
        return latest.id, None

    def _refuse_resume(
        self,
        ticket: Ticket,
        trigger: Trigger,
        key: str,
        now: float,
        stats: PassStats,
        resume_records: list[tuple[str, str, dict[str, Any]]],
        reason: str,
    ) -> tuple[str, str | None]:
        context_key = f"context:{key}"
        if self.store.find(context_key) is not None:
            stats.duplicate_triggers += 1
            return ticket.id, None
        resume_records.append(
            (
                "ticket_resume_refused",
                context_key,
                {
                    "ticket_id": ticket.id,
                    "actor": trigger.actor,
                    "trigger": key,
                    "trigger_key": key,
                    "reason": reason,
                    "at": now,
                },
            )
        )
        stats.rejected += 1
        return ticket.id, reason

    def _resume_policy_refusal(self, ticket: Ticket, trigger: Trigger) -> str:
        """Revalidate the original Mandate against the current Policy.

        Resuming reuses the Mandate; it does not re-run admission or issue a
        wider one.  A Policy whose allow-list, scope roots or actions no longer
        hold that Mandate refuses the resume with a readable reason.
        """

        policy = self.app.policy
        if trigger.actor not in policy.allowed_people:
            return "actor_not_allowed"
        mandate = ticket.mandate
        scope = mandate.scope_paths or policy.default_scope_paths
        roots = tuple(getattr(policy, "allowed_scope_roots", ()) or ())
        if roots:
            for path in scope:
                if not any(covers_path(root, path) for root in roots):
                    return f"scope_outside_policy:{path}"
        extra_actions = mandate.allowed_actions - set(policy.allowed_actions)
        if extra_actions:
            return "actions_not_allowed:" + ",".join(sorted(extra_actions))
        return ""

    @staticmethod
    def _stopped_keys_from_events(events: Any) -> set[str]:
        stop_kinds = {"stop", "stopped", "ticket_stop", "ticket_stopped", "stop_request"}
        stopped: set[str] = set()

        def note(payload: Any) -> None:
            if not isinstance(payload, dict):
                return
            for name in ("key", "ticket_key"):
                value = payload.get(name)
                if isinstance(value, str) and value:
                    stopped.add(value)
            for name in ("ticket_id", "id"):
                value = payload.get(name)
                if value:
                    stopped.add(str(value))

        for record in events:
            if record.kind in stop_kinds:
                note(record.payload)
                continue
            payload = record.payload if isinstance(record.payload, dict) else {}
            if (
                payload.get("stopped")
                or payload.get("stop_requested")
                or payload.get("manual_stop")
            ):
                note(payload)
            for item in payload.get("tickets", ()) or ():
                if not isinstance(item, dict):
                    continue
                if (
                    item.get("stopped")
                    or item.get("stop_requested")
                    or item.get("manual_stop")
                ):
                    note(item)
            for item in payload.get("stops", ()) or ():
                note(item)
        return stopped

    @staticmethod
    def _stopped_reason(reason: str) -> bool:
        text = (reason or "").strip().lower()
        if not text:
            return False
        if text in {"stop", "stopped", "manual_stop", "stop_request"}:
            return True
        return any(
            token in text
            for token in (
                "stopped_by",
                "person_stopped",
                "user_stopped",
                "manual_stop",
                "stop_request",
            )
        )

    def _is_stopped(self, ticket: Ticket) -> bool:
        if ticket.key in self.stopped_keys or ticket.id in self.stopped_keys:
            return True
        return self._stopped_reason(ticket.blocked_reason)

    def _revive_done_ticket(
        self, ticket: Ticket, trigger: Trigger, now: float
    ) -> None:
        """Reopen the same ticket with the same Mandate (no re-admission)."""

        ticket.done = False
        ticket.stage = Stage.QUEUED
        ticket.resume_count += 1
        ticket.resumed_at = now
        ticket.resume_inputs = (*ticket.resume_inputs, trigger.text)
        # A new episode is a fresh attempt; terminal/transient facts from the
        # previous run must not make the executor think it is still blocked or
        # that the old report is the current one.  ``rounds`` and ``mandate``
        # are deliberately left untouched.
        ticket.assignment = None
        ticket.undelivered = False
        ticket.retry_at = 0.0
        ticket.retry_attempts = 0
        ticket.assignment_done = False
        ticket.pending_question = None
        ticket.answer_rank = 0
        ticket.answer_unconfirmed = False
        ticket.background_running = False
        ticket.blocked_reason = ""
        ticket.waited_since = 0.0
        ticket.answered_since_report = True
        ticket.last_report = None
        ticket.stalled = False
        ticket.progress_alarm = False
        ticket.bridge_alarm = False
        ticket.started_at = 0.0
        ticket.queued_at = 0.0
        ticket.liveness = Liveness(last_progress_at=now)
        self._assert_single_active_thread(ticket.thread)

    @staticmethod
    def _round_summary(ticket: Ticket) -> str:
        """The next round's prompt input area: original work + resumes."""

        additions = [
            item.strip()
            for item in ticket.resume_inputs
            if isinstance(item, str) and item.strip()
        ]
        if not additions:
            return ticket.work_summary
        lines: list[str] = []
        if (ticket.work_summary or "").strip():
            lines.append(ticket.work_summary.strip())
        for item in additions:
            lines.append(f"resume input: {item}")
        return "\n".join(lines)

    def _assert_single_active_thread(self, thread: str) -> None:
        if not thread:
            return
        active = [
            ticket
            for ticket in self._tickets_by_thread(thread)
            if not ticket.done
        ]
        if len(active) > 1:
            ids = ", ".join(sorted(ticket.id for ticket in active))
            raise AssertionError(
                f"thread {thread!r} has {len(active)} active tickets: {ids}"
            )

    def _answer_context(
        self,
        tickets: list[Ticket],
        trigger: Trigger,
        key: str,
        now: float,
        stats: PassStats,
    ) -> None:
        """Fold a message from an existing ticket's thread into that thread.

        A pending question is answered by forwarding the words to the task the
        question came from -- ``ExecutorPort.deliver`` maps to ``tasks/answer``
        on the original taskId, never a new ``message/send``.  The local flags
        move only after the executor confirmed; a plain "how is it going" is
        recorded as context and consumes nothing.

        With two or more questions waiting in one thread a bare reply has no
        owner.  Section 14.2 of the architecture review says to list short
        numbers and ask which one, not to pick: every question stays pending
        until the person answers with a number.  The numbers live on the
        tickets (``answer_rank``), so "2" resolves to exactly the question that
        was listed second, and a single waiting question is still attributed
        directly without asking.

        One event forwards at most once.  The intent is committed *before* the
        RPC and the outcome after it, keyed by the event, so a replay (or a
        crash between the send and the fold) finds the intent and never sends
        again.  That is exactly the "answer sent, recovery not confirmed"
        window: the question stays and is flagged for checking rather than
        being silently treated as answered.
        """

        context_key = f"context:{key}"
        if self.store.find(context_key) is not None:
            stats.duplicate_triggers += 1
            return

        waiting = [
            ticket
            for ticket in tickets
            if ticket.pending_question is not None and not ticket.done
        ]
        primary = waiting[0] if waiting else tickets[0]

        # Section 4.3 window 4: a late message must not revive cancelled work;
        # redoing it needs a new, linked ticket, not an answer to this one.
        if self._is_cancelled(primary):
            self._record(
                "answer_refused",
                context_key,
                {
                    "ticket_id": primary.id,
                    "actor": trigger.actor,
                    "at": now,
                    "reason": "cancelled",
                },
            )
            stats.rejected += 1
            return

        had_question = bool(waiting)
        base = {
            "ticket_id": primary.id,
            "actor": trigger.actor,
            "at": now,
            "had_question": had_question,
        }
        if not had_question:
            # Chat or a "where is it" question: durable context, no reply sent
            # and no answering state consumed.
            self._record("context_message", context_key, {**base, "delivered": None})
            return

        # Section 4.2: only an authorized person may resolve waiting_input.
        # The context branch runs before admission, so without this check any
        # actor in the thread (a bot, or someone outside allowed_people) could
        # speak for the requester and drive the executor.  This runs before the
        # numbering prompt too: question text is not read back to an outsider.
        if not (
            trigger.actor_kind == PERSON
            and trigger.actor in self.app.policy.allowed_people
        ):
            self._record(
                "answer_refused",
                context_key,
                {**base, "reason": "actor_not_allowed"},
            )
            stats.rejected += 1
            return

        if len(waiting) > 1:
            chosen = self._chosen_rank(trigger.text)
            matches = (
                [ticket for ticket in waiting if ticket.answer_rank == chosen]
                if chosen is not None
                else []
            )
            # Exactly one match or nothing.  A duplicated number (a hand-edited
            # ledger) is not a reason to pick the first one.
            target = matches[0] if len(matches) == 1 else None
            if target is None:
                self._ask_which_question(waiting, trigger, context_key, now, stats)
                return
            self._forward_answer(target, trigger, context_key, now, stats)
            return

        # Exactly one question is waiting, so it owns a bare reply.  Any number
        # shown for an older ambiguity is no longer needed.
        waiting[0].answer_rank = 0
        self._forward_answer(waiting[0], trigger, context_key, now, stats)

    @staticmethod
    def _chosen_rank(text: str) -> int | None:
        """The short number in a bare reply ("2", "#2", "第 2 个", "回复 2").

        Only a whole message counts.  "用 2 个 worker" is prose, not a choice,
        and must not be read as one.
        """

        match = _ANSWER_CHOICE.fullmatch((text or "").strip())
        return int(match.group(1)) if match else None

    @staticmethod
    def _assign_answer_ranks(waiting: list[Ticket]) -> None:
        """Give every unnumbered question the next free short number.

        Existing numbers are kept: a person may already be looking at them, and
        renumbering under them is how "2" would land on the wrong ticket.
        """

        ranks = [ticket.answer_rank for ticket in waiting]
        if len(set(ranks)) != len(ranks):
            # Duplicate numbers cannot identify a question; renumber instead of
            # letting "2" match two tickets.
            for ticket in waiting:
                ticket.answer_rank = 0
            ranks = [0] * len(waiting)
        used = {rank for rank in ranks if rank > 0}
        next_rank = (max(used) if used else 0) + 1
        for ticket in sorted(waiting, key=lambda item: (item.created_at, item.id)):
            if ticket.answer_rank > 0:
                continue
            while next_rank in used:
                next_rank += 1
            ticket.answer_rank = next_rank
            used.add(next_rank)
            next_rank += 1

    def _ask_which_question(
        self,
        waiting: list[Ticket],
        trigger: Trigger,
        context_key: str,
        now: float,
        stats: PassStats,
    ) -> None:
        """List the short numbers and ask; consume none of the questions."""

        self._assign_answer_ranks(waiting)
        ordered = sorted(waiting, key=lambda ticket: ticket.answer_rank)
        lines = [
            f"{ticket.answer_rank}) {ticket.id} "
            f"「{(ticket.pending_question or '')[:40]}」"
            for ticket in ordered
        ]
        if len(ordered) == 2:
            ask = "请回复 1 还是 2（或引用原问题）。"
        else:
            ask = f"请回复 1-{len(ordered)} 中的编号（或引用原问题）。"
        header = f"同一线程有 {len(ordered)} 个问题都在等回答，我不猜：{ask}"
        note = "\n".join([header, *lines])
        self._record(
            "answer_ambiguous",
            context_key,
            {
                "ticket_id": ordered[0].id,
                "actor": trigger.actor,
                "at": now,
                "had_question": True,
                "choices": [[ticket.answer_rank, ticket.id] for ticket in ordered],
            },
        )
        self._reply(trigger, note, now, stats)

    def _forward_answer(
        self,
        ticket: Ticket,
        trigger: Trigger,
        context_key: str,
        now: float,
        stats: PassStats,
    ) -> None:
        """Send one answer to one ticket's original assignment."""

        base = {
            "ticket_id": ticket.id,
            "actor": trigger.actor,
            "at": now,
            "had_question": True,
        }
        if self._is_cancelled(ticket):
            self._record(
                "answer_refused",
                context_key,
                {**base, "reason": "cancelled"},
            )
            stats.rejected += 1
            return

        if not ticket.assignment:
            self._record(
                "answer_forward_failed",
                context_key,
                {**base, "error": "no assignment to answer"},
            )
            ticket.answer_unconfirmed = True
            stats.errors += 1
            return

        self._record(
            "answer_forwarding",
            context_key,
            {**base, "assignment": ticket.assignment},
        )
        try:
            delivery = self.app.executor.deliver(
                ticket.assignment, Message(text=trigger.text)
            )
        except Exception as exc:  # noqa: BLE001 - pending stays; the failure is durable
            self._record(
                "answer_forward_failed",
                context_key,
                {
                    **base,
                    "assignment": ticket.assignment,
                    "error": _describe(exc),
                },
            )
            ticket.answer_unconfirmed = True
            stats.errors += 1
            return
        if not delivery.ok:
            self._record(
                "answer_forward_failed",
                context_key,
                {
                    **base,
                    "assignment": ticket.assignment,
                    "error": delivery.note or "executor did not confirm the answer",
                },
            )
            ticket.answer_unconfirmed = True
            stats.errors += 1
            return

        # Confirmed by the bridge: only now may the local state say "answered".
        ticket.pending_question = None
        ticket.answer_rank = 0
        ticket.answered_since_report = True
        ticket.assignment_done = True
        ticket.answer_unconfirmed = False
        # The executor just received new input: that is a new starting point
        # for the progress window (the answer itself is the new information).
        ticket.liveness = ticket.liveness.progressed(now)
        self._record(
            "context_message",
            context_key,
            {**base, "delivered": True, "assignment": ticket.assignment},
        )

    def _tickets_by_thread(self, thread: str) -> list[Ticket]:
        if not thread:
            return []
        return [
            ticket
            for ticket in self.tickets.values()
            if ticket.thread and ticket.thread == thread
        ]

    def _is_cancelled(self, ticket: Ticket) -> bool:
        """Was this ticket's key cancelled before the current pass?

        ``rebuild`` already marks such a ticket terminal; the explicit check
        also stops a cancellation seen in the same recovery from being
        dispatched or revived by a message.
        """

        if ticket.key in self.cancelled_keys or ticket.id in self.cancelled_keys:
            return True
        reason = (ticket.blocked_reason or "").strip().lower()
        return reason in {"cancelled", "canceled"} or "cancel" in reason

    @staticmethod
    def _same_trigger(payload: Any, trigger: Trigger) -> bool:
        if not isinstance(payload, dict):
            return False
        recorded = payload.get("fingerprint")
        if recorded is not None:
            # The content is what makes a redelivery the same event.  A
            # different body under the same key is a conflict, not a retry.
            return str(recorded) == trigger_fingerprint(trigger)
        # Rows written before the fingerprint existed carry only the actor.
        # Keep them working, but do not pretend the comparison was content-level.
        return (
            str(payload.get("actor", "")) == trigger.actor
            and str(payload.get("actor_kind", "")) == trigger.actor_kind
        )

    @staticmethod
    def _rejection_row(
        trigger: Trigger,
        reason: str,
        now: float,
        where: str = "",
        missing: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        return {
            "source_id": trigger.source_id,
            "external_id": trigger.external_id,
            "reason": reason,
            "where": where,
            "missing": list(missing),
            "at": now,
        }

    def _reply(self, trigger: Trigger, note: str, now: float, stats: PassStats) -> None:
        source = self.app.sources.get(trigger.source_id)
        if source is None:
            # A source may name itself differently from its config key.
            for name, candidate in self.app.sources.items():
                if self.app.source_ids.get(name) == trigger.source_id:
                    source = candidate
                    break
        if source is None:
            self._record(
                "reply_failed",
                f"reply_failed:{trigger.source_id}:{now}",
                {"source_id": trigger.source_id, "reason": "no such source"},
            )
            stats.errors += 1
            return
        try:
            source.reply(trigger, note)
        except Exception as exc:  # noqa: BLE001 - recorded, and counted
            self._record(
                "reply_failed",
                f"reply_failed:{trigger.source_id}:{now}",
                {
                    "source_id": trigger.source_id,
                    "external_id": trigger.external_id,
                    "error": _describe(exc),
                    "note": note,
                    "at": now,
                },
            )
            stats.errors += 1

    def _sample_host(self, now: float) -> None:
        """Take/store one host sample when the throttle interval has elapsed."""

        options = getattr(self.app, "metrics", None)
        if options is None or not getattr(options, "enabled", True):
            return
        try:
            interval = float(getattr(options, "sample_interval_s", 30.0))
            last = self._host_last_sample_at
            if last is not None and now - last < interval:
                return
            # Stamp the attempt before sampling: a slow/failing probe is still
            # throttled, so it cannot be retried on every pass.
            self._host_last_sample_at = float(now)
            sample = host_stats.sample_host(
                gpu=bool(getattr(options, "gpu", True))
            )
            if sample is None:
                return
            db_path = str(getattr(options, "db", host_stats.DEFAULT_HOST_DB))
            retention = float(
                getattr(options, "retention_days", host_stats.DEFAULT_RETENTION_DAYS)
            )
            with host_stats.HostMetricsStore(
                db_path, retention_days=retention, clock=self.app.clock
            ) as metrics_store:
                metrics_store.record(sample, now=now)
            self._check_host_pressure(sample, now)
        except Exception:  # noqa: BLE001 - telemetry must never break a pass
            return

    def _check_host_pressure(self, sample: Mapping[str, Any], now: float) -> None:
        """Emit one deterministic ``host_pressure`` record per high episode.

        Chosen over the ``[notify]`` outbox path: host pressure is diagnostic
        telemetry for the ledger/front-end, not a ticket status change, and a
        deterministic key keeps QQ from receiving duplicate pages.  Edge trigger
        requires two consecutive samples strictly above 90%; the active latch
        resets only after a sample at or below the threshold.
        """

        try:
            sample_ts = float(sample.get("ts", now))
        except (TypeError, ValueError):
            sample_ts = float(now)
        for metric in ("mem_pct", "gpu_pct"):
            raw = sample.get(metric)
            if raw is None:
                continue
            try:
                value = float(raw)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(value):
                continue
            if value > HOST_PRESSURE_PCT:
                streak = self._host_pressure_streak.get(metric, 0) + 1
                self._host_pressure_streak[metric] = streak
                if streak == 1:
                    self._host_pressure_started[metric] = sample_ts
                if (
                    streak >= 2
                    and metric not in self._host_pressure_active
                ):
                    started = self._host_pressure_started.get(metric, sample_ts)
                    self._host_pressure_active.add(metric)
                    key = f"host_pressure:{metric}:{int(started * 1000)}"
                    self._record_once(
                        "host_pressure",
                        key,
                        {
                            "metric": metric,
                            "value": round(value, 2),
                            "threshold": HOST_PRESSURE_PCT,
                            "consecutive": streak,
                            "started_at": started,
                            "sample_ts": sample_ts,
                            "at": now,
                        },
                    )
            else:
                self._host_pressure_streak[metric] = 0
                self._host_pressure_active.discard(metric)
                self._host_pressure_started.pop(metric, None)

    def _record(self, kind: str, key: str, payload: dict[str, Any]) -> None:
        self.store.append(Record(key=key, kind=kind, payload=payload))

    def _record_once(
        self, kind: str, key: str, payload: dict[str, Any]
    ) -> bool:
        """Write a deterministic-key timeline fact at most once.

        ``records`` has no unique index on ``key`` (existing rows mix clocked
        and deterministic keys), only a non-unique lookup index, so replay
        safety is an explicit lookup.
        Returns ``True`` when the row was written.
        """

        if self.store.find(key) is not None:
            return False
        self._record(kind, key, payload)
        return True

    # -- running -------------------------------------------------------------

    def run_forever(
        self,
        interval_s: float | None = None,
        max_passes: int | None = None,
        on_pass: Any = None,
    ) -> int:
        interval = self.app.poll_interval_s if interval_s is None else float(interval_s)
        passes = 0
        try:
            while True:
                stats = self.pass_once()
                passes += 1
                if on_pass is not None:
                    on_pass(stats, passes)
                if max_passes is not None and passes >= max_passes:
                    return passes
                time.sleep(interval)
        finally:
            self.release_writer_lease()


__all__ = ["Loop", "PassStats", "replay_tickets"]
