"""Liveness is a heartbeat, never a file timestamp.

The failure this module exists to prevent: a 40-minute compile is judged
"stalled" because nothing touched a file for 30 minutes.  Only the executor
knows it is still alive, and it says so by beating.  A fresh mtime proves
nothing about a running job, so no filesystem time is consulted here.

Section 4.4 of the architecture review separates *three* clocks, and the whole
point of this module is that one must never impersonate another:

``last_contact_at``
    The bridge RPC came back.  It says the channel works; it says nothing about
    the work.  A bridge that keeps answering with the same empty report is
    *contact without progress*, and that is exactly the case that used to
    refresh the old single heartbeat forever and hide a stalled executor.

``last_progress_at``
    Something actually happened: a report whose content changed, a block
    committed (``segments_done`` grew), a new round started.  This is the only
    clock a stall verdict is allowed to be based on.

``last_beat_at`` (+ a strictly increasing ``beat_seq``)
    The worker itself says "still running".  It is liveness, not progress: it
    never updates ``last_progress_at``.  A live beat only *defers* the stall
    verdict, which is the code-level stand-in for "长编译与 GPU 作业按阶段预算"
    in the same table; without it a 40-minute compile would be killed for
    making no progress.  A worker that has not been wired to beat shows
    "unknown", never "stalled" (the beat clock is simply absent).

The stall threshold keeps its original default (1800 s) on purpose: the bug was
that an empty reply refreshed it, not that the number was wrong.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any, Mapping

DEFAULT_STALL_AFTER_S = 1800.0
#: A normal task with no new report, tool completion or block commit for this
#: long gets one reminder.  It is not a stall; the per-stage budgets for long
#: compiles sit on top of this and are not implemented yet.
DEFAULT_PROGRESS_WARN_AFTER_S = 180.0
#: The worker is expected to beat this often; missing three in a row is when a
#: person should check the original process (review §4.4, row 2).
DEFAULT_BEAT_INTERVAL_S = 30.0
DEFAULT_MISSED_BEATS = 3
#: Consecutive failed probe RPCs before the bridge (not the task) is reported.
DEFAULT_CONTACT_MISSES = 3


@dataclass(frozen=True)
class HeartbeatPolicy:
    """How long silence is allowed before a ticket counts as stalled."""

    stall_after_s: float = DEFAULT_STALL_AFTER_S
    progress_warn_after_s: float = DEFAULT_PROGRESS_WARN_AFTER_S
    beat_interval_s: float = DEFAULT_BEAT_INTERVAL_S
    missed_beats: int = DEFAULT_MISSED_BEATS
    contact_misses: int = DEFAULT_CONTACT_MISSES

    def __post_init__(self) -> None:
        for name in ("stall_after_s", "progress_warn_after_s", "beat_interval_s"):
            value = getattr(self, name)
            if (
                not isinstance(value, (int, float))
                or isinstance(value, bool)
                or value <= 0
            ):
                raise ValueError(f"heartbeat.{name} must be a positive number")
        for name in ("missed_beats", "contact_misses"):
            value = getattr(self, name)
            if not isinstance(value, int) or isinstance(value, bool) or value < 1:
                raise ValueError(f"heartbeat.{name} must be an integer >= 1")

    @property
    def beat_live_s(self) -> float:
        """How old a beat may be and still count as "the worker is alive"."""

        return self.beat_interval_s * self.missed_beats


def stalled(last_beat: float | None, now: float, policy: HeartbeatPolicy) -> bool:
    """True only when a beat was expected and none arrived in time.

    ``None`` means "not started yet", which is queued, not stalled.  This is
    the original single-clock helper, kept for the last-beat board and old
    callers; the loop judges progress (see ``progress_stalled``) instead.
    """

    if last_beat is None:
        return False
    return (now - last_beat) > policy.stall_after_s


@dataclass(frozen=True)
class Liveness:
    """The three clocks of one ticket, kept apart by construction.

    A frozen value object: every transition returns a new instance, so no
    caller can "refresh" the wrong clock in place.  Persisted with the ticket
    (``Ticket.liveness``), so a restart resumes the same three numbers instead
    of starting the stall window over.
    """

    last_contact_at: float | None = None
    last_progress_at: float | None = None
    last_beat_at: float | None = None
    #: Strictly increasing; a repeated or lower number is not a new beat.
    beat_seq: int = 0
    #: Consecutive failed RPCs.  Reset by one successful contact.
    contact_misses: int = 0

    # -- transitions -------------------------------------------------------

    def contacted(self, now: float) -> "Liveness":
        """The bridge RPC returned.  Contact only: not progress, not a beat."""

        return replace(self, last_contact_at=now, contact_misses=0)

    def contact_failed(self) -> "Liveness":
        return replace(self, contact_misses=self.contact_misses + 1)

    def progressed(self, now: float) -> "Liveness":
        """The executor said something new, or a round started."""

        return replace(self, last_progress_at=now)

    def beat(self, now: float, seq: int) -> "Liveness | None":
        """Fold a worker beat; ``None`` when the sequence is not increasing.

        The sequence is the worker's own counter.  Time alone cannot identify
        "a new beat" (two beats of one probe share an ``at``), so a stale or
        replayed number must not extend liveness.
        """

        if not isinstance(seq, int) or isinstance(seq, bool):
            raise ValueError("beat sequence must be an integer")
        if seq <= self.beat_seq:
            return None
        return replace(self, last_beat_at=now, beat_seq=seq)

    # -- durability --------------------------------------------------------

    def to_dict(self) -> dict[str, Any]:
        return {
            "last_contact_at": self.last_contact_at,
            "last_progress_at": self.last_progress_at,
            "last_beat_at": self.last_beat_at,
            "beat_seq": self.beat_seq,
            "contact_misses": self.contact_misses,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any] | None) -> "Liveness":
        if not isinstance(data, Mapping):
            return cls()

        def _clock(name: str) -> float | None:
            value = data.get(name)
            if value is None:
                return None
            try:
                number = float(value)
            except (TypeError, ValueError):
                return None
            return number if number > 0 else None

        seq = data.get("beat_seq", 0)
        misses = data.get("contact_misses", 0)
        return cls(
            last_contact_at=_clock("last_contact_at"),
            last_progress_at=_clock("last_progress_at"),
            last_beat_at=_clock("last_beat_at"),
            beat_seq=int(seq) if isinstance(seq, (int, float)) else 0,
            contact_misses=int(misses) if isinstance(misses, (int, float)) else 0,
        )


def beat_live(
    last_beat: float | None,
    now: float,
    policy: HeartbeatPolicy,
) -> bool:
    """Is the worker's own clock fresh enough to prove the process runs?"""

    if last_beat is None:
        return False
    return (now - last_beat) <= policy.beat_live_s


def progress_overdue(
    last_progress: float | None,
    last_beat: float | None,
    now: float,
    policy: HeartbeatPolicy,
    *,
    started: bool = True,
) -> bool:
    """No new progress for longer than the reminder window, and no live beat.

    ``started=False`` means the executor is still queued (dispatched, first
    observed as ``raw_status == "submitted"``) and has not begun work.  Queue
    time is not evidence of a stuck worker, so the verdict is False instead of
    anchoring the clock at dispatch: anchoring would still fire the reminder
    while the executor is only waiting in line, before any work existed to
    judge.  The caller stamps a fresh progress time when ``working`` is first
    seen, so the window starts exactly at the start of execution.
    """

    if not started:
        return False
    if last_progress is None:
        return False
    if beat_live(last_beat, now, policy):
        return False
    return (now - last_progress) > policy.progress_warn_after_s


def progress_stalled(
    last_progress: float | None,
    last_beat: float | None,
    now: float,
    policy: HeartbeatPolicy,
    *,
    started: bool = True,
) -> bool:
    """No new progress past the stall threshold, and no live beat.

    Contact is absent from the signature on purpose: a bridge that keeps
    answering must never clear this verdict.  ``started=False`` (queued, no
    ``working`` observed yet) returns False for the same reason as
    :func:`progress_overdue`: time spent waiting for the executor to start is
    not stall; the clock begins when the executor is first seen ``working``.
    """

    if not started:
        return False
    if last_progress is None:
        return False
    if beat_live(last_beat, now, policy):
        return False
    return (now - last_progress) > policy.stall_after_s


@dataclass
class Heartbeat:
    """Per-ticket last-beat bookkeeping (the original beat-only board)."""

    policy: HeartbeatPolicy = field(default_factory=HeartbeatPolicy)
    beats: dict[str, float] = field(default_factory=dict)

    def beat(self, ticket_id: str, now: float) -> None:
        self.beats[ticket_id] = now

    def last(self, ticket_id: str) -> float | None:
        return self.beats.get(ticket_id)

    def stalled(self, ticket_id: str, now: float) -> bool:
        return stalled(self.beats.get(ticket_id), now, self.policy)

    def forget(self, ticket_id: str) -> None:
        self.beats.pop(ticket_id, None)
