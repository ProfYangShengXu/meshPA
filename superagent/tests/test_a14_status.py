"""A14 · three status groups recorded separately (review §4.2).

The three assertions of the ticket:

* T-A14-1  ``canceled`` and ``cancelled`` normalise to one execution state and
  keep the original word plus the observation time.
* T-A14-2  an unrecognised state keeps its raw value and reports a protocol
  anomaly instead of being dropped.
* T-A14-3  one cancellation is self-consistent across business / attempt /
  delivery views.
"""

from __future__ import annotations

import pytest

from xys_superagent.adapters import exec_contactor
from xys_superagent.adapters.exec_contactor import (
    BridgeProtocolError,
    ContactorExecutor,
)
from xys_superagent.core import status
from xys_superagent.core.status import (
    AttemptState,
    AttemptStatus,
    BusinessState,
    DeliveryKind,
    DeliveryState,
    DeliveryStatus,
    StatusProtocolError,
    TicketStatus,
    apply_cancellation,
    attempt_from_report,
    note_attempt,
    require_known,
)
from xys_superagent.core.ticket import Ticket
from xys_superagent.core.types import REPORT_BLOCKED, REPORT_STATUSES, Report

from conftest import ticket_fixture


def test_t_a14_1_canceled_and_cancelled_share_one_state_and_keep_raw():
    old_word = note_attempt("t1", "canceled", 100.0, round_number=2)
    british = note_attempt("t1", "cancelled", 101.0, round_number=2)

    assert old_word.state is british.state is AttemptState.CANCELLED
    assert old_word.raw_status == "canceled"
    assert british.raw_status == "cancelled"
    assert old_word.observed_at == 100.0
    assert british.observed_at == 101.0
    assert old_word.anomaly is None and british.anomaly is None

    # The record survives a ledger round trip without losing the spelling.
    assert AttemptStatus.from_dict(british.to_dict()) == british

    # The adapter keeps its own word on the report as well.
    executor = ContactorExecutor(endpoint="http://127.0.0.1:1/")
    report = executor._to_report({"taskId": "t1", "state": "canceled"})
    assert report.raw_status == "canceled"
    assert report.status == exec_contactor.STATE_MAP["canceled"]


def test_t_a14_2_unrecognised_state_is_stored_and_reported():
    attempt = note_attempt("t1", "bogus-state", 200.0)

    assert attempt.raw_status == "bogus-state"
    assert attempt.state is AttemptState.UNKNOWN
    assert attempt.known is False
    assert attempt.anomaly and "protocol anomaly" in attempt.anomaly

    # Storing it is not the same as accepting it: the caller can still report.
    assert AttemptStatus.from_dict(attempt.to_dict()) == attempt
    with pytest.raises(StatusProtocolError) as caught:
        require_known(attempt)
    assert caught.value.attempt is attempt
    assert "bogus-state" in str(caught.value)

    # An empty word is malformed too, not a silent "still running".
    empty = note_attempt("t1", "", 0.0)
    assert empty.state is AttemptState.UNKNOWN
    assert empty.anomaly

    # The literal bridge word "unknown" is understood; it is not an anomaly.
    literal = note_attempt("t1", "unknown", 0.0)
    assert literal.state is AttemptState.UNKNOWN
    assert literal.anomaly is None

    # The contactor's existing loud failure is unchanged.
    executor = ContactorExecutor(endpoint="http://127.0.0.1:1/")
    with pytest.raises(BridgeProtocolError, match="unknown task state"):
        executor._to_report({"taskId": "t1", "state": "bogus-state"})


def test_t_a14_3_cancellation_agrees_across_all_three_views():
    live = note_attempt("t1", "working", 300.0, round_number=1)
    command = DeliveryStatus(
        kind=DeliveryKind.COMMAND, key="t1:r2", state=DeliveryState.PENDING, at=301.0
    )
    notice = DeliveryStatus(
        kind=DeliveryKind.NOTIFICATION,
        key="t1.notice",
        state=DeliveryState.PENDING,
        at=301.0,
    )
    running = TicketStatus(
        ticket_id="t1",
        business=BusinessState.RUNNING,
        attempts=(live,),
        deliveries=(command, notice),
    )

    cancelled = apply_cancellation(running, confirmed=True, at=302.0)

    # Business view is cancelled; execution view is cancelled but the bridge's
    # original word and time are still there.
    assert cancelled.business is BusinessState.CANCELLED
    attempt = cancelled.attempts[0]
    assert attempt.state is AttemptState.CANCELLED
    assert attempt.raw_status == "working"
    assert attempt.observed_at == 300.0

    # Command view: "该发未发" -- still pending, but no longer sendable.
    withdrawn = cancelled.commands[0]
    assert withdrawn.state is DeliveryState.PENDING
    assert withdrawn.sendable is False
    assert withdrawn.suppressed_by == BusinessState.CANCELLED.value

    # The person's notice is a different delivery and is not silently dropped.
    assert cancelled.notifications[0].sendable is True

    assert cancelled.cancellation_consistent()

    # A request whose stop is not confirmed keeps the attempt live, but flags
    # it; the business state is cancelling and the command is withdrawn.
    requested = apply_cancellation(running, confirmed=False, at=302.0)
    assert requested.business is BusinessState.CANCELLING
    assert requested.attempts[0].live is True
    assert requested.attempts[0].cancel_requested is True
    assert requested.commands[0].sendable is False
    assert requested.cancellation_consistent()

    # A terminal business state is never revived by a late cancellation.
    succeeded = TicketStatus(
        ticket_id="t1",
        business=BusinessState.SUCCEEDED,
        attempts=(note_attempt("t1", "completed", 300.0),),
    )
    assert apply_cancellation(succeeded, confirmed=True, at=303.0) is succeeded


def test_raw_word_and_observed_time_survive_the_ticket_snapshot():
    ticket = ticket_fixture(
        last_report=Report(
            status=REPORT_BLOCKED,
            summary="stopped",
            at=123.0,
            raw_status="canceled",
        )
    )
    restored = Ticket.from_dict(ticket.to_dict())
    assert restored.last_report.raw_status == "canceled"
    assert restored.last_report.at == 123.0

    attempt = attempt_from_report("t1", restored.last_report)
    assert attempt is not None
    assert attempt.state is AttemptState.CANCELLED
    assert attempt.raw_status == "canceled"
    assert attempt.observed_at == 123.0

    # A report without a raw word (old ledger / non-bridge executor) invents
    # nothing; the record layer simply has no attempt word to normalise.
    assert attempt_from_report("t1", Report(status=REPORT_BLOCKED)) is None


def test_display_mapping_is_not_copied_into_the_record_layer():
    # The only raw -> display table is the adapter's.
    assert not hasattr(status, "STATE_MAP")
    assert set(exec_contactor.STATE_MAP.values()) <= set(REPORT_STATUSES)

    # The record layer speaks execution states, never display statuses.
    for word in exec_contactor.STATE_MAP:
        state, _anomaly = status.normalise_attempt_state(word)
        assert isinstance(state, AttemptState)

    # The three groups are typed separately, so one cannot stand in for another.
    assert {item.value for item in DeliveryKind} == {"command", "notification"}
    assert {item.value for item in DeliveryState} == {"pending", "sent", "failed"}
    assert {item.value for item in BusinessState} >= {
        "cancelling",
        "cancelled",
        "succeeded",
        "failed",
    }
