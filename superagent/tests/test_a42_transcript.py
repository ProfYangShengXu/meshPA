"""A42: parse pi's JSONL process transcript into readable steps.

The parser is pure and stdlib-only: it assembles assistant steps from
``turn_end`` (never from streamed ``message_update`` deltas), pairs tool
results with ``tool_execution_end``, sums usage, and skips malformed lines or
unknown event types without raising.
"""

from __future__ import annotations

import json
import sqlite3

from xys_superagent.adapters.trace_store import (
    load_transcript_text,
    locate_transcript,
)
from xys_superagent.core.transcript import parse_pi_jsonl


def _lines() -> list[str]:
    events = [
        {
            "type": "session",
            "version": 3,
            "id": "session-abc",
            "timestamp": "2026-12-24T16:51:28.301Z",
            "cwd": "/mnt/d/code",
        },
        {"type": "agent_start"},
        {"type": "turn_start"},
        {
            "type": "message_end",
            "message": {"role": "system", "content": "you are pi"},
        },
        {
            "type": "message_end",
            "message": {
                "role": "user",
                "content": [{"type": "text", "text": "please fix it"}],
            },
        },
        {
            "type": "message_update",
            "assistantMessageEvent": {"type": "text_delta", "delta": "strea"},
        },
        {
            "type": "tool_execution_start",
            "toolCallId": "call-1",
            "toolName": "read",
            "args": {"path": "a.py"},
        },
        # Real pi streams emit tool_execution_end before the turn_end that
        # carries the assistant message and its toolCall part.
        {
            "type": "tool_execution_end",
            "toolCallId": "call-1",
            "toolName": "read",
            "result": {
                "isError": False,
                "content": [{"type": "text", "text": "abcdefghij"}],
            },
        },
        {
            "type": "turn_end",
            "message": {
                "role": "assistant",
                "model": "test-model",
                "content": [
                    {"type": "thinking", "thinking": "plan one"},
                    {"type": "text", "text": "Answer one"},
                    {
                        "type": "toolCall",
                        "id": "call-1",
                        "name": "read",
                        "arguments": {"path": "a.py"},
                    },
                ],
                "usage": {
                    "input": 100,
                    "output": 20,
                    "totalTokens": 120,
                    "cacheRead": 5,
                    "cacheWrite": 2,
                    "reasoning": 1,
                    "cost": {"total": 0.5},
                },
            },
        },
        "{this is not json",
        {"type": "unknown_event", "anything": True},
        {"type": "turn_start"},
        {
            "type": "turn_end",
            "message": {
                "role": "assistant",
                "model": "test-model",
                "content": [
                    {"type": "thinking", "thinking": "plan two"},
                    {"type": "text", "text": "Answer two"},
                ],
                "usage": {
                    "input": 50,
                    "output": 10,
                    "totalTokens": 60,
                    "cacheRead": 0,
                    "cacheWrite": 0,
                    "reasoning": 0,
                    "cost": {"total": 0},
                },
            },
        },
        {"type": "message_end", "message": {"role": "user", "content": "late"}},
        {"type": "agent_end", "messages": []},
        {"type": "agent_settled"},
    ]
    return [
        event if isinstance(event, str) else json.dumps(event, ensure_ascii=False)
        for event in events
    ]


def test_parse_pi_jsonl_assembles_steps_and_totals():
    parsed = parse_pi_jsonl("\n".join(_lines()) + "\n")

    assert parsed["session_id"] == "session-abc"
    assert parsed["cwd"] == "/mnt/d/code"
    assert parsed["started_at"] == "2026-12-24T16:51:28.301Z"

    kinds = [step["kind"] for step in parsed["steps"]]
    assert kinds == [
        "user",
        "thinking",
        "assistant",
        "tool_call",
        "tool_result",
        "thinking",
        "assistant",
    ]
    assert [step["i"] for step in parsed["steps"]] == list(range(7))

    user = parsed["steps"][0]
    assert user["text"] == "please fix it"
    assert "late" not in json.dumps(parsed, ensure_ascii=False)

    thinking_one = parsed["steps"][1]
    assistant_one = parsed["steps"][2]
    assert thinking_one["turn"] == 1
    assert thinking_one["thinking"] == "plan one"
    assert assistant_one["turn"] == 1
    assert assistant_one["text"] == "Answer one"
    assert "plan one" not in assistant_one["text"]

    call = parsed["steps"][3]
    assert call["turn"] == 1
    assert call["tool"] == "read"
    assert call["args"] == {"path": "a.py"}
    assert call["tool_call_id"] == "call-1"

    result = parsed["steps"][4]
    assert result["tool"] == "read"
    assert result["tool_call_id"] == call["tool_call_id"]
    assert result["chars"] == 10
    assert result["preview"] == "abcdefghij"
    assert result["ok"] is True

    thinking_two = parsed["steps"][5]
    assistant_two = parsed["steps"][6]
    assert thinking_two["turn"] == 2
    assert assistant_two["turn"] == 2
    assert assistant_two["text"] == "Answer two"

    usage = parsed["usage_totals"]
    assert usage["input"] == 150
    assert usage["output"] == 30
    assert usage["total"] == 180
    assert usage["cache_read"] == 5
    assert usage["cache_write"] == 2
    assert usage["reasoning"] == 1
    assert usage["cost_total"] == 0.5
    assert usage["turns"] == 2
    assert usage["model"] == "test-model"

    assert parsed["counts"] == {
        "turns": 2,
        "tool_calls": 1,
        "assistant_texts": 2,
        "thinking": 2,
    }


def test_parse_pi_jsonl_accepts_string_user_and_flags_error_results():
    events = [
        {"type": "session", "id": "s", "cwd": "/tmp", "timestamp": "t0"},
        {"type": "message_end", "message": {"role": "user", "content": "hi"}},
        {
            "type": "turn_end",
            "message": {
                "role": "assistant",
                "content": [],
                "usage": {"input": 1, "output": 2, "totalTokens": 3},
            },
        },
        {
            "type": "tool_execution_end",
            "toolCallId": "c9",
            "toolName": "bash",
            "result": {
                "isError": True,
                "content": [{"type": "text", "text": "boom"}],
            },
        },
    ]
    parsed = parse_pi_jsonl("\n".join(json.dumps(e) for e in events))

    kinds = [step["kind"] for step in parsed["steps"]]
    assert kinds == ["user", "tool_result"]
    assert parsed["steps"][0]["text"] == "hi"
    assert parsed["steps"][1]["ok"] is False
    assert parsed["steps"][1]["chars"] == 4
    assert parsed["counts"] == {
        "turns": 1,
        "tool_calls": 0,
        "assistant_texts": 0,
        "thinking": 0,
    }


def test_parse_pi_jsonl_pairs_call_and_result_and_flushes_orphans():
    events = [
        {"type": "message_end", "message": {"role": "user", "content": "go"}},
        {
            "type": "tool_execution_end",
            "toolCallId": "call-1",
            "toolName": "read",
            "result": {"content": [{"type": "text", "text": "first"}]},
        },
        {
            "type": "tool_execution_end",
            "toolCallId": "call-2",
            "toolName": "bash",
            "result": {"content": [{"type": "text", "text": "second"}]},
        },
        {
            "type": "turn_end",
            "message": {
                "role": "assistant",
                "content": [
                    {
                        "type": "toolCall",
                        "id": "call-1",
                        "name": "read",
                        "arguments": {"path": "a.py"},
                    },
                ],
            },
        },
        {
            "type": "tool_execution_end",
            "toolCallId": "call-3",
            "toolName": "bash",
            "result": {"content": [{"type": "text", "text": "third"}]},
        },
    ]
    parsed = parse_pi_jsonl("\n".join(json.dumps(e) for e in events))
    steps = parsed["steps"]
    assert [s["kind"] for s in steps] == [
        "user",
        "tool_call",
        "tool_result",
        "tool_result",
        "tool_result",
    ]
    assert steps[1]["tool_call_id"] == "call-1"
    assert steps[2]["tool_call_id"] == "call-1"
    # Orphan result is flushed at the end of the turn, before later events.
    assert steps[3]["tool_call_id"] == "call-2"
    # Trailing unmatched result is flushed at end of file.
    assert steps[4]["tool_call_id"] == "call-3"


def test_parse_pi_jsonl_on_empty_or_broken_input_is_empty_not_an_error():
    parsed = parse_pi_jsonl("not json\n{]\n")
    assert parsed["steps"] == []
    assert parsed["session_id"] == ""
    assert parsed["counts"]["turns"] == 0
    assert parsed["usage_totals"]["total"] == 0


def _mini_tasks_db(path, artifacts_raw):
    connection = sqlite3.connect(str(path))
    connection.execute(
        "CREATE TABLE tasks (taskId TEXT PRIMARY KEY, contextId TEXT,"
        " agent TEXT, state TEXT, artifacts TEXT)"
    )
    connection.execute(
        "INSERT INTO tasks VALUES(?,?,?,?,?)",
        ("task-1", "ticket-1", "pi", "completed", artifacts_raw),
    )
    connection.commit()
    connection.close()
    return path


def test_load_transcript_text_reads_stdout_artifact_readonly(tmp_path):
    text = "\n".join(_lines()) + "\n"
    artifacts = json.dumps(
        [
            {
                "artifactId": "art-stdout",
                "name": "stdout",
                "parts": [{"kind": "text", "text": text}],
            }
        ],
        ensure_ascii=False,
    )
    db = _mini_tasks_db(tmp_path / "tasks.db", artifacts)
    config = {"executor": {"kind": "contactor", "tasks_db": str(db)}}

    assert load_transcript_text(config, "task-1") == text
    assert load_transcript_text(config, "missing-task") is None
    assert (
        load_transcript_text(
            {"executor": {"kind": "contactor", "tasks_db": str(tmp_path / "nope.db")}},
            "task-1",
        )
        is None
    )
    # locate_transcript keeps its stricter header contract.
    located = locate_transcript(config, "task-1")
    assert located is not None
    assert located["session_id"] == "session-abc"
