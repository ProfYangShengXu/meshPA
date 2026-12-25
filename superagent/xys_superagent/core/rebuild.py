"""Rebuild every derived fact from the ledger, in one pure pass.

Source: the architecture review's section 4.3 ("四个关键故障窗口") and section 9
("观察 / 影子计算").  The loop used to replay only the ticket snapshots, so a
restart silently forgot an attempt, an admitted-but-unsent request, a held
workspace and a cancellation.  This module is the one place that says how to
reconstruct those facts from events alone.

``rebuild(events)`` is pure: no clock, no I/O, no writes, and the returned
``Snapshot`` is never persisted.  Given the same events it returns an equal
snapshot, which is what makes a restart a re-computation instead of a guess.

The four crash windows from section 4.3 map to the fields as follows:

* window 1 (ticket written, dispatch not sent) -> ``pending_dispatch``: the
  intent survives, so the next pass may still hand it off exactly once.
* window 2 (bridge received, local receipt missing) -> ``attempts``: an attempt
  that already reached the ledger is never turned back into a pending dispatch;
  redelivery uses the same ``dispatch_key`` so the bridge can dedupe.
* window 3 (answer sent, recovery unconfirmed) -> the ``context_message`` fold
  below keeps the question and flags it ``answer_unconfirmed`` unless the
  executor confirmed the delivery.
* window 4 (cancel and dispatch racing) -> ``cancelled_keys``: once cancelled,
  a late trigger or a late snapshot of the old state does not revive the work.
* acceptance (``kind`` in ``ACCEPT_KINDS``) -> ``accepted_keys`` and a sticky
  ``Ticket.done``: once a person accepted a report, a late snapshot of the
  waiting state does not reopen the ticket.

Event shapes are read, never changed: the loop itself writes exactly what it
wrote before; the only new kind is ``accept``, which a person writes through
the CLI.  ``cancelled_keys``
is reconstructed from explicit cancellation records (``kind`` in
``CANCEL_KINDS``) or from a ``cancelled`` / ``cancel_requested`` flag already
present in a ticket snapshot; both are audit facts, not new payloads written
here.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

from .slot import SlotBoard, has_live_work
from .ticket import Ticket
from .types import Record, Stage

#: An attempt was handed to an executor and the ledger knows its assignment.
ATTEMPT_DISPATCHED = "dispatched"
#: The attempt's turn ended (report folded, handback, or a later round began).
ATTEMPT_DONE = "done"
#: A cancellation covers the attempt; it is kept for audit but never resumed.
ATTEMPT_CANCELLED = "cancelled"

#: Record kinds that mean "a person cancelled this work".  No producer writes
#: them in this prototype yet; the rebuild accepts them so that the state
#: function is ready before the writer lands, without changing any old payload.
CANCEL_KINDS = frozenset({"cancel", "cancel_request", "cancelled", "cancellation"})

#: Flags an already-persisted ticket snapshot may carry for a cancellation.
CANCEL_FLAGS = ("cancelled", "cancel_requested")

#: Record kinds that mean "a person accepted this ticket as done".  Same
#: identity fields as a cancellation (ticket_id / id / key / ticket_key); the
#: effect is ``Ticket.done = True`` and, like a cancel, it is sticky against a
#: late replay of the pre-accept snapshot.
ACCEPT_KINDS = frozenset({"accept", "accepted", "acceptance"})

#: The context records the loop folds into a ticket (kept identical to the old
#: ``replay_tickets`` behaviour so a replay still equals the live state).
CONTEXT_KINDS = frozenset(
    {"context_message", "answer_forwarding", "answer_forward_failed"}
)


@dataclass(frozen=True)
class Attempt:
    """One executor attempt, identified by the same key the bridge dedupes on."""

    ticket_id: str
    round: int
    dispatch_key: str
    assignment: str | None = None
    status: str = ATTEMPT_DISPATCHED


@dataclass(frozen=True)
class Snapshot:
    """State reconstructed from the ledger.  In memory only, never written."""

    tickets: dict[str, Ticket] = field(default_factory=dict)
    attempts: dict[str, Attempt] = field(default_factory=dict)
    #: Tickets whose admitted event was committed but whose first attempt was
    #: not (or a failed delivery waiting to retry).  Ordered by (created_at, id).
    pending_dispatch: tuple[str, ...] = ()
    #: ``resource id -> ticket id`` for every resource a non-terminal attempt
    #: still holds.  Derived by ``SlotBoard.from_attempts``: a ticket that
    #: reported ``ready`` while its background process is still writing keeps
    #: the resource, and ``working`` rows that predate attempts still count.
    held_resources: dict[str, str] = field(default_factory=dict)
    #: Idempotency keys (and ticket ids) covered by a cancellation.
    cancelled_keys: frozenset[str] = frozenset()
    #: Idempotency keys (and ticket ids) a person accepted as done.
    accepted_keys: frozenset[str] = frozenset()


def _payload(record: Record) -> Mapping[str, Any]:
    payload = record.payload
    return payload if isinstance(payload, Mapping) else {}


def _is_cancelled(ticket: Ticket, cancelled: set[str]) -> bool:
    return ticket.key in cancelled or ticket.id in cancelled


def _mark_cancelled(ticket: Ticket) -> None:
    """Terminal, but not deleted: the audit trail keeps the assignment."""

    ticket.done = True
    ticket.pending_question = None
    ticket.assignment = None
    ticket.assignment_done = True
    ticket.blocked_reason = "cancelled"


def _note_cancel(cancelled: set[str], payload: Mapping[str, Any]) -> None:
    for name in ("key", "ticket_key", "cancelled_key"):
        value = payload.get(name)
        if isinstance(value, str) and value:
            cancelled.add(value)
    ticket_id = payload.get("ticket_id") or payload.get("id")
    if ticket_id:
        cancelled.add(str(ticket_id))
    for name in ("keys", "cancelled_keys"):
        for value in payload.get(name, ()) or ():
            if isinstance(value, str) and value:
                cancelled.add(value)


def _fold_ticket(
    tickets: dict[str, Ticket],
    attempts: dict[str, Attempt],
    data: Mapping[str, Any],
    cancelled: set[str],
    accepted: set[str] | None = None,
) -> None:
    """Fold one persisted ticket snapshot.

    A snapshot is authoritative for the fields it carries, *except* that a
    cancellation is sticky: a late replay of the pre-cancel snapshot must not
    resurrect the ticket, so the flag is re-applied after decoding.
    """

    if "id" not in data:
        return
    ticket = Ticket.from_dict(data)
    for flag in CANCEL_FLAGS:
        if data.get(flag):
            cancelled.add(ticket.key)
            cancelled.add(ticket.id)
    if _is_cancelled(ticket, cancelled):
        _mark_cancelled(ticket)
    elif accepted and (ticket.key in accepted or ticket.id in accepted):
        # Acceptance is sticky in the same way: a late snapshot of the
        # pre-accept state must not reopen a ticket a person already closed.
        ticket.done = True
    elif ticket.done:
        # ``done`` never goes back to false; keep the terminal state readable.
        pass
    tickets[ticket.id] = ticket

    for index in range(1, ticket.rounds + 1):
        dispatch_key = f"{ticket.id}:r{index}"
        if index < ticket.rounds:
            # A later round began, so this one's turn is over.  Its assignment
            # was not snapshotted; the key is still enough to prevent a resend.
            attempts.setdefault(
                dispatch_key,
                Attempt(ticket.id, index, dispatch_key, None, ATTEMPT_DONE),
            )
            continue
        if _is_cancelled(ticket, cancelled):
            status = ATTEMPT_CANCELLED
        elif ticket.assignment is None or ticket.done:
            status = ATTEMPT_DONE
        elif has_live_work(ticket):
            # A background process keeps the attempt non-terminal after the
            # turn ended; otherwise its resource would be free while it writes.
            status = ATTEMPT_DISPATCHED
        else:
            status = ATTEMPT_DONE
        previous = attempts.get(dispatch_key)
        assignment = ticket.assignment
        if assignment is None and previous is not None:
            # A handback clears the ticket's assignment; the attempt's handle
            # is still the audit fact that it reached an executor.
            assignment = previous.assignment
        attempts[dispatch_key] = Attempt(
            ticket.id,
            index,
            dispatch_key,
            assignment,
            status,
        )


def _fold_context(
    tickets: dict[str, Ticket],
    kind: str,
    payload: Mapping[str, Any],
) -> None:
    """Apply the answer/context transition, exactly as the old replay did.

    Section 4.3 window 3: only a record that says the executor confirmed the
    answer may clear the question.  A historical row without the outcome, or an
    ``answer_forwarding`` intent whose RPC result never came back, keeps the
    question and flags it for a human check.
    """

    ticket = tickets.get(str(payload.get("ticket_id", "")))
    if ticket is None or ticket.done:
        return
    if kind == "context_message" and payload.get("delivered") is True:
        ticket.answered_since_report = True
        ticket.pending_question = None
        ticket.assignment_done = True
        ticket.answer_unconfirmed = False
    elif kind != "context_message" or payload.get("had_question", True):
        ticket.answer_unconfirmed = True


def _pending_dispatch(
    tickets: Mapping[str, Ticket], cancelled: set[str]
) -> tuple[str, ...]:
    """Tickets whose admission committed but whose attempt did not.

    An attempt already in the ledger means the event was sent (or its turn
    ended); it is never re-queued here.  Only a ticket with no recorded round is
    a live dispatch intent, which is exactly the window-1 case.
    """

    pending: list[str] = []
    for ticket in sorted(tickets.values(), key=lambda item: (item.created_at, item.id)):
        if ticket.done or _is_cancelled(ticket, cancelled):
            continue
        if ticket.rounds or ticket.assignment:
            continue
        if ticket.stage not in (Stage.QUEUED, Stage.UNDELIVERED):
            continue
        pending.append(ticket.id)
    return tuple(pending)


def _held_resources(
    tickets: Mapping[str, Ticket],
    attempts: Mapping[str, Attempt],
    cancelled: set[str],
) -> dict[str, str]:
    """Resource occupancy derived from non-terminal attempts.

    The rule lives in :mod:`xys_superagent.core.slot`, so a board seeded from
    this view and a board built for a pass cannot disagree.  Legacy ``working``
    tickets with no reconstructed attempt still hold their workspace.
    """

    board = SlotBoard.from_attempts(tickets.values(), attempts, cancelled)
    return board.held_resources()


def rebuild(events: Iterable[Record]) -> Snapshot:
    """Recompute tickets, attempts, dispatch intents, resource use, cancels."""

    tickets: dict[str, Ticket] = {}
    attempts: dict[str, Attempt] = {}
    cancelled: set[str] = set()
    accepted: set[str] = set()

    for record in events:
        kind = record.kind
        payload = _payload(record)

        if kind in CANCEL_KINDS:
            _note_cancel(cancelled, payload)
            # An already-rebuilt ticket becomes terminal immediately; a later
            # snapshot of it is handled by the sticky check in ``_fold_ticket``.
            for ticket in tickets.values():
                if _is_cancelled(ticket, cancelled):
                    _mark_cancelled(ticket)
            continue

        if kind in ACCEPT_KINDS:
            _note_cancel(accepted, payload)
            for ticket in tickets.values():
                if ticket.key in accepted or ticket.id in accepted:
                    ticket.done = True
            continue

        if kind == "ticket" and "id" in payload:
            _fold_ticket(tickets, attempts, payload, cancelled, accepted)
        for item in payload.get("tickets", ()) or ():
            if isinstance(item, Mapping) and "id" in item:
                _fold_ticket(tickets, attempts, item, cancelled, accepted)

        if kind in CONTEXT_KINDS:
            _fold_context(tickets, kind, payload)

    return Snapshot(
        tickets=tickets,
        attempts=attempts,
        pending_dispatch=_pending_dispatch(tickets, cancelled),
        held_resources=_held_resources(tickets, attempts, cancelled),
        cancelled_keys=frozenset(cancelled),
        accepted_keys=frozenset(accepted),
    )


__all__ = [
    "ACCEPT_KINDS",
    "ATTEMPT_CANCELLED",
    "ATTEMPT_DISPATCHED",
    "ATTEMPT_DONE",
    "CANCEL_FLAGS",
    "CANCEL_KINDS",
    "Attempt",
    "Snapshot",
    "rebuild",
]
