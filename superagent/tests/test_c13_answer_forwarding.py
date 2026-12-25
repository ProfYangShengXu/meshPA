"""C1/C13: a same-thread reply is forwarded to the original taskId.

Source: architecture review section 4.3 window 3 ("回答已发、恢复未确认：只向
原 taskId 调 tasks/answer，禁止以 message/send 补答 ... 普通追问『到哪了』
不消费待答问题") and acceptance T04/T05/T22 (section 11).

The bridge is the existing ``FakeExecutor`` from ``conftest``; no new fake
bridge is introduced.  Every test runs on a temporary SQLite ledger.
"""

from __future__ import annotations

from xys_superagent.adapters import BridgeUnreachable
from xys_superagent.app.loop import Loop
from xys_superagent.core import identity
from xys_superagent.core.ticket import Ticket
from xys_superagent.core.types import Record, Report, Stage

from conftest import (
    AlwaysSource,
    FakeExecutor,
    ScriptedSource,
    make_app,
    make_event,
    ticket_fixture,
)


def _seed_waiting(store, *, question: str = "用哪个分支？") -> Ticket:
    """Put one ticket in the ledger that is waiting on an answer."""

    waiting = ticket_fixture(
        id="t1",
        key="file:old",
        thread="T",
        stage=Stage.WAITING_ANSWER,
        pending_question=question,
        assignment="A1",
        assignment_done=False,
    )
    store.append(Record(key=waiting.key, kind="ticket", payload=waiting.to_dict()))
    return waiting


class _UnreachableExecutor(FakeExecutor):
    """The existing fake, with instruction delivery failing like a dead bridge.

    Probes still work, so the loop can run the rest of its pass; only the
    answer-forwarding RPC raises, which is the failure T-C1-4 injects.
    """

    def deliver(self, assignment, message):
        if message.intent == "probe":
            return super().deliver(assignment, message)
        raise BridgeUnreachable("cannot reach the executor bridge")


def _context_key(external_id: str) -> str:
    return f"context:{identity.trigger_key('file', external_id)}"


# T-C1-1: a pending question + a same-thread answer -> exactly one tasks/answer.
def test_t_c1_1_pending_question_is_forwarded_to_the_original_task(store):
    question = make_event("e1", thread="T", text="修一下解析器")
    answer = make_event("ans", thread="T", text="用 main 分支", created_at=1001.0)
    executor = FakeExecutor(
        {"A1": [Report(status="waiting", summary="用哪个分支？", at=1.0)]}
    )
    app = make_app(
        store,
        {"s": ScriptedSource([question, answer], batch_size=1)},
        executor,
        clock=lambda: 1000.0,
    )
    loop = Loop(app)
    loop.pass_once()  # creates the ticket, gets input-required -> waiting
    ticket = next(iter(loop.tickets.values()))
    assert ticket.pending_question, "precondition: the executor asked a question"

    loop.pass_once()  # the same-thread answer arrives

    assert executor.sent == [(ticket.assignment, "用 main 分支")]
    assert len(executor.sent) == 1, "the bridge must receive the answer exactly once"
    assert ticket.pending_question is None
    assert ticket.assignment_done is True


# T-C1-2: no pending question + "where is it" -> no delivery, state untouched.
def test_t_c1_2_chat_in_thread_does_not_consume_the_question(store):
    request = make_event("e1", thread="T", text="修一下解析器")
    chat = make_event("chat1", thread="T", text="到哪了", created_at=1001.0)
    executor = FakeExecutor()
    app = make_app(
        store,
        {"s": ScriptedSource([request, chat], batch_size=1)},
        executor,
        clock=lambda: 1000.0,
    )
    loop = Loop(app)
    loop.pass_once()
    ticket = next(iter(loop.tickets.values()))
    assert ticket.pending_question is None

    loop.pass_once()

    assert executor.sent == [], "a status question must not be answered to the bridge"
    assert ticket.pending_question is None
    context = store.find(_context_key("chat1"))
    assert context is not None and context.kind == "context_message"
    assert context.payload["had_question"] is False


# T-C1-3: replaying one answer event forwards it once, not twice.
def test_t_c1_3_replaying_one_answer_event_sends_once(store):
    _seed_waiting(store)
    answer = make_event("ans", thread="T", text="用 main 分支")
    executor = FakeExecutor()
    app = make_app(store, {"s": AlwaysSource(answer)}, executor, clock=lambda: 1000.0)
    loop = Loop(app)

    loop.pass_once()
    loop.pass_once()  # same event, same id: a replay

    assert len(executor.sent) == 1
    assert executor.sent == [("A1", "用 main 分支")]


# T-C1-4: a failed delivery keeps the question, does not mark done, leaves a fact.
def test_t_c1_4_failed_forward_keeps_the_question_and_leaves_a_fact(store):
    _seed_waiting(store, question="用哪个分支？")
    answer = make_event("ans", thread="T", text="用 main 分支")
    executor = _UnreachableExecutor()
    app = make_app(store, {"s": AlwaysSource(answer)}, executor, clock=lambda: 1000.0)
    loop = Loop(app)

    loop.pass_once()  # must not raise out of the loop

    ticket = loop.tickets["t1"]
    assert ticket.pending_question == "用哪个分支？"
    assert ticket.assignment_done is False
    assert executor.sent == []
    fact = store.find(_context_key("ans"))
    assert fact is not None and fact.kind == "answer_forward_failed"
    assert "BridgeUnreachable" in fact.payload["error"]


# T-C1-5: a restart over a historical context_message keeps the question.
def test_t_c1_5_restart_over_a_historical_context_message_keeps_the_question(store):
    _seed_waiting(store, question="用哪个分支？")
    # The shape the old code wrote: no delivery outcome at all.
    store.append(
        Record(
            key="context:t1:1500.0",
            kind="context_message",
            payload={"ticket_id": "t1", "actor": "alice", "at": 1500.0},
        )
    )

    executor = FakeExecutor()
    loop = Loop(
        make_app(store, {"s": ScriptedSource([])}, executor, clock=lambda: 1000.0)
    )

    ticket = loop.tickets["t1"]
    assert ticket.pending_question == "用哪个分支？", "a restart must not pretend answered"
    assert ticket.answer_unconfirmed is True, "historical evidence needs a human check"
    assert ticket.assignment_done is False

    loop.pass_once()
    assert executor.sent == [], "a restart must not answer on its own"
    assert ticket.stage == Stage.WAITING_ANSWER


# Extra, not one of the five: source section 4.2 says waiting_input is resolved
# by an *authorized* user.  The context branch runs before admission, so this
# guard keeps an outsider in the thread from answering for the requester.
def test_t_c1_extra_unauthorized_actor_cannot_answer(store):
    _seed_waiting(store, question="用哪个分支？")
    outsider = make_event(
        "ans", thread="T", actor="mallory", text="删掉整个分支", created_at=1001.0
    )
    executor = FakeExecutor()
    app = make_app(store, {"s": AlwaysSource(outsider)}, executor, clock=lambda: 1000.0)
    loop = Loop(app)

    loop.pass_once()

    ticket = loop.tickets["t1"]
    assert executor.sent == [], "an unlisted actor must not drive the executor"
    assert ticket.pending_question == "用哪个分支？"
    assert ticket.assignment_done is False
    assert store.find(_context_key("ans")).kind == "answer_refused"
