"""A18 · minimal usage ledger and daily report (review §4.4 最小账本).

Four ticket assertions plus the streaming rule from the source text:

* T-A18-1 a run with usage -> one ledger row whose amount matches the tokens
  and the versioned price table.
* T-A18-2 without usage -> the amount is NULL (not 0) and the daily report
  lists it under 未知费用.
* T-A18-3 the same ``request_id`` reported twice is counted once.
* T-A18-4 one ticket with three attempts is one task in the daily report.
* the model client settles only the ``final`` stream chunk.
"""

from __future__ import annotations

import json
import sqlite3
import time
from decimal import Decimal
from pathlib import Path

import pytest

from xys_superagent.adapters.store_sqlite import SqliteStore
from xys_superagent.app.build import build_app, load_config
from xys_superagent.app.cli import main
from xys_superagent.app.loop import Loop
from xys_superagent.core.types import REPORT_PROGRESS, REPORT_READY, Report
from xys_superagent.core.usage import (
    COST_PRICED,
    Price,
    PriceBook,
    Usage,
    build_daily_report,
    render_daily_report,
    settle_final_usage,
)

from conftest import FakeExecutor, ScriptedSource, make_app, make_event


def _book() -> PriceBook:
    return PriceBook(
        (
            Price(
                provider="openai",
                model="gpt-demo",
                currency="USD",
                input_per_million=Decimal("3"),
                output_per_million=Decimal("15"),
                cache_read_per_million=Decimal("0.30"),
                cache_write_per_million=Decimal("3.75"),
                version="price-2026-12-13",
            ),
        ),
        version="price-2026-12-13",
    )


def _priced(**overrides) -> Usage:
    base = dict(
        provider="openai",
        request_id="req-1",
        model_revision="gpt-demo",
        input_tokens=1000,
        output_tokens=500,
        cache_read_tokens=2000,
        cache_write_tokens=100,
        price_book=_book(),
        ticket_id="t1",
        attempt_id="t1:r1",
        occurred_at=time.time(),
    )
    base.update(overrides)
    return Usage.from_tokens(**base)


def test_t_a18_1_amount_matches_usage_and_price_version(tmp_path):
    store = SqliteStore(str(tmp_path / "ledger.db"))
    try:
        usage = _priced()
        # 1000*3 + 500*15 + 2000*0.30 + 100*3.75 = 11475 micro-USD
        assert usage.amount == Decimal("0.011475")
        assert usage.cost_source == COST_PRICED
        assert usage.price_version == "price-2026-12-13"
        assert store.record_usage(usage) is True
        rows = store.all_usage()
        assert len(rows) == 1
        assert rows[0].amount == Decimal("0.011475")
        assert rows[0].input_tokens == 1000
        assert rows[0].output_tokens == 500
        assert rows[0].cache_read_tokens == 2000
        assert rows[0].cache_write_tokens == 100
        assert rows[0].currency == "USD"
        assert rows[0].price_version == "price-2026-12-13"
    finally:
        store.close()


def test_t_a18_2_no_usage_is_null_and_daily_lists_unknown(tmp_path):
    store = SqliteStore(str(tmp_path / "ledger.db"))
    try:
        unknown = Usage.unknown(
            provider="openai",
            request_id="req-unknown",
            ticket_id="t1",
            occurred_at=time.time(),
        )
        assert unknown.amount is None
        store.record_usage(unknown)
        stored = store.all_usage()[0]
        assert stored.amount is None
        row = store._conn.execute("SELECT amount_micros FROM usage").fetchone()
        assert row[0] is None, "unknown cost must be SQL NULL, never 0"

        report = build_daily_report(usage=store.all_usage(), tickets=[])
        assert report.requests == 1
        assert report.billed_requests == 0
        assert report.costs == ()
        assert len(report.unknown) == 1
        text = render_daily_report(report)
        assert "未知费用" in text
        assert "req-unknown" in text
        assert "计费覆盖率 | 0.0%" in text
    finally:
        store.close()


def test_t_a18_3_duplicate_request_id_counted_once(tmp_path):
    store = SqliteStore(str(tmp_path / "ledger.db"))
    try:
        first = _priced(input_tokens=1000, output_tokens=500)
        # Same provider+request_id, different (wrong) counters: ignored.
        second = _priced(input_tokens=999, output_tokens=999)
        assert store.record_usage(first) is True
        assert store.record_usage(second) is False
        assert store.usage_count() == 1
        kept = store.all_usage()[0]
        assert kept.input_tokens == 1000
        assert kept.amount == Decimal("0.011475")
        audit = store._conn.execute(
            "SELECT COUNT(*) FROM records WHERE kind='usage'"
        ).fetchone()[0]
        assert audit == 1

        report = build_daily_report(usage=store.all_usage())
        assert report.requests == 1
        assert report.billed_requests == 1
        assert report.costs[0].requests == 1
    finally:
        store.close()


def test_t_a18_4_three_attempts_of_one_ticket_count_as_one(tmp_path):
    store = SqliteStore(str(tmp_path / "ledger.db"))
    try:
        for round_no in (1, 2, 3):
            store.record_usage(
                _priced(
                    request_id=f"req-r{round_no}",
                    attempt_id=f"t1:r{round_no}",
                    occurred_at=time.time(),
                )
            )
        report = build_daily_report(usage=store.all_usage(), tickets=[])
        assert report.attempt_count == 3
        assert report.active_tickets == 1, "three attempts must be one task"
        assert report.top_ticket is not None
        assert report.top_ticket.ticket_id == "t1"
        assert report.top_ticket.amount == Decimal("0.034425")  # 3 x 0.011475
        text = render_daily_report(report)
        assert "3 次尝试记录 → 1 件任务" in text
    finally:
        store.close()


def test_retry_and_subtask_roll_up_to_the_parent_budget(tmp_path):
    store = SqliteStore(str(tmp_path / "ledger.db"))
    try:
        store.record_usage(_priced(request_id="req-retry", ticket_id="t1", attempt_id="t1:r2"))
        store.record_usage(
            _priced(
                request_id="req-subtask",
                ticket_id="t1-sub",
                attempt_id="t1-sub:r1",
                parent_ticket_id="t1",
            )
        )
        report = build_daily_report(usage=store.all_usage(), tickets=[])
        assert report.attempt_count == 2
        assert report.active_tickets == 1, "a subtask consumes the parent's budget"
        assert report.top_ticket is not None
        assert report.top_ticket.ticket_id == "t1"
        assert report.top_ticket.requests == 2
        assert report.top_ticket.amount == Decimal("0.022950")
    finally:
        store.close()


def test_streaming_settles_only_the_final_chunk():
    partial = {
        "provider": "openai",
        "request_id": "req-stream",
        "model_revision": "gpt-demo",
        "input_tokens": 10,
        "final": False,
    }
    assert settle_final_usage(partial, price_book=_book(), now=1000.0) is None

    final = dict(partial, final=True, output_tokens=5)
    usage = settle_final_usage(final, price_book=_book(), now=1000.0)
    assert usage is not None
    # 10*3 + 5*15 = 105 micro-USD
    assert usage.amount == Decimal("0.000105")
    assert usage.settled_at == 1000.0


def test_loop_settles_final_usage_once_across_repeated_probes(tmp_path):
    store = SqliteStore(str(tmp_path / "ledger.db"))
    try:
        event = make_event("e1")
        source = ScriptedSource([event])
        final_payload = {
            "provider": "openai",
            "request_id": "req-loop",
            "model_revision": "gpt-demo",
            "input_tokens": 10,
            "output_tokens": 5,
            "final": True,
        }
        executor = FakeExecutor(
            reports={
                "A1": [
                    Report(
                        status=REPORT_PROGRESS,
                        summary="streaming",
                        usage=dict(final_payload, final=False),
                    ),
                    Report(status=REPORT_READY, summary="done", usage=final_payload),
                ]
            }
        )
        app = make_app(store, {"s": source}, executor, clock=lambda: 1000.0)
        app.price_book = _book()
        loop = Loop(app)
        loop.pass_once()  # dispatch + non-final chunk
        assert store.usage_count() == 0
        loop.pass_once()  # final chunk -> one row
        assert store.usage_count() == 1
        # The executor keeps returning the same final report; one request id.
        executor.reports["A1"].append(
            Report(status=REPORT_READY, summary="done", usage=final_payload)
        )
        loop.pass_once()
        assert store.usage_count() == 1
        assert store.all_usage()[0].amount == Decimal("0.000105")
        ticket_id = next(iter(loop.tickets))
        assert store.all_usage()[0].attempt_id == f"{ticket_id}:r1"
    finally:
        store.close()


def test_ledger_migrates_v1_to_v2_in_place(tmp_path):
    path = str(tmp_path / "old.db")
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE meta (name TEXT PRIMARY KEY, value TEXT NOT NULL)")
    conn.execute("INSERT INTO meta(name, value) VALUES('schema_version', '1')")
    conn.commit()
    conn.close()

    store = SqliteStore(path)
    try:
        version = store._conn.execute(
            "SELECT value FROM meta WHERE name='schema_version'"
        ).fetchone()[0]
        assert version == "2"
        usage = _priced()
        assert store.record_usage(usage) is True
        assert store.usage_count() == 1
    finally:
        store.close()


def test_cli_report_prints_unknown_and_known_costs(tmp_path, capsys):
    database = str(tmp_path / "cli.db")
    store = SqliteStore(database)
    try:
        store.record_usage(_priced(occurred_at=time.time()))
        store.record_usage(
            Usage.unknown(
                provider="openai",
                request_id="req-cli-unknown",
                ticket_id="t9",
                occurred_at=time.time(),
            )
        )
    finally:
        store.close()
    config = tmp_path / "config.toml"
    # Windows 路径是 C:\...；直接塞进 TOML 双引号会把 \U 当转义（Invalid hex
    # value）。落盘统一用 POSIX 写法，再让自家 loader 读回来核对。
    config.write_text(
        "[app]\n"
        f'database = "{Path(database).as_posix()}"\n',
        encoding="utf-8",
    )
    loaded = load_config(config)
    assert Path(loaded["app"]["database"]) == Path(database)

    assert main(["report", "-c", str(config)]) == 0
    text = capsys.readouterr().out
    assert "未知费用" in text
    assert "req-cli-unknown" in text
    assert "USD | 0.011475 | 1" in text
    assert "计费覆盖率 | 50.0%" in text

    assert main(["report", "-c", str(config), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["requests"] == 2
    assert payload["billed_requests"] == 1
    assert payload["unknown_requests"] == 1
