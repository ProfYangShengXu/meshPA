#!/usr/bin/env python3
"""A20 sample daily report: 10 real ledger tickets, computed not estimated.

The demo constructs the exact acceptance scenario from the work order in a
throw-away ledger:

* 10 tickets -- 8 accepted, 2 failed;
* 3 of them were dispatched twice -> 3 duplicate executions;
* 2 needed a human answer (one delivered answer each);
* the 2 same-class failures consumed debug answers too, which must land in the
  numerator of the main metric;
* 7 known USD usage rows and 3 unknown-cost requests.

Then it prints the task metric (main + guardrails) and the four MCP layers.
The MCP numbers are labelled *demo fixtures*: no real MCP evaluation run was
recorded in the repository, and this ticket must not invent one.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from xys_superagent.adapters.store_sqlite import SqliteStore  # noqa: E402
from xys_superagent.app.metrics_report import build_metrics_from_store  # noqa: E402
from xys_superagent.core.metrics import (  # noqa: E402
    DeliveryCase,
    InvocationCase,
    RetrievalCase,
    SelectionCase,
    build_mcp_layers,
    render_mcp_layers,
    render_task_metrics,
)
from xys_superagent.core.ticket import Mandate, Ticket  # noqa: E402
from xys_superagent.core.types import Record, Report, Stage  # noqa: E402

TEN_TICKETS = [
    # id, category, accepted, attempts, delivered answers, cost micros, unknown
    ("t00", "parser", True, 2, 0, 10_000, False),
    ("t01", "parser", True, 1, 0, 10_000, False),
    ("t02", "parser", True, 1, 1, 10_000, False),  # needed a human answer
    ("t03", "parser", True, 2, 0, 10_000, False),
    ("t04", "parser", False, 1, 3, 0, True),  # same-class failure debug
    ("t05", "docs", True, 2, 0, 10_000, False),
    ("t06", "docs", True, 1, 1, 10_000, False),  # needed a human answer
    ("t07", "docs", True, 1, 0, 10_000, False),
    ("t08", "docs", True, 1, 0, 0, True),
    ("t09", "docs", False, 1, 1, 0, True),  # same-class failure debug
]


def _ticket(index: int, category: str, accepted: bool, attempts: int) -> dict:
    ticket = Ticket(
        id=f"t{index:02d}",
        key=f"sample:t{index:02d}",
        source_id="sample",
        external_id=f"e{index:02d}",
        workspace="demo",
        mandate=Mandate(scope_paths=(".",)),
        work_summary=f"sample task {index}",
        created_at=1_000.0 + index,
        rounds=attempts,
        done=accepted,
        stage=Stage.WAITING_REVIEW if accepted else Stage.BLOCKED,
        last_report=Report(
            status="ready" if accepted else "failed",
            summary="accepted" if accepted else "failed",
            at=2_000.0 + index,
        ),
    )
    payload = ticket.to_dict()
    # A category writer does not exist yet; the adapter reads this field when
    # present and falls back to the workspace.  Demo data supplies it.
    payload["category"] = category
    return payload


def build_demo_ledger(path: str) -> SqliteStore:
    store = SqliteStore(path)
    for index, (ticket_id, category, accepted, attempts, answers, micros, unknown) in enumerate(
        TEN_TICKETS
    ):
        store.append(
            Record(
                key=f"ticket:{ticket_id}",
                kind="ticket",
                payload=_ticket(index, category, accepted, attempts),
            )
        )
        for answer_index in range(answers):
            store.append(
                Record(
                    key=f"context:{ticket_id}:answer:{answer_index}",
                    kind="context_message",
                    payload={
                        "ticket_id": ticket_id,
                        "delivered": True,
                        "actor": "alice",
                    },
                )
            )
        store.append(
            Record(
                key=f"usage:openai:r{index:02d}",
                kind="usage",
                payload={
                    "provider": "openai",
                    "request_id": f"r{index:02d}",
                    "amount_micros": None if unknown else micros,
                    "currency": "" if unknown else "USD",
                    "ticket_id": ticket_id,
                    "received_at": 2_000.0 + index,
                },
            )
        )
    return store


def demo_mcp_layers():
    """Literal demo fixtures, not a recorded MCP evaluation run."""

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
        SelectionCase("s9", False, False),
        SelectionCase("s10", False, False),
        SelectionCase("s11", False, False),
    ]
    invocation = [
        InvocationCase("c1", "tool-a", "v1", True, latency_ms="100"),
        InvocationCase("c2", "tool-a", "v1", True, latency_ms="300"),
        InvocationCase("c3", "tool-a", "v1", False, failure_stage="invoke"),
        InvocationCase("c4", "tool-a", "v2", True, latency_ms="50"),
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
    return build_mcp_layers(
        retrieval=retrieval,
        selection=selection,
        invocation=invocation,
        delivery=delivery,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", default=None, help="write the Markdown report here")
    parser.add_argument("--json", default=None, help="write the report payload as JSON")
    args = parser.parse_args(argv)

    with tempfile.TemporaryDirectory(prefix="a20-demo-") as tmp:
        store = build_demo_ledger(str(Path(tmp) / "ledger.db"))
        try:
            metrics = build_metrics_from_store(store)
        finally:
            store.close()

    layers = demo_mcp_layers()
    markdown = "\n".join(
        [
            render_task_metrics(metrics, title="指标日报（A20 样例：造 10 张票）"),
            "",
            "> MCP 四层使用**字面演示数据**（造数），不是真实评测结果；"
            "真实读数必须来自冻结题集的一次运行。",
            "",
            render_mcp_layers(layers, title="MCP 四层分开报（演示数据）"),
        ]
    )
    if args.out:
        Path(args.out).write_text(markdown, encoding="utf-8")
    else:
        print(markdown, end="")

    if args.json:
        payload = {
            "day": "sample",
            "definition_version": metrics.definition_version,
            "task_metrics": metrics.to_dict(),
            "mcp_layers": layers.to_dict(),
            "note": "样例造数：MCP 四层为字面演示数据，不是真实评测结果",
        }
        Path(args.json).write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
