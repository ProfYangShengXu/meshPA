"""Shadow comparison: replay the ledger with the new state logic, change nothing.

Architecture review section 9, "影子计算" row:

    新状态逻辑只计算，不派发，不发通知。对比旧结果。
    能解释所有取消与待答差异。失败则停用新计算并保留样本。

This module is the *comparison* half of that row.  It is a pure function: it
receives the persisted (old) ticket snapshots, the journal records and the
snapshot that :func:`xys_superagent.core.rebuild.rebuild` computed from those
same records, and returns a diff.  It has no clock, no I/O and no writes; the
caller decides where to render the result.

Why a separate module instead of "run rebuild in the loop": in shadow mode the
new computation is allowed to be wrong.  Keeping it out of ``Loop`` is what
makes "停用新计算" a process decision (stop this reader) instead of a code
change.  The two rules this module encodes:

* **strict keys only** -- a ticket, a bridge task and a receipt are linked by
  explicit identifiers (``id``/``key``/``source_id+external_id``/
  ``assignment``/``ticket_id``).  A title or a summary is never a join key, so
  an event without a key is reported as ``未匹配`` instead of being merged into
  the most similar ticket.
* **every cancellation / awaiting-answer difference needs a cause** -- the diff
  carries the record key that explains it.  A difference in those two
  categories with no such record is a *failed* shadow, not a cosmetic warning;
  the caller must stop the new computation and keep the sample.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

from .rebuild import CANCEL_FLAGS, CANCEL_KINDS, Snapshot
from .stage import stage_of
from .ticket import Ticket
from .types import Stage

#: A difference in one of these categories is what section 9 makes a gate.
CANCEL = "cancel"
AWAITING_ANSWER = "awaiting_answer"
STAGE = "stage"
OTHER = "other"
GATE_CATEGORIES = frozenset({CANCEL, AWAITING_ANSWER})

#: Record kinds that are evidence of a bridge/executor exchange.  The list is
#: deliberately explicit: a new kind unknown to this reader is not silently
#: treated as a receipt, because that is how a title would sneak in as a key.
RECEIPT_KINDS = frozenset(
    {
        "context_message",
        "answer_forwarding",
        "answer_forward_failed",
        "answer_refused",
        "answer_ambiguous",
        "blocked_report",
        "executor_error",
        "stall",
        "cancel",
        "cancel_request",
        "cancelled",
        "cancellation",
    }
)


@dataclass(frozen=True)
class Difference:
    """One field where the old snapshot and the new computation disagree."""

    ticket_id: str
    field: str
    old: Any
    new: Any
    category: str
    explanation: str = ""
    evidence: tuple[str, ...] = ()

    @property
    def explained(self) -> bool:
        return bool(self.explanation.strip())

    def to_dict(self) -> dict[str, Any]:
        return {
            "ticket_id": self.ticket_id,
            "field": self.field,
            "old": _jsonable(self.old),
            "new": _jsonable(self.new),
            "category": self.category,
            "explained": self.explained,
            "explanation": self.explanation,
            "evidence": list(self.evidence),
        }


@dataclass(frozen=True)
class TicketDiff:
    ticket_id: str
    old_stage: Stage
    new_stage: Stage
    differences: tuple[Difference, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "ticket_id": self.ticket_id,
            "old_stage": self.old_stage.value,
            "new_stage": self.new_stage.value,
            "differences": [item.to_dict() for item in self.differences],
        }


@dataclass(frozen=True)
class ShadowComparison:
    """The whole answer to "what would change if the new logic were adopted?"."""

    old_count: int
    new_count: int
    #: Present on one side only.  Never silently paired by title.
    only_old: tuple[str, ...] = ()
    only_new: tuple[str, ...] = ()
    tickets: tuple[TicketDiff, ...] = ()
    #: Differences in the §9 gate categories with no causal record.
    unexplained: tuple[Difference, ...] = ()
    #: Non-gate differences with no causal record (reported, not a gate).
    warnings: tuple[Difference, ...] = ()
    #: Ids mentioned by cancellation records that have no ticket on either side.
    orphan_cancellations: tuple[str, ...] = ()

    @property
    def differences(self) -> tuple[Difference, ...]:
        return tuple(item for ticket in self.tickets for item in ticket.differences)

    @property
    def failed(self) -> bool:
        """Section 9 failure: a gate difference that cannot be explained."""

        return bool(self.unexplained or self.only_old or self.only_new)

    def by_category(self, category: str) -> tuple[Difference, ...]:
        return tuple(item for item in self.differences if item.category == category)

    def summary(self) -> dict[str, int]:
        counts = {CANCEL: 0, AWAITING_ANSWER: 0, STAGE: 0, OTHER: 0}
        for item in self.differences:
            counts[item.category] += 1
        counts["unexplained"] = len(self.unexplained)
        counts["warnings"] = len(self.warnings)
        counts["only_old"] = len(self.only_old)
        counts["only_new"] = len(self.only_new)
        return counts

    def to_dict(self) -> dict[str, Any]:
        return {
            "old_count": self.old_count,
            "new_count": self.new_count,
            "only_old": list(self.only_old),
            "only_new": list(self.only_new),
            "summary": self.summary(),
            "failed": self.failed,
            "tickets": [item.to_dict() for item in self.tickets],
            "unexplained": [item.to_dict() for item in self.unexplained],
            "warnings": [item.to_dict() for item in self.warnings],
            "orphan_cancellations": list(self.orphan_cancellations),
        }


# -- record index -----------------------------------------------------------------


@dataclass
class _Index:
    """Everything the explainers need, built once from the journal."""

    by_ticket: dict[str, list[Any]] = field(default_factory=dict)
    snapshots: dict[str, list[Any]] = field(default_factory=dict)
    cancels: dict[str, list[Any]] = field(default_factory=dict)
    receipts: dict[str, list[Any]] = field(default_factory=dict)
    cancel_ids: set[str] = field(default_factory=set)


def _payload(record: Any) -> Mapping[str, Any]:
    payload = getattr(record, "payload", None)
    return payload if isinstance(payload, Mapping) else {}


def _cancel_ids(payload: Mapping[str, Any]) -> list[str]:
    """Identifiers named by one cancellation record (strict keys only)."""

    found: list[str] = []
    for name in ("ticket_id", "id", "key", "ticket_key", "cancelled_key"):
        value = payload.get(name)
        if isinstance(value, str) and value:
            found.append(value)
    for name in ("keys", "cancelled_keys"):
        for value in payload.get(name, ()) or ():
            if isinstance(value, str) and value:
                found.append(value)
    return found


def _index(records: Iterable[Any]) -> _Index:
    index = _Index()
    for record in records:
        kind = getattr(record, "kind", "")
        payload = _payload(record)
        key = str(getattr(record, "key", ""))

        if kind == "ticket" and "id" in payload:
            index.snapshots.setdefault(str(payload["id"]), []).append(record)
        for item in payload.get("tickets", ()) or ():
            if isinstance(item, Mapping) and "id" in item:
                index.snapshots.setdefault(str(item["id"]), []).append(record)

        ticket_id = payload.get("ticket_id")
        if isinstance(ticket_id, str) and ticket_id:
            index.by_ticket.setdefault(ticket_id, []).append(record)
            if kind in RECEIPT_KINDS:
                index.receipts.setdefault(ticket_id, []).append(record)

        if kind in CANCEL_KINDS:
            ids = _cancel_ids(payload)
            for name in ids:
                index.cancels.setdefault(name, []).append(record)
                index.cancel_ids.add(name)
    return index


# -- explanations -----------------------------------------------------------------


def _keys(records: Iterable[Any], limit: int = 3) -> tuple[str, ...]:
    keys = [str(getattr(record, "key", "")) for record in records]
    return tuple(dict.fromkeys(item for item in keys if item))[:limit]


def _last(records: Iterable[Any]) -> Any | None:
    found = list(records)
    return found[-1] if found else None


def _cancelled(ticket: Ticket, raw: Mapping[str, Any] | None) -> bool:
    if raw is not None:
        for flag in CANCEL_FLAGS:
            if raw.get(flag):
                return True
    return bool(ticket.done and ticket.blocked_reason == "cancelled")


def _explain_cancel(
    ticket_id: str, old: Ticket, new: Ticket, index: _Index, raw: Mapping[str, Any] | None
) -> tuple[str, tuple[str, ...]]:
    records = index.cancels.get(ticket_id, [])
    if records:
        last = records[-1]
        return (
            f"新逻辑按显式取消记录 kind={getattr(last, 'kind', '')!r} "
            "把该票置为终态（取消粘滞）；旧快照仍是取消前状态",
            _keys(records),
        )
    snapshot_records = index.snapshots.get(ticket_id, [])
    flagged = [
        record
        for record in snapshot_records
        if any(
            item.get(flag)
            for item in _tickets_in(record)
            if str(item.get("id", "")) == ticket_id
            for flag in CANCEL_FLAGS
        )
    ]
    if flagged:
        return (
            "快照携带 cancelled/cancel_requested 标记，新逻辑据此置终态；"
            "旧快照的字段未同步该标记",
            _keys(flagged),
        )
    return "", ()


def _tickets_in(record: Any) -> list[Mapping[str, Any]]:
    payload = _payload(record)
    if "id" in payload and isinstance(payload.get("id"), str):
        return [payload]
    return [
        item
        for item in payload.get("tickets", ()) or ()
        if isinstance(item, Mapping)
    ]


def _explain_awaiting(
    ticket_id: str, field_name: str, old: Ticket, new: Ticket, index: _Index
) -> tuple[str, tuple[str, ...]]:
    receipts = index.receipts.get(ticket_id, [])
    if not receipts:
        return "", ()

    if field_name == "stage":
        return (
            "待答字段（pending_question / answered_since_report）在新逻辑里变化，"
            "stage_of 因此换行；逐字段原因见同票的其他差异",
            _keys(receipts, limit=1),
        )

    if field_name == "answer_unconfirmed" and new.answer_unconfirmed:
        intents = [
            record
            for record in receipts
            if getattr(record, "kind", "") in ("answer_forwarding", "answer_forward_failed")
        ]
        if intents:
            return (
                "新逻辑见到回答投递意图/失败记录，按窗口 3 保留问题并标记"
                "“已发未确认”；旧快照没有该标记",
                _keys(intents),
            )
        legacy = [
            record
            for record in receipts
            if getattr(record, "kind", "") == "context_message"
            and _payload(record).get("delivered") is None
            and "had_question" not in _payload(record)
        ]
        if legacy:
            return (
                "旧版 context_message 缺 had_question 键，新逻辑按保守默认 True "
                "视为“可能含未确认回答”，不能证明回答已送达",
                _keys(legacy),
            )
        return "", ()

    if field_name == "pending_question":
        if old.pending_question and not new.pending_question:
            confirmed = [
                record
                for record in receipts
                if getattr(record, "kind", "") == "context_message"
                and _payload(record).get("delivered") is True
            ]
            if confirmed:
                return (
                    "新逻辑见到 delivered=True 的 context_message，确认回答已送达，"
                    "才清空问题",
                    _keys(confirmed),
                )
        if not old.pending_question and new.pending_question:
            waiting = [
                record
                for record in index.snapshots.get(ticket_id, [])
                for item in _tickets_in(record)
                if str(item.get("id", "")) == ticket_id
                and (item.get("last_report") or {}).get("status") == "waiting"
            ]
            if waiting:
                return (
                    "新逻辑从快照的 last_report=waiting 恢复出未回答问题；"
                    "旧结果丢了该字段",
                    _keys(waiting),
                )
        return "", ()

    if field_name == "answered_since_report":
        confirmed = [
            record
            for record in receipts
            if getattr(record, "kind", "") == "context_message"
            and _payload(record).get("delivered") is True
        ]
        if confirmed:
            return (
                "delivered=True 的 context_message 把 answered_since_report 置真；"
                "旧快照仍是旧值",
                _keys(confirmed),
            )
        return "", ()

    return "", ()


def _explain_stage(
    ticket_id: str, old_stage: Stage, new_stage: Stage, index: _Index
) -> tuple[str, tuple[str, ...]]:
    snapshots = index.snapshots.get(ticket_id, [])
    if snapshots:
        return (
            "两侧取自同一批快照但字段不同（见同票的字段差异），stage_of 因此换行",
            _keys(snapshots, limit=1),
        )
    return "", ()


def _explain_other(
    ticket_id: str, index: _Index
) -> tuple[str, tuple[str, ...]]:
    receipts = index.receipts.get(ticket_id, []) or index.by_ticket.get(ticket_id, [])
    if receipts:
        return (
            "差异由该票的账本记录产生（见证据），未按标题或摘要做任何合并",
            _keys(receipts, limit=2),
        )
    return "", ()


# -- comparison ----------------------------------------------------------------


def _field_category(field_name: str, old: Ticket, new: Ticket) -> str:
    if field_name == "cancelled":
        return CANCEL
    if field_name in ("pending_question", "answer_unconfirmed", "answered_since_report"):
        return AWAITING_ANSWER
    if field_name == "stage":
        return STAGE
    return OTHER


_FIELDS = (
    "cancelled",
    "stage",
    "pending_question",
    "answer_unconfirmed",
    "answered_since_report",
    "assignment",
    "rounds",
    "done",
    "blocked_reason",
)


def compare(
    old_tickets: Mapping[str, Ticket],
    new_snapshot: Snapshot,
    records: Iterable[Any],
    *,
    old_raw: Mapping[str, Mapping[str, Any]] | None = None,
) -> ShadowComparison:
    """Diff the persisted state against the rebuild, explaining every change.

    ``old_tickets`` is the materialised ``tickets`` table (the old result).
    ``new_snapshot`` is :func:`xys_superagent.core.rebuild.rebuild` over the
    same journal.  ``old_raw`` keeps the raw payloads so a legacy
    ``cancelled``/``cancel_requested`` flag is still visible.
    """

    record_list = list(records)
    index = _index(record_list)
    raw_map = dict(old_raw or {})

    old_ids = set(old_tickets)
    new_ids = set(new_snapshot.tickets)
    only_old = tuple(sorted(old_ids - new_ids))
    only_new = tuple(sorted(new_ids - old_ids))

    ticket_diffs: list[TicketDiff] = []
    unexplained: list[Difference] = []
    warnings: list[Difference] = []

    for ticket_id in sorted(old_ids & new_ids):
        old = old_tickets[ticket_id]
        new = new_snapshot.tickets[ticket_id]
        raw = raw_map.get(ticket_id)
        old_stage = stage_of(old.snapshot())
        new_stage = stage_of(new.snapshot())
        differences: list[Difference] = []

        values: dict[str, tuple[Any, Any]] = {
            "cancelled": (_cancelled(old, raw), _cancelled(new, None)),
            "stage": (old_stage, new_stage),
            "pending_question": (old.pending_question, new.pending_question),
            "answer_unconfirmed": (old.answer_unconfirmed, new.answer_unconfirmed),
            "answered_since_report": (
                old.answered_since_report,
                new.answered_since_report,
            ),
            "assignment": (old.assignment, new.assignment),
            "rounds": (old.rounds, new.rounds),
            "done": (old.done, new.done),
            "blocked_reason": (old.blocked_reason, new.blocked_reason),
        }

        cancels = values["cancelled"][0] != values["cancelled"][1]
        awaiting_moved = any(
            values[name][0] != values[name][1]
            for name in ("pending_question", "answer_unconfirmed", "answered_since_report")
        )
        for field_name in _FIELDS:
            old_value, new_value = values[field_name]
            if field_name == "stage":
                old_value = old_stage.value
                new_value = new_stage.value
            if old_value == new_value:
                continue
            # A cancellation already explains a moved done/blocked_reason; do
            # not report the same event three times under three names.
            if cancels and field_name in (
                "done",
                "blocked_reason",
                "stage",
                "assignment",
            ):
                continue
            category = _field_category(field_name, old, new)
            if category == STAGE and awaiting_moved:
                category = AWAITING_ANSWER
            if category == CANCEL:
                explanation, evidence = _explain_cancel(ticket_id, old, new, index, raw)
            elif category == AWAITING_ANSWER:
                explanation, evidence = _explain_awaiting(
                    ticket_id, field_name, old, new, index
                )
            elif category == STAGE:
                explanation, evidence = _explain_stage(
                    ticket_id, old_stage, new_stage, index
                )
            else:
                explanation, evidence = _explain_other(ticket_id, index)
            difference = Difference(
                ticket_id=ticket_id,
                field=field_name,
                old=old_value,
                new=new_value,
                category=category,
                explanation=explanation,
                evidence=evidence,
            )
            differences.append(difference)
            if not difference.explained:
                if category in GATE_CATEGORIES:
                    unexplained.append(difference)
                else:
                    warnings.append(difference)

        if differences:
            ticket_diffs.append(
                TicketDiff(
                    ticket_id=ticket_id,
                    old_stage=old_stage,
                    new_stage=new_stage,
                    differences=tuple(differences),
                )
            )

    known_identifiers = old_ids | new_ids | {
        ticket.key for ticket in old_tickets.values()
    } | {ticket.key for ticket in new_snapshot.tickets.values()}
    return ShadowComparison(
        old_count=len(old_tickets),
        new_count=len(new_snapshot.tickets),
        only_old=only_old,
        only_new=only_new,
        tickets=tuple(ticket_diffs),
        unexplained=tuple(unexplained),
        warnings=tuple(warnings),
        orphan_cancellations=tuple(
            sorted(identifier for identifier in index.cancel_ids if identifier not in known_identifiers)
        ),
    )


def _jsonable(value: Any) -> Any:
    if isinstance(value, Stage):
        return value.value
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return repr(value)


__all__ = [
    "AWAITING_ANSWER",
    "CANCEL",
    "GATE_CATEGORIES",
    "OTHER",
    "RECEIPT_KINDS",
    "STAGE",
    "Difference",
    "ShadowComparison",
    "TicketDiff",
    "compare",
]
