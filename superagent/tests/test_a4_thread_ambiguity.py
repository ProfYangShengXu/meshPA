"""A4: two questions in one thread are never answered by guessing.

Source: architecture review section 14.2, rule 1 -- "明确回复某条问题时，
匹配操作者、会话来源、question_id、当前 attempt 与有效绑定。若同一 QQ 对话有
两个待答问题又无引用，列出短编号要求选择。普通聊天、新任务、查看进度都不得
清空待答问题。"  Acceptance T22 (section 11): with two waiting questions, a
progress query, an unreferenced answer and a referenced answer -- the first two
consume nothing, the last resumes exactly the named node.

These tests use the existing ``FakeExecutor``/sources from ``conftest``; no new
fake bridge and no second thread are introduced.  ``answer_rank`` is the only
new state field: a 1-based number shown to the person and persisted with the
ticket so a restart maps "2" to the second question listed.
"""

from __future__ import annotations

from xys_superagent.app.loop import Loop
from xys_superagent.core.ticket import Ticket
from xys_superagent.core.types import Record, Stage

from conftest import (
    AlwaysSource,
    FakeExecutor,
    ScriptedSource,
    make_app,
    make_event,
    ticket_fixture,
)


def _seed_waiting(
    store,
    *,
    ticket_id: str,
    assignment: str,
    question: str,
    created_at: float,
) -> Ticket:
    """Seed one ticket that is waiting on an answer in thread ``T``."""

    waiting = ticket_fixture(
        id=ticket_id,
        key=f"file:{ticket_id}",
        thread="T",
        stage=Stage.WAITING_ANSWER,
        pending_question=question,
        assignment=assignment,
        assignment_done=False,
        created_at=created_at,
    )
    store.append(Record(key=waiting.key, kind="ticket", payload=waiting.to_dict()))
    return waiting


def _seed_two(store) -> tuple[Ticket, Ticket]:
    first = _seed_waiting(
        store,
        ticket_id="t1",
        assignment="A1",
        question="用哪个分支？",
        created_at=1000.0,
    )
    second = _seed_waiting(
        store,
        ticket_id="t2",
        assignment="A2",
        question="部署到哪台机器？",
        created_at=1001.0,
    )
    return first, second


# Assertion 1: an unreferenced answer must not be assigned to either ticket.
def test_t_a4_1_unreferenced_answer_consumes_no_pending_question(store):
    _seed_two(store)
    answer = make_event("ans", thread="T", text="用 main 分支", created_at=1001.0)
    executor = FakeExecutor()
    source = ScriptedSource([answer])
    loop = Loop(make_app(store, {"s": source}, executor, clock=lambda: 1000.0))

    stats = loop.pass_once()

    assert executor.sent == [], "neither task may receive a guessed answer"
    assert loop.tickets["t1"].pending_question == "用哪个分支？"
    assert loop.tickets["t2"].pending_question == "部署到哪台机器？"
    assert stats.errors == 0
    # The person is asked to choose, and the questions were numbered 1..2.
    assert len(source.replies) == 1, "exactly one clarification reply"
    note = source.replies[0][1]
    assert "1 还是 2" in note
    assert loop.tickets["t1"].answer_rank == 1
    assert loop.tickets["t2"].answer_rank == 2
    ambiguous = store.find("context:file:ans")
    assert ambiguous is not None and ambiguous.kind == "answer_ambiguous"
    assert [choice[1] for choice in ambiguous.payload["choices"]] == ["t1", "t2"]


# Assertion 2: after the question, "2" lands on the second ticket only.
def test_t_a4_2_bare_two_reaches_only_the_second_ticket(store):
    _seed_two(store)
    answer = make_event("ans", thread="T", text="用 main 分支", created_at=1001.0)
    choice = make_event("pick", thread="T", text="2", created_at=1002.0)
    executor = FakeExecutor()
    loop = Loop(
        make_app(
            store,
            {"s": ScriptedSource([answer, choice], batch_size=1)},
            executor,
            clock=lambda: 1000.0,
        )
    )

    loop.pass_once()  # asks "1 还是 2", consumes nothing
    assert executor.sent == []
    loop.pass_once()  # "2" answers only the second task

    assert executor.sent == [("A2", "2")], "only ticket 2's assignment is answered"
    assert loop.tickets["t2"].pending_question is None
    assert loop.tickets["t2"].assignment_done is True
    assert loop.tickets["t1"].pending_question == "用哪个分支？"
    assert loop.tickets["t1"].assignment_done is False


# Assertion 3: "进度" is chat; it consumes no pending question.
def test_t_a4_3_progress_question_consumes_no_pending_question(store):
    _seed_two(store)
    progress = make_event("how", thread="T", text="进度", created_at=1001.0)
    executor = FakeExecutor()
    source = ScriptedSource([progress])
    loop = Loop(make_app(store, {"s": source}, executor, clock=lambda: 1000.0))

    loop.pass_once()

    assert executor.sent == [], "a status query is not an answer"
    assert loop.tickets["t1"].pending_question == "用哪个分支？"
    assert loop.tickets["t2"].pending_question == "部署到哪台机器？"
    assert loop.tickets["t1"].stage == Stage.WAITING_ANSWER
    assert loop.tickets["t2"].stage == Stage.WAITING_ANSWER


# Assertion 4: with exactly one pending question a bare reply is attributed.
def test_t_a4_4_single_pending_question_is_attributed_directly(store):
    _seed_waiting(
        store,
        ticket_id="t1",
        assignment="A1",
        question="用哪个分支？",
        created_at=1000.0,
    )
    answer = make_event("ans", thread="T", text="用 main 分支", created_at=1001.0)
    executor = FakeExecutor()
    loop = Loop(
        make_app(store, {"s": ScriptedSource([answer])}, executor, clock=lambda: 1000.0)
    )

    loop.pass_once()

    assert executor.sent == [("A1", "用 main 分支")]
    assert loop.tickets["t1"].pending_question is None
    assert loop.tickets["t1"].assignment_done is True


# Extra: the numbering survives a restart; "2" still means the second question.
def test_t_a4_5_restart_keeps_the_numbering_for_a_bare_choice(store):
    _seed_two(store)
    answer = make_event("ans", thread="T", text="用 main 分支", created_at=1001.0)
    first_loop = Loop(
        make_app(
            store,
            {"s": ScriptedSource([answer])},
            FakeExecutor(),
            clock=lambda: 1000.0,
        )
    )
    first_loop.pass_once()  # asks and persists answer_rank 1 / 2
    assert first_loop.tickets["t2"].answer_rank == 2

    choice = make_event("pick", thread="T", text="2", created_at=1002.0)
    executor = FakeExecutor()
    restarted = Loop(
        make_app(
            store,
            {"s": AlwaysSource(choice)},
            executor,
            clock=lambda: 1000.0,
        )
    )
    assert restarted.tickets["t2"].answer_rank == 2, "numbering came back from the ledger"

    restarted.pass_once()

    assert executor.sent == [("A2", "2")]
    assert restarted.tickets["t1"].pending_question == "用哪个分支？"


# Extra: a number is a choice only after the person has been shown the numbers.
def test_t_a4_6_bare_number_without_a_prompt_still_does_not_guess(store):
    _seed_two(store)
    choice = make_event("pick", thread="T", text="2", created_at=1001.0)
    executor = FakeExecutor()
    source = ScriptedSource([choice])
    loop = Loop(make_app(store, {"s": source}, executor, clock=lambda: 1000.0))

    loop.pass_once()

    assert executor.sent == [], "no prompt has numbered the questions yet"
    assert loop.tickets["t1"].pending_question == "用哪个分支？"
    assert loop.tickets["t2"].pending_question == "部署到哪台机器？"
    assert len(source.replies) == 1, "the reply is the question, not an assignment"
    assert "1 还是 2" in source.replies[0][1]
    # Only the ambiguity prompt establishes the numbering.
    assert loop.tickets["t1"].answer_rank == 1
    assert loop.tickets["t2"].answer_rank == 2


# Extra: the clarifications we print are usable verbatim ("回复 2" / "#2").
def test_t_a4_7_a_reply_prefix_is_still_a_choice(store):
    _seed_two(store)
    answer = make_event("ans", thread="T", text="用 main 分支", created_at=1001.0)
    choice = make_event("pick", thread="T", text="回复 2", created_at=1002.0)
    executor = FakeExecutor()
    loop = Loop(
        make_app(
            store,
            {"s": ScriptedSource([answer, choice], batch_size=1)},
            executor,
            clock=lambda: 1000.0,
        )
    )

    loop.pass_once()
    loop.pass_once()

    assert executor.sent == [("A2", "回复 2")]
    assert loop.tickets["t1"].pending_question == "用哪个分支？"


# Extra: prose containing a digit is an answer, not a choice of ticket.
def test_t_a4_8_prose_with_a_digit_is_not_a_choice(store):
    _seed_two(store)
    prose = make_event("ans", thread="T", text="用 2 个 worker", created_at=1001.0)
    executor = FakeExecutor()
    source = ScriptedSource([prose])
    loop = Loop(make_app(store, {"s": source}, executor, clock=lambda: 1000.0))

    loop.pass_once()

    assert executor.sent == [], "no ticket may be picked out of a sentence"
    assert loop.tickets["t1"].pending_question == "用哪个分支？"
    assert loop.tickets["t2"].pending_question == "部署到哪台机器？"
    assert "1 还是 2" in source.replies[0][1]


# Extra: a duplicated number in a hand-edited ledger is renumbered, not guessed.
def test_t_a4_9_duplicate_ranks_are_not_guessed(store):
    first = _seed_waiting(
        store, ticket_id="t1", assignment="A1", question="用哪个分支？", created_at=1000.0
    )
    second = _seed_waiting(
        store, ticket_id="t2", assignment="A2", question="部署到哪台机器？", created_at=1001.0
    )
    first.answer_rank = 2
    second.answer_rank = 2
    store.append(Record(key="t1", kind="ticket", payload=first.to_dict()))
    store.append(Record(key="t2", kind="ticket", payload=second.to_dict()))

    choice = make_event("pick", thread="T", text="2", created_at=1002.0)
    executor = FakeExecutor()
    source = ScriptedSource([choice])
    loop = Loop(make_app(store, {"s": source}, executor, clock=lambda: 1000.0))

    loop.pass_once()

    assert executor.sent == [], "a number matching two tickets selects neither"
    assert loop.tickets["t1"].pending_question == "用哪个分支？"
    assert loop.tickets["t2"].pending_question == "部署到哪台机器？"
    assert (loop.tickets["t1"].answer_rank, loop.tickets["t2"].answer_rank) == (1, 2)
