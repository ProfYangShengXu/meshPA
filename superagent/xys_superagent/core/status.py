"""Three status groups, recorded separately (architecture review §4.2).

A ticket has three different states at the same time, and they must not share
one field:

``BusinessState``
    Where the *work* is: queued / dispatching / running / waiting_input /
    resuming / waiting_review / blocked / cancelling / cancelled / succeeded /
    failed.  This is what a person is told about the task.

``AttemptState``
    Where one *execution attempt* is: submitted / working / input_required /
    completed / failed / cancelled / unknown.  The bridge's own word and the
    time it was observed are kept next to this state, verbatim.  The mapping
    from a bridge word to this state lives here; the mapping from a bridge word
    to a *display* status does **not** -- that stays the single table in
    ``adapters/exec_contactor.py`` (``STATE_MAP``), so this module is not a
    second copy of it.

``DeliveryState``
    Whether one message reached its target: pending / sent / failed.  A command
    sent to an executor and a notification sent to a person are recorded
    separately (``DeliveryKind``), because "the bridge got the order" and "the
    person got the news" are different facts.

The bridge's raw word is the record.  ``canceled`` and ``cancelled`` are two
spellings of one execution state, so ``note_attempt`` normalises both while
keeping ``raw_status`` untouched.  An unrecognised word is never dropped: it is
stored as ``unknown`` with the raw value and a protocol anomaly that
``require_known`` turns into an error.

This module is pure data: no clock, no I/O, no imports from ``ports``,
``adapters`` or ``app``.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from enum import Enum
from typing import Any, Mapping

from .types import Record


class BusinessState(str, Enum):
    """Where the work is.  Distinct from one attempt's state."""

    QUEUED = "queued"
    DISPATCHING = "dispatching"
    RUNNING = "running"
    WAITING_INPUT = "waiting_input"
    RESUMING = "resuming"
    WAITING_REVIEW = "waiting_review"
    BLOCKED = "blocked"
    CANCELLING = "cancelling"
    CANCELLED = "cancelled"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


#: A business state that is over and must not be revived by a late event.
TERMINAL_BUSINESS = frozenset(
    {BusinessState.CANCELLED, BusinessState.SUCCEEDED, BusinessState.FAILED}
)


class AttemptState(str, Enum):
    """Where one execution attempt is, after a bridge word is normalised."""

    SUBMITTED = "submitted"
    WORKING = "working"
    INPUT_REQUIRED = "input_required"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    UNKNOWN = "unknown"


LIVE_ATTEMPT_STATES = frozenset(
    {AttemptState.SUBMITTED, AttemptState.WORKING, AttemptState.INPUT_REQUIRED}
)
TERMINAL_ATTEMPT_STATES = frozenset(
    {AttemptState.COMPLETED, AttemptState.FAILED, AttemptState.CANCELLED}
)


class DeliveryKind(str, Enum):
    """Which side a delivery goes to; the two are never merged."""

    COMMAND = "command"
    NOTIFICATION = "notification"


class DeliveryState(str, Enum):
    PENDING = "pending"
    SENT = "sent"
    FAILED = "failed"


#: The bridge's execution vocabulary.  This is deliberately *not* the display
#: table: it names no ``REPORT_*`` value and decides nothing about what a
#: person sees.  It only says which raw words mean the same attempt state.
#: ``canceled``/``cancelled`` and ``input-required``/``input_required`` are the
#: two spelling pairs the contract test (T-A14-1) covers.
_ATTEMPT_ALIASES: Mapping[str, AttemptState] = {
    "submitted": AttemptState.SUBMITTED,
    "working": AttemptState.WORKING,
    "input-required": AttemptState.INPUT_REQUIRED,
    "input_required": AttemptState.INPUT_REQUIRED,
    "completed": AttemptState.COMPLETED,
    "failed": AttemptState.FAILED,
    "canceled": AttemptState.CANCELLED,
    "cancelled": AttemptState.CANCELLED,
    "unknown": AttemptState.UNKNOWN,
}


class StatusProtocolError(ValueError):
    """A bridge word that the record layer cannot normalise.

    Carries the original :class:`AttemptStatus`, so the caller still has the
    raw word and its observation time when it reports the anomaly.
    """

    def __init__(self, attempt: "AttemptStatus") -> None:
        self.attempt = attempt
        super().__init__(
            attempt.anomaly
            or f"unrecognised bridge state {attempt.raw_status!r}"
        )


def normalise_attempt_state(raw_status: str) -> tuple[AttemptState, str | None]:
    """Return ``(state, anomaly)`` for one raw bridge word.

    Never raises and never discards the word: an unrecognised value becomes
    ``AttemptState.UNKNOWN`` plus a human-readable protocol anomaly.  The empty
    string is malformed too, so it is an anomaly rather than a silent
    "still running".
    """

    if not isinstance(raw_status, str) or not raw_status.strip():
        return (
            AttemptState.UNKNOWN,
            "empty bridge state (protocol anomaly); raw value kept",
        )
    state = _ATTEMPT_ALIASES.get(raw_status.strip())
    if state is not None:
        return state, None
    return (
        AttemptState.UNKNOWN,
        f"unrecognised bridge state {raw_status!r} (protocol anomaly); "
        "raw value kept",
    )


@dataclass(frozen=True)
class AttemptStatus:
    """One execution attempt's state, with the bridge's word kept verbatim."""

    ticket_id: str
    round_number: int
    raw_status: str
    observed_at: float
    state: AttemptState
    #: ``None`` when the raw word was understood.  A non-empty string is the
    #: protocol anomaly that must be reported, not swallowed.
    anomaly: str | None = None
    #: A cancellation has been requested for this attempt; the stop is not
    #: confirmed yet.  Kept apart from ``state`` so an in-flight attempt is
    #: never claimed dead before the bridge confirms it.
    cancel_requested: bool = False

    @property
    def known(self) -> bool:
        return self.anomaly is None

    @property
    def live(self) -> bool:
        return self.state in LIVE_ATTEMPT_STATES

    def to_dict(self) -> dict[str, Any]:
        return {
            "ticket_id": self.ticket_id,
            "round": self.round_number,
            "raw_status": self.raw_status,
            "observed_at": self.observed_at,
            "state": self.state.value,
            "anomaly": self.anomaly,
            "cancel_requested": self.cancel_requested,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "AttemptStatus":
        return cls(
            ticket_id=str(data["ticket_id"]),
            round_number=int(data.get("round", 0) or 0),
            raw_status=str(data.get("raw_status", "")),
            observed_at=float(data.get("observed_at", 0.0) or 0.0),
            state=AttemptState(str(data.get("state", AttemptState.UNKNOWN.value))),
            anomaly=data.get("anomaly"),
            cancel_requested=bool(data.get("cancel_requested", False)),
        )


def note_attempt(
    ticket_id: str,
    raw_status: str,
    observed_at: float,
    *,
    round_number: int = 1,
) -> AttemptStatus:
    """Record one bridge word; keep ``raw_status`` exactly as it arrived."""

    state, anomaly = normalise_attempt_state(raw_status)
    return AttemptStatus(
        ticket_id=ticket_id,
        round_number=round_number,
        raw_status=raw_status,
        observed_at=float(observed_at),
        state=state,
        anomaly=anomaly,
    )


def require_known(attempt: AttemptStatus) -> AttemptStatus:
    """Return ``attempt``, or raise :class:`StatusProtocolError` if unknown.

    The record itself is still stored; this is the caller's "report the
    protocol anomaly" step, not a reason to drop the fact.
    """

    if not attempt.known:
        raise StatusProtocolError(attempt)
    return attempt


def attempt_from_report(
    ticket_id: str,
    report: Any,
    *,
    round_number: int = 1,
) -> AttemptStatus | None:
    """Normalise the raw word already persisted on a ``Report``.

    Returns ``None`` when the report carries no raw word (an old ledger row, or
    an executor that is not the bridge), so nothing is invented.  The
    observation time is the report's ``at``, i.e. when the bridge answered.
    """

    if report is None:
        return None
    raw_status = getattr(report, "raw_status", "")
    if not raw_status:
        return None
    return note_attempt(
        ticket_id,
        raw_status,
        float(getattr(report, "at", 0.0) or 0.0),
        round_number=round_number,
    )


@dataclass(frozen=True)
class DeliveryStatus:
    """One message's delivery state; commands and notices stay separate."""

    kind: DeliveryKind
    key: str
    state: DeliveryState = DeliveryState.PENDING
    at: float = 0.0
    note: str = ""
    #: Set when a cancellation withdrew the intent before it was sent.  A
    #: suppressed pending command is "该发未发", not a failed delivery.
    suppressed_by: str = ""

    @property
    def sendable(self) -> bool:
        return self.state is DeliveryState.PENDING and not self.suppressed_by

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind.value,
            "key": self.key,
            "state": self.state.value,
            "at": self.at,
            "note": self.note,
            "suppressed_by": self.suppressed_by,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "DeliveryStatus":
        return cls(
            kind=DeliveryKind(str(data.get("kind", DeliveryKind.COMMAND.value))),
            key=str(data.get("key", "")),
            state=DeliveryState(str(data.get("state", DeliveryState.PENDING.value))),
            at=float(data.get("at", 0.0) or 0.0),
            note=str(data.get("note", "")),
            suppressed_by=str(data.get("suppressed_by", "")),
        )


@dataclass(frozen=True)
class TicketStatus:
    """The three groups for one ticket, side by side and separately typed."""

    ticket_id: str
    business: BusinessState
    attempts: tuple[AttemptStatus, ...] = ()
    deliveries: tuple[DeliveryStatus, ...] = ()

    @property
    def commands(self) -> tuple[DeliveryStatus, ...]:
        return tuple(
            item for item in self.deliveries if item.kind is DeliveryKind.COMMAND
        )

    @property
    def notifications(self) -> tuple[DeliveryStatus, ...]:
        return tuple(
            item for item in self.deliveries if item.kind is DeliveryKind.NOTIFICATION
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "ticket_id": self.ticket_id,
            "business": self.business.value,
            "attempts": [attempt.to_dict() for attempt in self.attempts],
            "deliveries": [item.to_dict() for item in self.deliveries],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "TicketStatus":
        return cls(
            ticket_id=str(data["ticket_id"]),
            business=BusinessState(str(data["business"])),
            attempts=tuple(
                AttemptStatus.from_dict(item)
                for item in data.get("attempts", ()) or ()
            ),
            deliveries=tuple(
                DeliveryStatus.from_dict(item)
                for item in data.get("deliveries", ()) or ()
            ),
        )

    def to_records(self, at: float = 0.0) -> tuple[Record, ...]:
        """Three record kinds, so a reader can replay one group at a time."""

        records: list[Record] = [
            Record(
                key=f"business_status:{self.ticket_id}:{int(at * 1000)}",
                kind="business_status",
                payload={
                    "ticket_id": self.ticket_id,
                    "state": self.business.value,
                    "at": at,
                },
            )
        ]
        for attempt in self.attempts:
            records.append(
                Record(
                    key=(
                        f"attempt_status:{attempt.ticket_id}:"
                        f"r{attempt.round_number}:{int(attempt.observed_at * 1000)}"
                    ),
                    kind="attempt_status",
                    payload=attempt.to_dict(),
                )
            )
        for item in self.deliveries:
            records.append(
                Record(
                    key=f"delivery_status:{item.key}:{int(item.at * 1000)}",
                    kind="delivery_status",
                    payload=item.to_dict(),
                )
            )
        return tuple(records)

    def cancellation_consistent(self) -> bool:
        """True when the three groups agree about one cancellation.

        * business ``cancelled``: no attempt is still live;
        * business ``cancelling``: every live attempt carries the request;
        * in both cases no command is still sendable -- an unsent order was
          withdrawn, not quietly left in the queue.
        """

        if self.business is BusinessState.CANCELLED:
            attempts_ok = all(not attempt.live for attempt in self.attempts)
        elif self.business is BusinessState.CANCELLING:
            attempts_ok = all(
                (not attempt.live) or attempt.cancel_requested
                for attempt in self.attempts
            )
        else:
            return False
        commands_ok = all(not item.sendable for item in self.commands)
        return attempts_ok and commands_ok


def _cancel_attempt(attempt: AttemptStatus, confirmed: bool) -> AttemptStatus:
    if attempt.state in TERMINAL_ATTEMPT_STATES:
        return attempt
    if confirmed:
        # The stop is confirmed.  The raw bridge word stays on the record; the
        # normalised state is what the execution view reports.
        return replace(
            attempt,
            state=AttemptState.CANCELLED,
            cancel_requested=True,
        )
    return replace(attempt, cancel_requested=True)


def _withdraw_command(item: DeliveryStatus) -> DeliveryStatus:
    if (
        item.kind is DeliveryKind.COMMAND
        and item.state is DeliveryState.PENDING
        and not item.suppressed_by
    ):
        return replace(
            item,
            suppressed_by=BusinessState.CANCELLED.value,
            note=item.note or "该发未发：取消先落账，命令没有发出",
        )
    return item


def apply_cancellation(
    status: TicketStatus,
    *,
    confirmed: bool,
    at: float = 0.0,
) -> TicketStatus:
    """Project one cancellation onto all three groups without breaking them.

    ``confirmed=False`` means the request is recorded but the bridge has not
    confirmed the stop: business is ``cancelling`` and a live attempt stays
    live with ``cancel_requested``.  ``confirmed=True`` means the stop is
    confirmed: live attempts become ``cancelled`` and business is
    ``cancelled``.  A terminal business state is never revived.
    """

    if status.business in TERMINAL_BUSINESS:
        return status
    business = (
        BusinessState.CANCELLED if confirmed else BusinessState.CANCELLING
    )
    return replace(
        status,
        business=business,
        attempts=tuple(_cancel_attempt(item, confirmed) for item in status.attempts),
        deliveries=tuple(_withdraw_command(item) for item in status.deliveries),
    )


__all__ = [
    "AttemptState",
    "AttemptStatus",
    "BusinessState",
    "DeliveryKind",
    "DeliveryState",
    "DeliveryStatus",
    "LIVE_ATTEMPT_STATES",
    "StatusProtocolError",
    "TERMINAL_ATTEMPT_STATES",
    "TERMINAL_BUSINESS",
    "TicketStatus",
    "apply_cancellation",
    "attempt_from_report",
    "normalise_attempt_state",
    "note_attempt",
    "require_known",
]
