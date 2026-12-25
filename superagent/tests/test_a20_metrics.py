"""A20 · main metric and the four MCP layers (review §1:23, §5.2:189-196).

The three assertions from the work order:

* T-A20-1 ten tickets (3 with a repeated execution, 2 that needed a human
  answer) produce a main metric whose per-category subtotals reconcile with
  the total.
* T-A20-2 deleting the failed samples must change the completion rate; a run
  with zero accepted tasks is 0, never a green 100%.
* T-A20-3 retrieval and selection are reported from separate denominators and
  cannot stand in for each other.

Plus the two rules from the review: the numerator contains same-class failure
diagnosis time, and the intervention substitute is labelled as such (recording
real minutes switches the basis, mixing the two is refused).
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from xys_superagent.adapters.store_sqlite import SqliteStore
from xys_superagent.app.metrics_report import (
    build_metrics_from_store,
    outcomes_from_ledger,
    ticket_snapshots,
)
from xys_superagent.core.metrics import (
    BASIS_INTERVENTIONS,
    BASIS_MINUTES,
    DeliveryCase,
    InvocationCase,
    McpLayers,
    MetricsError,
    RetrievalCase,
    SelectionCase,
    TaskOutcome,
    TaskState,
    build_mcp_layers,
    build_task_metrics,
    render_mcp_layers,
    render_task_metrics,
)
from xys_superagent.core.ticket import Mandate, Ticket
from xys_superagent.core.types import Record, Report, Stage

USD = "USD"


def _ten_tickets() -> list[TaskOutcome]:
    """10 tickets: 8 accepted, 2 failed, 3 repeated executions, 2 human answers.

    * t00/t03/t05 were dispatched twice -> 3 duplicate executions.
    * t02/t06 needed a human answer -> 1 intervention each.
    * t04/t09 are same-class failures; their debug effort (3 and 1
      interventions) belongs in the numerator of their category.
    * 7 known USD requests (0.01 each), 3 unknown-cost requests.
    """

    specs = [
        # id, category, state, attempts, interventions, micros, requests, unknown
        ("t00", "parser", TaskState.ACCEPTED, 2, 0, 10_000, 1, 0),
        ("t01", "parser", TaskState.ACCEPTED, 1, 0, 10_000, 1, 0),
        ("t02", "parser", TaskState.ACCEPTED, 1, 1, 10_000, 1, 0),
        ("t03", "parser", TaskState.ACCEPTED, 2, 0, 10_000, 1, 0),
        ("t04", "parser", TaskState.FAILED, 1, 3, 0, 1, 1),
        ("t05", "docs", TaskState.ACCEPTED, 2, 0, 10_000, 1, 0),
        ("t06", "docs", TaskState.ACCEPTED, 1, 1, 10_000, 1, 0),
        ("t07", "docs", TaskState.ACCEPTED, 1, 0, 10_000, 1, 0),
        ("t08", "docs", TaskState.ACCEPTED, 1, 0, 0, 1, 1),
        ("t09", "docs", TaskState.FAILED, 1, 1, 0, 1, 1),
    ]
    return [
        TaskOutcome(
            ticket_id=ticket_id,
            category=category,
            state=state,
            execution_attempts=attempts,
            human_interventions=interventions,
            cost_micros=micros,
            currency=USD if micros else "",
            cost_requests=requests,
            unknown_cost_requests=unknown,
        )
        for ticket_id, category, state, attempts, interventions, micros, requests, unknown in specs
    ]


def test_t_a20_1_ten_tickets_metrics_and_subtotals():
    metrics = build_task_metrics(_ten_tickets())

    # Main metric: 6 interventions over 8 accepted tasks = 0.75, the substitute.
    assert metrics.basis == BASIS_INTERVENTIONS
    assert metrics.substitute is True
    assert "替代指标" in metrics.basis_label
    assert metrics.tasks == 10
    assert metrics.accepted == 8
    assert metrics.failed == 2
    assert metrics.denominator == 8
    assert metrics.numerator == Decimal(6)
    assert metrics.value == Decimal("0.7500")
    assert metrics.completion_rate == Decimal("0.8000")
    assert metrics.settled_completion_rate == Decimal("0.8000")

    # 3 tickets were executed twice: one duplicate execution each.
    assert metrics.duplicate_executions == 3
    assert metrics.duplicate_tickets == 3

    # Subtotals reconcile with the total (no sampling, no estimate).
    by_category = {item.category: item for item in metrics.per_category}
    assert by_category["parser"].numerator == Decimal(4)  # 1 answer + 3 debug
    assert by_category["parser"].denominator == 4
    assert by_category["parser"].value == Decimal("1.0000")
    assert by_category["docs"].numerator == Decimal(2)  # 1 answer + 1 debug
    assert by_category["docs"].denominator == 4
    assert by_category["docs"].value == Decimal("0.5000")
    assert sum(item.numerator for item in metrics.per_category) == metrics.numerator
    assert sum(item.accepted for item in metrics.per_category) == metrics.accepted
    assert (
        sum(item.duplicate_executions for item in metrics.per_category)
        == metrics.duplicate_executions
    )
    # Same-class failure diagnosis is inside the numerator, not a footnote.
    assert by_category["parser"].failed == 1
    assert by_category["parser"].human_interventions == 4

    # Costs are exact integers: 7 known requests * 0.01 USD, 3 unknown.
    assert len(metrics.costs) == 1
    assert metrics.costs[0].currency == USD
    assert metrics.costs[0].amount_micros == 70_000
    assert metrics.costs[0].requests == 7
    assert metrics.requests == 10
    assert metrics.unknown_cost_requests == 3
    assert metrics.unknown_cost_ratio == Decimal("0.3000")

    text = render_task_metrics(metrics)
    assert "替代指标" in text
    assert "0.7500" in text
    assert "0.8000" in text
    assert "重复执行次数 | 3" in text


def test_t_a20_2_removing_failed_samples_changes_completion_rate():
    outcomes = _ten_tickets()
    full = build_task_metrics(outcomes)
    assert full.completion_rate == Decimal("0.8000")

    # "Delete the failed samples": same accepted count, smaller denominator,
    # so the rate must move.  A metric that stays green here is broken.
    kept = [task for task in outcomes if task.state != TaskState.FAILED]
    without_failures = build_task_metrics(kept)
    assert without_failures.tasks == 8
    assert without_failures.accepted == full.accepted
    assert without_failures.completion_rate == Decimal("1.0000")
    assert without_failures.completion_rate != full.completion_rate

    # A run where nothing was accepted is 0, not "no failures -> 100%".
    nothing_done = build_task_metrics(
        [
            TaskOutcome(
                ticket_id=task.ticket_id,
                category=task.category,
                state=TaskState.FAILED,
                execution_attempts=task.execution_attempts,
                human_interventions=task.human_interventions,
            )
            for task in outcomes
        ]
    )
    assert nothing_done.completion_rate == Decimal("0.0000")
    assert nothing_done.value is None
    assert nothing_done.not_computable
    assert nothing_done.completion_rate != Decimal("1.0000")

    # No samples at all: not computable, not a green check.
    empty = build_task_metrics([])
    assert empty.completion_rate is None
    assert empty.value is None
    assert empty.not_computable


def test_t_a20_3_retrieval_and_selection_are_reported_separately():
    retrieval = [
        RetrievalCase("easy-1", "easy", True),
        RetrievalCase("easy-2", "easy", True),
        RetrievalCase("easy-3", "easy", True),
        RetrievalCase("easy-4", "easy", True),
        RetrievalCase("easy-5", "easy", True),
        RetrievalCase("syn-1", "synonym", True),
        RetrievalCase("syn-2", "synonym", True),
        RetrievalCase("syn-3", "synonym", True),
        RetrievalCase("syn-4", "synonym", True),
        RetrievalCase("multi-1", "multi", True),
        RetrievalCase("multi-2", "multi", True),
        RetrievalCase("multi-3", "multi", True),
        RetrievalCase("multi-4", "multi", False),
        RetrievalCase("absent-1", "absent", True),
        RetrievalCase("absent-2", "absent", False),
        RetrievalCase("absent-3", "absent", False),
        RetrievalCase("absent-4", "absent", False),
        RetrievalCase("absent-5", "absent", False),
        RetrievalCase("svt-1", "skill_vs_tool", True),
        RetrievalCase("svt-2", "skill_vs_tool", True),
    ]
    selection = [
        SelectionCase("s1", True, True),
        SelectionCase("s2", True, True),
        SelectionCase("s3", True, False),
        SelectionCase("s4", True, False),
        SelectionCase("s5", True, False),
        SelectionCase("s6", True, False),
        SelectionCase("s7", True, False),
        SelectionCase("s8", True, False),
        # No usable correct candidate: excluded from the denominator.
        SelectionCase("s9", False, False),
        SelectionCase("s10", False, False),
        SelectionCase("s11", False, False),
    ]
    invocation = [
        InvocationCase("c1", "tool-a", "v1", True, latency_ms=Decimal("100")),
        InvocationCase("c2", "tool-a", "v1", True, latency_ms=Decimal("300")),
        InvocationCase("c3", "tool-a", "v1", False, failure_stage="invoke"),
        InvocationCase("c4", "tool-a", "v2", True, latency_ms=Decimal("50")),
        InvocationCase("c5", "tool-a", "v2", False, failure_stage="connect"),
        InvocationCase("c6", "skill", "bundle-1", True, skill_load=True),
    ]
    delivery = [
        DeliveryCase("d1", True, True),
        DeliveryCase("d2", True, True),
        DeliveryCase("d3", True, True),
        DeliveryCase("d4", True, True),
        DeliveryCase("d5", True, True),
        DeliveryCase("d6", False, True),
        DeliveryCase("d7", False, True),
        DeliveryCase("d8", False, True),
        DeliveryCase("d9", False, False),
        DeliveryCase("d10", False, False),
        DeliveryCase("d11", False, False, has_acceptance_definition=False),
        DeliveryCase("d12", False, False, has_acceptance_definition=False),
    ]

    layers = build_mcp_layers(
        retrieval=retrieval,
        selection=selection,
        invocation=invocation,
        delivery=delivery,
    )

    # Retrieval: overall 15/20, but the per-class row exposes the absent class.
    assert layers.retrieval.passed == 15
    assert layers.retrieval.total == 20
    assert layers.retrieval.rate == Decimal("0.7500")
    absent = {item.category: item for item in layers.retrieval.per_category}["absent"]
    assert absent.rate == Decimal("0.2000")  # the mean does not hide it

    # Selection: 2/8, its own denominator; 3 sessions excluded, not failed.
    assert layers.selection.eligible == 8
    assert layers.selection.correct == 2
    assert layers.selection.rate == Decimal("0.2500")
    assert layers.selection.excluded_no_candidate == 3

    assert layers.invocation.rate == Decimal("0.6667")  # 4/6
    buckets = {
        (item.tool, item.tool_version): item for item in layers.invocation.buckets
    }
    assert buckets[("tool-a", "v1")].rate == Decimal("0.6667")
    assert buckets[("tool-a", "v2")].rate == Decimal("0.5000")
    assert buckets[("skill", "bundle-1")].skill_load is True
    assert layers.invocation.skill_load_calls == 1

    assert layers.delivery.eligible == 10
    assert layers.delivery.first_pass_rate == Decimal("0.5000")
    assert layers.delivery.final_pass_rate == Decimal("0.8000")
    assert layers.delivery.excluded_no_definition == 2

    data = layers.to_dict()
    assert data["retrieval"]["rate"] == "0.7500"
    assert data["selection"]["rate"] == "0.2500"
    assert data["retrieval"]["rate"] != data["selection"]["rate"]
    assert data["retrieval"]["total"] != data["selection"]["eligible"]

    text = render_mcp_layers(layers)
    assert "### 检索" in text
    assert "### 选择" in text
    assert "不能用一个数代替另一个" in text
    assert "分母（有可用正确候选的会话）：8" in text
    assert "absent" in text and "0.2000" in text

    # Handing the retrieval result into the selection slot is refused.
    with pytest.raises(MetricsError):
        McpLayers(
            retrieval=layers.retrieval,
            selection=layers.retrieval,
            invocation=layers.invocation,
            delivery=layers.delivery,
        )


def test_t_a20_minutes_basis_and_no_silent_mixing():
    with_minutes = [
        TaskOutcome(
            ticket_id="m1",
            category="parser",
            state=TaskState.ACCEPTED,
            human_minutes=Decimal("10"),
        ),
        TaskOutcome(
            ticket_id="m2",
            category="parser",
            state=TaskState.FAILED,
            human_minutes=Decimal("30"),  # same-class failure diagnosis
        ),
        TaskOutcome(
            ticket_id="m3",
            category="docs",
            state=TaskState.ACCEPTED,
            human_minutes=Decimal("5"),
        ),
    ]
    metrics = build_task_metrics(with_minutes)
    assert metrics.basis == BASIS_MINUTES
    assert metrics.substitute is False
    assert metrics.basis_label == "人工分钟"
    assert metrics.numerator == Decimal("45")
    assert metrics.value == Decimal("22.5000")  # 45 minutes / 2 accepted

    # Mixing recorded minutes with the intervention substitute is an estimate:
    # refuse it instead of producing a number.
    mixed = with_minutes + [_ten_tickets()[0]]
    with pytest.raises(MetricsError):
        build_task_metrics(mixed)


def _ticket_payload(*, external_id: str = "e1", **overrides) -> dict:
    base = dict(
        id="t1",
        key=f"file:{external_id}",
        source_id="file",
        external_id=external_id,
        workspace="demo",
        mandate=Mandate(scope_paths=(".",)),
        created_at=1000.0,
        rounds=1,
        done=False,
        stage=Stage.WAITING_REVIEW,
        last_report=Report(status="ready", summary="ok"),
    )
    base.update(overrides)
    return Ticket(**base).to_dict()


def test_t_a20_ledger_adapter_reads_rounds_answers_and_costs(tmp_path):
    store = SqliteStore(str(tmp_path / "ledger.db"))
    try:
        store.append(
            Record(
                key="ticket:t1",
                kind="ticket",
                payload=_ticket_payload(
                    id="t1",
                    external_id="e1",
                    created_at=1000.0,
                    rounds=2,  # dispatched twice -> 1 duplicate execution
                    done=True,
                    stage=Stage.WAITING_REVIEW,
                ),
            )
        )
        store.append(
            Record(
                key="ticket:t2",
                kind="ticket",
                payload=_ticket_payload(
                    id="t2",
                    external_id="e2",
                    created_at=1500.0,
                    rounds=1,
                    done=False,
                    stage=Stage.BLOCKED,
                    last_report=Report(status="failed", summary="boom"),
                ),
            )
        )
        store.append(
            Record(
                key="ticket:t3",
                kind="ticket",
                payload=_ticket_payload(
                    id="t3",
                    external_id="e3",
                    created_at=3000.0,
                    rounds=0,
                    stage=Stage.QUEUED,
                    last_report=None,
                ),
            )
        )
        # Two delivered answers count; a forwarding intent does not.
        store.append(
            Record(
                key="context:answer:t1",
                kind="context_message",
                payload={"ticket_id": "t1", "delivered": True},
            )
        )
        # A replay of the same record key is the same answer, not a second one.
        store.append(
            Record(
                key="context:answer:t1",
                kind="context_message",
                payload={"ticket_id": "t1", "delivered": True},
            )
        )
        store.append(
            Record(
                key="context:answer:t2",
                kind="context_message",
                payload={"ticket_id": "t2", "delivered": True},
            )
        )
        store.append(
            Record(
                key="context:intent:t2",
                kind="context_message",
                payload={"ticket_id": "t2", "delivered": False},
            )
        )
        # Same request reported twice: one row, one amount.
        for received_at in (2000.0, 2001.0):
            store.append(
                Record(
                    key="usage:openai:r1",
                    kind="usage",
                    payload={
                        "provider": "openai",
                        "request_id": "r1",
                        "amount_micros": 2500,
                        "currency": "USD",
                        "ticket_id": "t1",
                        "received_at": received_at,
                    },
                )
            )
        store.append(
            Record(
                key="usage:openai:r2",
                kind="usage",
                payload={
                    "provider": "openai",
                    "request_id": "r2",
                    "amount_micros": None,
                    "currency": "",
                    "ticket_id": "t2",
                    "received_at": 2002.0,
                },
            )
        )

        outcomes = outcomes_from_ledger(
            ticket_snapshots(store), store.since(None)
        )
        by_id = {item.ticket_id: item for item in outcomes}
        assert by_id["t1"].state == TaskState.ACCEPTED
        assert by_id["t1"].execution_attempts == 2
        assert by_id["t1"].duplicate_executions == 1
        assert by_id["t1"].human_interventions == 1
        assert by_id["t1"].cost_micros == 2500
        assert by_id["t1"].cost_requests == 1
        assert by_id["t2"].state == TaskState.FAILED
        assert by_id["t2"].human_interventions == 1
        assert by_id["t2"].unknown_cost_requests == 1
        assert by_id["t3"].state == TaskState.OPEN

        metrics = build_metrics_from_store(store)
        assert metrics.tasks == 3
        assert metrics.accepted == 1
        assert metrics.completion_rate == Decimal("0.3333")
        assert metrics.duplicate_executions == 1
        assert metrics.numerator == Decimal(2)
        assert metrics.value == Decimal("2.0000")
        assert metrics.costs[0].amount_micros == 2500

        # The window is caller-supplied: only t3 (created at 3000) is inside.
        only_t3 = build_metrics_from_store(store, start=2000.0, end=4000.0)
        assert only_t3.tasks == 1
        assert only_t3.accepted == 0
        assert only_t3.completion_rate == Decimal("0.0000")
        assert only_t3.value is None
    finally:
        store.close()
