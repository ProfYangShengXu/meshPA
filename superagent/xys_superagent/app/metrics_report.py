"""Wire the A20 metric definitions to the durable ledger.

``core/metrics.py`` decides *what* the numbers mean; this module only reads the
ledger and maps its records onto those definitions, so the definition can be
tested without SQLite and the reader can be tested without re-deriving a
formula.

Inputs used
-----------
* ``tickets`` -- decoded ticket payloads (``store.ticket_payloads()``).
* ``records`` -- the ordered record stream (``store.since(None)``).  Two kinds
  matter: ``context_message`` with ``delivered: true`` is one answered
  question (one human intervention), and ``usage`` is one settled model
  request with an exact ``amount_micros`` (or ``None`` = cost unknown).

Mapping (provisional where the ledger has no first-class field yet)
-------------------------------------------------------------------
* accepted      ``ticket.done`` is true.  The loop does not write acceptance
                yet, so today this is usually false -- the report says so
                instead of turning a missing record into a win.
* failed        last report status ``failed``/``blocked``, or the stage table
                put the ticket in ``blocked`` (settled without acceptance).
* open          everything else; it stays in the completion denominator.
* category      ``ticket.category`` when a writer provides one, else the
                workspace name, else ``未分类``.
* attempts      ``ticket.rounds`` (one round = one dispatch).
* intervention  delivered answers + ``ticket.handbacks``.  Automatic retries
                are *not* human interventions.  This is the substitute for
                human minutes and is labelled as such by the report.
* cost          usage records rolled up to ``parent_ticket_id or ticket_id``;
                duplicate ``(provider, request_id)`` rows collapse to one.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any, Iterable, Mapping

from ..core.metrics import (
    TaskMetrics,
    TaskOutcome,
    TaskState,
    build_task_metrics,
)
from ..core.types import Record

#: Report statuses the loop writes when an attempt ended without acceptance.
_FAILED_REPORT_STATUSES = frozenset({"failed", "blocked"})


def _as_mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _record_payload(record: Any) -> Mapping[str, Any]:
    if isinstance(record, Record):
        return record.payload
    if isinstance(record, Mapping):
        return _as_mapping(record.get("payload"))
    return {}


def _record_kind(record: Any) -> str:
    if isinstance(record, Record):
        return record.kind
    if isinstance(record, Mapping):
        return str(record.get("kind") or "")
    return ""


def _record_key(record: Any) -> str:
    if isinstance(record, Record):
        return str(record.key or "")
    if isinstance(record, Mapping):
        return str(record.get("key") or "")
    return ""


def _answer_counts(records: Iterable[Any]) -> dict[str, int]:
    """Delivered answers per ticket.  A forwarding intent is not an answer.

    The record key is the identity: a replayed ``context_message`` (the known
    duplicate path around a crash before the pass commits) must not count the
    same human answer twice.
    """

    counts: dict[str, int] = defaultdict(int)
    seen_keys: set[str] = set()
    for record in records:
        if _record_kind(record) != "context_message":
            continue
        key = _record_key(record)
        if key:
            if key in seen_keys:
                continue
            seen_keys.add(key)
        payload = _record_payload(record)
        if payload.get("delivered") is not True:
            continue
        ticket_id = str(payload.get("ticket_id") or "").strip()
        if ticket_id:
            counts[ticket_id] += 1
    return dict(counts)


def _usage_costs(records: Iterable[Any]) -> dict[str, dict[str, int]]:
    """Per-ticket cost buckets: ``micros / currency`` plus request counts.

    One ``request_id`` counted once, newest ``received_at`` wins.  The root is
    ``parent_ticket_id or ticket_id`` so retries and subtasks charge the
    ticket whose budget they consume.
    """

    seen: dict[tuple[str, str], tuple[float, Mapping[str, Any]]] = {}
    for record in records:
        if _record_kind(record) != "usage":
            continue
        payload = _record_payload(record)
        provider = str(payload.get("provider") or "")
        request_id = str(payload.get("request_id") or "")
        if not provider or not request_id:
            continue
        key = (provider, request_id)
        try:
            received = float(payload.get("received_at") or 0.0)
        except (TypeError, ValueError):
            received = 0.0
        current = seen.get(key)
        if current is None or current[0] <= received:
            seen[key] = (received, payload)

    costs: dict[str, dict[str, Any]] = {}
    for payload in (item[1] for item in seen.values()):
        root = str(payload.get("parent_ticket_id") or payload.get("ticket_id") or "")
        if not root:
            continue
        bucket = costs.setdefault(
            root, {"micros": 0, "currency": "", "requests": 0, "unknown": 0}
        )
        bucket["requests"] += 1
        amount = payload.get("amount_micros")
        if amount is None:
            bucket["unknown"] += 1
            continue
        try:
            micros = int(amount)
        except (TypeError, ValueError):
            bucket["unknown"] += 1
            continue
        if micros < 0:
            bucket["unknown"] += 1
            continue
        currency = str(payload.get("currency") or "")
        if not currency:
            bucket["unknown"] += 1
            continue
        if bucket["currency"] and bucket["currency"] != currency:
            raise ValueError(
                f"ticket {root} has usage in more than one currency: "
                f"{bucket['currency']} and {currency}"
            )
        bucket["currency"] = currency
        bucket["micros"] += micros
    return costs


def _task_state(payload: Mapping[str, Any]) -> TaskState:
    if payload.get("done"):
        return TaskState.ACCEPTED
    report = _as_mapping(payload.get("last_report"))
    status = str(report.get("status") or "")
    if status in _FAILED_REPORT_STATUSES:
        return TaskState.FAILED
    if str(payload.get("stage") or "") == "blocked":
        return TaskState.FAILED
    return TaskState.OPEN


def _category(payload: Mapping[str, Any]) -> str:
    for key in ("category", "workspace"):
        value = str(payload.get(key) or "").strip()
        if value:
            return value
    return "未分类"


def outcomes_from_ledger(
    tickets: Iterable[Mapping[str, Any]],
    records: Iterable[Any],
    *,
    start: float | None = None,
    end: float | None = None,
) -> list[TaskOutcome]:
    """One :class:`TaskOutcome` per ticket, plus the cost/answer roll-ups.

    ``start``/``end`` filter tickets by ``created_at``; they are epoch bounds
    supplied by the caller (the Shanghai day window is owned by the usage
    report, not duplicated here).
    """

    record_list = list(records)
    answers = _answer_counts(record_list)
    costs = _usage_costs(record_list)

    outcomes: list[TaskOutcome] = []
    used: set[str] = set()
    for payload in tickets:
        ticket_id = str(payload.get("id") or "").strip()
        if not ticket_id or ticket_id in used:
            continue
        try:
            created_at = float(payload.get("created_at") or 0.0)
        except (TypeError, ValueError):
            created_at = 0.0
        if start is not None and created_at < start:
            continue
        if end is not None and created_at >= end:
            continue
        used.add(ticket_id)
        try:
            attempts = int(payload.get("rounds") or 0)
        except (TypeError, ValueError):
            attempts = 0
        try:
            handbacks = int(payload.get("handbacks") or 0)
        except (TypeError, ValueError):
            handbacks = 0
        cost = costs.get(ticket_id, {})
        outcomes.append(
            TaskOutcome(
                ticket_id=ticket_id,
                category=_category(payload),
                state=_task_state(payload),
                execution_attempts=max(0, attempts),
                human_interventions=max(0, answers.get(ticket_id, 0) + handbacks),
                cost_micros=int(cost.get("micros") or 0),
                currency=str(cost.get("currency") or ""),
                cost_requests=int(cost.get("requests") or 0),
                unknown_cost_requests=int(cost.get("unknown") or 0),
            )
        )
    return outcomes


def ticket_snapshots(store: Any) -> list[Mapping[str, Any]]:
    """Latest ticket snapshot per id, using only ``StorePort`` reads.

    Prefers the adapter's ``ticket_payloads()`` helper when present; otherwise
    replays the record stream (a ``pass``/``batch`` payload carries the tickets
    it produced, and a ``ticket`` record carries one).  This keeps the metric
    reader working on an older ledger adapter without giving it a second
    schema of its own.
    """

    helper = getattr(store, "ticket_payloads", None)
    if callable(helper):
        return list(helper())

    latest: dict[str, Mapping[str, Any]] = {}
    for record in store.since(None):
        kind = _record_kind(record)
        payload = _record_payload(record)
        if kind in ("pass", "batch"):
            for item in payload.get("tickets", ()) or ():
                if isinstance(item, Mapping) and str(item.get("id") or "").strip():
                    latest[str(item["id"])] = item
        elif kind == "ticket":
            ticket_id = str(payload.get("id") or "").strip()
            if ticket_id:
                latest[ticket_id] = payload
    return list(latest.values())


def build_metrics_from_store(
    store: Any,
    *,
    start: float | None = None,
    end: float | None = None,
) -> TaskMetrics:
    """Read one ledger and return the A20 metrics.

    Uses only ``StorePort`` read helpers (``ticket_snapshots`` / ``since``), so
    it needs no schema of its own and cannot become a second writer.
    """

    outcomes = outcomes_from_ledger(
        ticket_snapshots(store), store.since(None), start=start, end=end
    )
    return build_task_metrics(outcomes)


__all__ = [
    "build_metrics_from_store",
    "outcomes_from_ledger",
    "ticket_snapshots",
]
