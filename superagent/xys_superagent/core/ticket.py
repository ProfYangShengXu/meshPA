"""Ticket and Mandate: what the work is, and how far it may reach.

The mandate is the structural answer to "it changed one more file than asked".
A request that reaches outside ``scope_paths`` is not refused by a sentence in
a prompt; it is refused because the ticket does not contain it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping

from .heartbeat import Liveness
from .types import (
    REPORT_BLOCKED,
    REPORT_FAILED,
    REPORT_OUT_OF_SCOPE,
    REPORT_READY,
    REPORT_WAITING,
    Report,
    Snapshot,
    Stage,
    TicketView,
)


def _normalise_path(path: str) -> tuple[bool, tuple[str, ...]] | None:
    """Lexically normalise a workspace-relative path.

    Returns ``(is_absolute, parts)`` or ``None`` when the path is not a
    well-formed, non-escaping path.  ``..`` that would climb above the root is
    rejected rather than resolved: a mandate must not be talked out of its
    boundary by a path string.
    """

    if not isinstance(path, str) or "\x00" in path:
        return None
    raw = path.replace("\\", "/")
    is_absolute = raw.startswith("/")
    parts: list[str] = []
    for segment in raw.split("/"):
        if segment in ("", "."):
            continue
        if segment == "..":
            if not parts:
                return None
            parts.pop()
        else:
            parts.append(segment)
    return (is_absolute, tuple(parts))


def covers_path(scope: str, path: str) -> bool:
    """True when ``path`` is ``scope`` or lives underneath it.

    An empty scope (``""`` or ``"."``) covers the whole workspace.  A path
    escape, a different absolute root or a sibling with a shared prefix
    (``src/a`` vs ``src/ab``) does not.
    """

    if not isinstance(scope, str) or scope == "":
        # An empty string is ambiguous; only "." and real paths are scopes.
        return False
    scope_norm = _normalise_path(scope)
    path_norm = _normalise_path(path)
    if scope_norm is None or path_norm is None:
        return False
    scope_abs, scope_parts = scope_norm
    path_abs, path_parts = path_norm
    if not scope_parts:
        return True
    if scope_abs != path_abs:
        return False
    return path_parts[: len(scope_parts)] == scope_parts


@dataclass(frozen=True)
class Mandate:
    """The boundary inside which a ticket may act."""

    scope_paths: tuple[str, ...] = ()
    allowed_actions: frozenset[str] = field(
        default_factory=lambda: frozenset({"read", "write", "commit", "test"})
    )
    max_rounds: int = 3
    stop_conditions: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.max_rounds < 1:
            raise ValueError("mandate.max_rounds must be >= 1")
        for scope in self.scope_paths:
            if not isinstance(scope, str) or not scope.strip():
                raise ValueError(
                    "mandate.scope_paths entries must be non-empty strings; "
                    "use '.' for the whole workspace"
                )

    def accepts(self, action: str, path: str) -> bool:
        """May this ticket perform ``action`` on ``path``?"""

        if not isinstance(action, str) or action not in self.allowed_actions:
            return False
        if not isinstance(path, str):
            return False
        if not self.scope_paths:
            return False
        return any(covers_path(scope, path) for scope in self.scope_paths)

    def to_dict(self) -> dict[str, Any]:
        return {
            "scope_paths": list(self.scope_paths),
            "allowed_actions": sorted(self.allowed_actions),
            "max_rounds": self.max_rounds,
            "stop_conditions": list(self.stop_conditions),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Mandate":
        return cls(
            scope_paths=tuple(str(p) for p in data.get("scope_paths", ())),
            allowed_actions=frozenset(str(a) for a in data.get("allowed_actions", ())),
            max_rounds=int(data.get("max_rounds", 3)),
            stop_conditions=tuple(str(s) for s in data.get("stop_conditions", ())),
        )


def _same_finding(current: Report | None, incoming: Report) -> bool:
    """True when two reports say the same thing about the work.

    ``at`` is deliberately excluded: it is when the probe ran, not what the
    executor found.  A notification key built on it would change every pass.
    """

    if current is None:
        return False
    return (
        current.status == incoming.status
        and current.summary == incoming.summary
        and current.requested_action == incoming.requested_action
        and current.requested_path == incoming.requested_path
    )


@dataclass
class Ticket:
    """One unit of work, with its boundary and its current stage."""

    id: str
    key: str
    source_id: str
    external_id: str
    workspace: str
    mandate: Mandate
    work_summary: str = ""
    thread: str = ""
    created_at: float = 0.0
    stage: Stage = Stage.QUEUED
    assignment: str | None = None
    rounds: int = 0
    last_report: Report | None = None
    #: How many reports this ticket has folded in.  A monotonic revision, not a
    #: clock reading: two reports can share an ``at`` (the default is 0.0) and
    #: a handback synthesises one, so time cannot identify "which report".  The
    #: notification key needs a revision that survives a replay, and this is it.
    report_seq: int = 0
    pending_question: str | None = None
    #: 1-based position this ticket was shown under when two or more questions
    #: in one thread made a bare reply ambiguous.  0 means "not on a numbering
    #: the person was asked about".  It is persisted with the ticket, so a
    #: restart still maps "2" to the question that was listed second.  The
    #: ledger snapshot is the record: a crash before settlement loses the
    #: numbering and the person is asked again instead of the reply being
    #: guessed onto the wrong ticket.
    answer_rank: int = 0
    answered_since_report: bool = True
    assignment_done: bool = False
    #: A replay found evidence that an answer was sent (or was about to be)
    #: but no durable confirmation that the executor received it.  The
    #: question is kept and this flag asks a person to check the bridge, so a
    #: restart never "pretends" the answer landed.  Cleared by a confirmed
    #: delivery.
    answer_unconfirmed: bool = False
    background_running: bool = False
    undelivered: bool = False
    retry_at: float = 0.0
    retry_attempts: int = 0
    #: The three clocks of review §4.4, kept apart: contact (the RPC came
    #: back), progress (something new happened), beat (the worker says it is
    #: alive).  Persisted with the ticket, so a restart resumes the same
    #: windows instead of starting them over.
    liveness: Liveness = field(default_factory=Liveness)
    #: When the executor was first observed actually running (``working`` or
    #: another non-``submitted`` raw state).  0 means "not started yet".
    started_at: float = 0.0
    #: When the executor was first observed queued (``raw_status ==
    #: "submitted"").  0 means no explicit queue evidence was ever seen, so a
    #: legacy executor without a raw state keeps the old stall behaviour.
    queued_at: float = 0.0
    #: One-shot alarm flags.  A flag that is already set must not produce a
    #: second ledger row (or a second notice) for the same episode; clearing it
    #: is what earns the single recovery row.
    progress_alarm: bool = False
    bridge_alarm: bool = False
    handbacks: int = 0
    stalled: bool = False
    done: bool = False
    #: How many times a person's message has resumed this ended ticket under
    #: its original Mandate, and when it last happened.  ``rounds`` is never
    #: reset by a resume: it is the mandate's budget, not an episode counter.
    resume_count: int = 0
    resumed_at: float = 0.0
    #: Messages that resumed the ticket, appended as new input for the next
    #: round's prompt.  Persisted in the ticket snapshot so a restart keeps
    #: both the audit trail and the input area.
    resume_inputs: tuple[str, ...] = ()
    blocked_reason: str = ""
    waited_since: float = 0.0
    #: Capability ids this ticket needs.  Optional: an empty tuple means the
    #: request declared no capability, so admission has nothing to check.
    needs: tuple[str, ...] = ()
    #: The executor this ticket was designated for; kept next to ``needs`` so
    #: the grant that was checked can be audited later.
    executor: str = ""
    #: §19 profile/agent selection requested by the event.  Empty means the
    #: host's configured default; the resolved revision and binding are
    #: recorded in the ledger, not inferred from these strings.
    profile: str = ""
    agent: str = ""

    def __post_init__(self) -> None:
        if isinstance(self.needs, str) or not isinstance(self.needs, (list, tuple)):
            raise ValueError("ticket.needs must be a list of capability ids")
        self.needs = tuple(self.needs)
        for need in self.needs:
            if not isinstance(need, str) or not need.strip():
                raise ValueError("ticket.needs entries must be non-empty strings")
        if not isinstance(self.executor, str):
            raise ValueError("ticket.executor must be a string")
        if not isinstance(self.profile, str):
            raise ValueError("ticket.profile must be a string")
        if not isinstance(self.agent, str):
            raise ValueError("ticket.agent must be a string")
        if int(self.answer_rank) < 0:
            raise ValueError("ticket.answer_rank must be >= 0")
        if int(self.resume_count) < 0:
            raise ValueError("ticket.resume_count must be >= 0")
        if isinstance(self.resume_inputs, str) or not isinstance(
            self.resume_inputs, (list, tuple)
        ):
            raise ValueError("ticket.resume_inputs must be a list of strings")
        self.resume_inputs = tuple(str(item) for item in self.resume_inputs)

    # -- boundary ---------------------------------------------------------

    def accepts(self, action: str, path: str) -> bool:
        return self.mandate.accepts(action, path)

    def may_start_round(self) -> bool:
        return self.rounds < self.mandate.max_rounds

    # -- the three clocks --------------------------------------------------

    @property
    def last_contact_at(self) -> float | None:
        """When the bridge last answered.  Never a progress or stall signal."""

        return self.liveness.last_contact_at

    @property
    def last_progress_at(self) -> float | None:
        """When the work last showed something new.  The stall clock."""

        return self.liveness.last_progress_at

    @property
    def last_beat_at(self) -> float | None:
        """When the worker last reported that it is alive.  Liveness only."""

        return self.liveness.last_beat_at

    @property
    def has_started(self) -> bool:
        """True when the progress clock is running for this attempt.

        A ticket explicitly observed queued (``raw_status == "submitted"``)
        stays unstarted until ``note_report`` sees execution begin (usually
        ``raw_status == "working"``), so queued time never counts as stall.
        A legacy executor that never reports a raw state has no queue evidence
        and keeps the previous behaviour (started at dispatch).
        """

        return self.started_at > 0.0 or self.queued_at <= 0.0

    # -- state transitions -------------------------------------------------

    def begin_round(self, assignment: str, now: float) -> None:
        self.rounds += 1
        self.assignment = assignment
        self.undelivered = False
        self.retry_at = 0.0
        self.retry_attempts = 0
        self.assignment_done = False
        self.started_at = 0.0
        self.queued_at = 0.0
        # The hand-off was confirmed (contact) and a new attempt is a new
        # starting point for the progress window; neither may inherit the age
        # of the previous round.
        self.liveness = self.liveness.contacted(now).progressed(now)
        self.stalled = False
        self.progress_alarm = False
        self.bridge_alarm = False

    def mark_undelivered(self, now: float, base_delay: float = 2.0) -> None:
        self.undelivered = True
        self.retry_attempts += 1
        delay = min(60.0, base_delay * (2 ** (self.retry_attempts - 1)))
        self.retry_at = now + delay

    def note_report(self, report: Report, now: float) -> None:
        """Fold an executor report into the ticket.

        ``out_of_scope`` never reaches this method: the loop records it as a
        handback instead, because a handback is not a state of the work.
        """

        if report.status == REPORT_OUT_OF_SCOPE:
            raise ValueError("out_of_scope must be handled as a handback")
        # The loop probes every pass and an executor may keep answering the same
        # state, so a report is only a new revision when what it *says* changes.
        # ``at`` is the probe time, not the report's identity: bumping on it
        # would make the notification key change on every pass.
        #
        # "Says something new" is the definition of progress (review §4.4,
        # row 3): a changed finding, or a block committed (``segments_done``
        # grew) even while the summary stays the same.  A repeated identical
        # report is contact, and contact is handled by the caller, never here.
        raw = (report.raw_status or "").strip()
        started_now = False
        if raw == "submitted":
            if self.queued_at <= 0.0 and self.started_at <= 0.0:
                self.queued_at = now
        elif raw and self.started_at <= 0.0:
            # First evidence that execution actually began.  The progress
            # clock starts here, not at dispatch/queue time.
            self.started_at = now
            started_now = True
        previous = self.last_report
        new_finding = not _same_finding(previous, report)
        grew = report.segments_done > (previous.segments_done if previous else 0)
        if new_finding or grew:
            self.report_seq += 1
            self.liveness = self.liveness.progressed(now)
        if started_now:
            # ``submitted`` -> ``working`` may carry the same finding text, so
            # the progress clock is stamped explicitly when work begins.
            self.liveness = self.liveness.progressed(now)
        self.last_report = report
        self.background_running = report.background_running
        self.answered_since_report = False
        if report.status == REPORT_READY:
            self.assignment_done = True
        elif report.status in (REPORT_BLOCKED, REPORT_FAILED):
            self.assignment_done = True
            self.blocked_reason = report.summary
        elif report.status == REPORT_WAITING:
            self.assignment_done = True
            # ``waiting`` is the executor asking a question (A2A
            # ``input-required``).  The question travels in the report summary;
            # dropping it here is what made the waiting_answer stage
            # unreachable, so the notification for it could never fire.
            self.pending_question = report.summary or "执行者在等一个回答"

    def note_handback(self, report: Report) -> None:
        self.handbacks += 1
        self.report_seq += 1
        self.assignment_done = True
        self.assignment = None
        self.pending_question = None
        self.blocked_reason = report.summary or "out_of_scope"
        # A returned request must stop here: leaving the ticket merely
        # "unassigned" would put it back in the queue and dispatch it again.
        self.last_report = Report(
            status=REPORT_BLOCKED,
            summary=self.blocked_reason,
            requested_action=report.requested_action,
            requested_path=report.requested_path,
            at=report.at,
        )
        self.answered_since_report = False

    def snapshot(self, pending_assignment: bool = False) -> Snapshot:
        # The freshest word on background work is the last report; the flag on
        # the ticket is only a cache of it.  Reading the cache alone is how a
        # 40-minute compile gets reported as "waiting".
        background_running = self.background_running
        if self.last_report is not None:
            background_running = bool(self.last_report.background_running)
        return Snapshot(
            undelivered=self.undelivered,
            pending_question=self.pending_question,
            last_report_status=self.last_report.status if self.last_report else None,
            answered_since_report=self.answered_since_report,
            has_assignment=bool(self.assignment),
            pending_assignment=pending_assignment,
            assignment_done=self.assignment_done,
            background_running=background_running,
        )

    def refresh_stage(self, stage: Stage, now: float) -> None:
        if stage != self.stage:
            self.stage = stage
            if stage in (
                Stage.UNDELIVERED,
                Stage.WAITING_ANSWER,
                Stage.WAITING_REVIEW,
                Stage.BLOCKED,
            ):
                self.waited_since = now

    # -- projection for the panel ---------------------------------------------

    def waiting_on(self) -> str:
        if self.stage == Stage.UNDELIVERED:
            return f"重新投递（第 {self.retry_attempts} 次，{max(0.0, self.retry_at):.0f} 到期）"
        if self.stage == Stage.WAITING_ANSWER:
            return f"回答「{(self.pending_question or '')[:40]}」"
        if self.stage == Stage.WAITING_REVIEW:
            summary = self.last_report.summary if self.last_report else ""
            return f"审阅「{summary[:40]}」"
        if self.stage == Stage.BLOCKED:
            reason = self.blocked_reason or (
                self.last_report.summary if self.last_report else ""
            )
            return f"处理「{reason[:40]}」"
        return ""

    def view(self) -> TicketView:
        return TicketView(
            ticket_id=self.id,
            short_name=self.id,
            stage=self.stage,
            waiting_on=self.waiting_on(),
            command=f"xys_superagent ticket {self.id}",
            waited_since=self.waited_since,
        )

    # -- durability ------------------------------------------------------------

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "key": self.key,
            "source_id": self.source_id,
            "external_id": self.external_id,
            "workspace": self.workspace,
            "mandate": self.mandate.to_dict(),
            "work_summary": self.work_summary,
            "thread": self.thread,
            "created_at": self.created_at,
            "stage": self.stage.value,
            "assignment": self.assignment,
            "rounds": self.rounds,
            "report_seq": self.report_seq,
            "last_report": (
                {
                    "status": self.last_report.status,
                    "summary": self.last_report.summary,
                    "requested_action": self.last_report.requested_action,
                    "requested_path": self.last_report.requested_path,
                    "segments_done": self.last_report.segments_done,
                    "background_running": self.last_report.background_running,
                    "at": self.last_report.at,
                    "raw_status": self.last_report.raw_status,
                    "code": self.last_report.code,
                    "retryable": self.last_report.retryable,
                }
                if self.last_report
                else None
            ),
            "pending_question": self.pending_question,
            "answer_rank": self.answer_rank,
            "answered_since_report": self.answered_since_report,
            "assignment_done": self.assignment_done,
            "answer_unconfirmed": self.answer_unconfirmed,
            "background_running": self.background_running,
            "undelivered": self.undelivered,
            "retry_at": self.retry_at,
            "retry_attempts": self.retry_attempts,
            "liveness": self.liveness.to_dict(),
            "started_at": self.started_at,
            "queued_at": self.queued_at,
            "progress_alarm": self.progress_alarm,
            "bridge_alarm": self.bridge_alarm,
            # Old readers (and old ledgers) called the stall clock
            # ``heartbeat_at``.  It is still written under that name, now with
            # the progress value, so a replay or an older tool that only knows
            # the single clock keeps judging the same thing a stall.
            "heartbeat_at": self.liveness.last_progress_at or 0.0,
            "handbacks": self.handbacks,
            "stalled": self.stalled,
            "done": self.done,
            "resume_count": self.resume_count,
            "resumed_at": self.resumed_at,
            "resume_inputs": list(self.resume_inputs),
            "blocked_reason": self.blocked_reason,
            "waited_since": self.waited_since,
            "needs": list(self.needs),
            "executor": self.executor,
            "profile": self.profile,
            "agent": self.agent,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Ticket":
        report_data = data.get("last_report")
        report = (
            Report(
                status=str(report_data.get("status", "progress")),
                summary=str(report_data.get("summary", "")),
                requested_action=str(report_data.get("requested_action", "")),
                requested_path=str(report_data.get("requested_path", "")),
                segments_done=int(report_data.get("segments_done", 0)),
                background_running=bool(report_data.get("background_running", False)),
                at=float(report_data.get("at", 0.0)),
                raw_status=str(report_data.get("raw_status", "")),
                code=str(report_data.get("code", "") or ""),
                retryable=bool(report_data.get("retryable", False)),
            )
            if report_data
            else None
        )
        return cls(
            id=str(data["id"]),
            key=str(data["key"]),
            source_id=str(data["source_id"]),
            external_id=str(data["external_id"]),
            workspace=str(data["workspace"]),
            mandate=Mandate.from_dict(data.get("mandate", {})),
            work_summary=str(data.get("work_summary", "")),
            thread=str(data.get("thread", "")),
            created_at=float(data.get("created_at", 0.0)),
            stage=Stage(str(data.get("stage", Stage.QUEUED.value))),
            assignment=data.get("assignment"),
            rounds=int(data.get("rounds", 0)),
            last_report=report,
            report_seq=int(data.get("report_seq", 0)),
            pending_question=data.get("pending_question"),
            answer_rank=int(data.get("answer_rank", 0) or 0),
            answered_since_report=bool(data.get("answered_since_report", True)),
            assignment_done=bool(data.get("assignment_done", False)),
            answer_unconfirmed=bool(data.get("answer_unconfirmed", False)),
            background_running=bool(data.get("background_running", False)),
            undelivered=bool(data.get("undelivered", False)),
            retry_at=float(data.get("retry_at", 0.0)),
            retry_attempts=int(data.get("retry_attempts", 0)),
            liveness=_liveness_from(data),
            started_at=float(data.get("started_at", 0.0) or 0.0),
            queued_at=float(data.get("queued_at", 0.0) or 0.0),
            progress_alarm=bool(data.get("progress_alarm", False)),
            bridge_alarm=bool(data.get("bridge_alarm", False)),
            handbacks=int(data.get("handbacks", 0)),
            stalled=bool(data.get("stalled", False)),
            done=bool(data.get("done", False)),
            resume_count=int(data.get("resume_count", 0) or 0),
            resumed_at=float(data.get("resumed_at", 0.0) or 0.0),
            resume_inputs=tuple(
                str(item) for item in (data.get("resume_inputs", ()) or ())
            ),
            blocked_reason=str(data.get("blocked_reason", "")),
            waited_since=float(data.get("waited_since", 0.0)),
            needs=tuple(str(need) for need in _needs_from(data)),
            executor=str(data.get("executor", "") or ""),
            profile=str(data.get("profile", "") or ""),
            agent=str(data.get("agent", "") or ""),
        )


def _liveness_from(data: Mapping[str, Any]) -> Liveness:
    """Read the three clocks, migrating a ledger that only has one.

    A ticket written before the split carries ``heartbeat_at``.  That clock was
    the stall clock, so it becomes ``last_progress_at``; contact and beat stay
    unknown (``None``) instead of being invented.  An old ``0.0`` means "never
    recorded", which is queued, not stalled.
    """

    raw = data.get("liveness")
    if isinstance(raw, Mapping):
        return Liveness.from_dict(raw)
    legacy = data.get("heartbeat_at", 0.0)
    try:
        number = float(legacy)
    except (TypeError, ValueError):
        number = 0.0
    return Liveness(last_progress_at=number if number > 0 else None)


def _needs_from(data: Mapping[str, Any]) -> tuple[str, ...]:
    """Read ``needs`` from a persisted ticket without guessing a string apart."""

    raw = data.get("needs", ()) or ()
    if isinstance(raw, str) or not isinstance(raw, (list, tuple)):
        raise ValueError("ticket.needs must be a list of capability ids")
    return tuple(raw)
