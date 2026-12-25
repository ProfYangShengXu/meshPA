"""Turn pi's process JSONL stream into a compact, readable list of steps.

The executor's raw stdout artifact can be tens of thousands of lines because
every streamed token is one ``message_update`` event.  ``parse_pi_jsonl`` is a
pure, I/O-free function that keeps only the useful shape: the user prompt,
each turn's assistant text / thinking / tool calls (assembled from
``turn_end``), each tool result (from ``tool_execution_end``), and the summed
usage counters.  Streaming deltas, system messages, duplicate ``agent_end``
payloads and unknown or malformed lines are ignored.
"""

from __future__ import annotations

import json
from typing import Any

_PREVIEW_CHARS = 200
_ERROR_MARKERS = (
    "traceback (most recent call last)",
    "command exited with code",
    "no such file or directory",
    "permission denied",
)


def _number(value: Any) -> int | float:
    if isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)):
        return value
    return 0


def _join_text_parts(parts: Any) -> str:
    """Collect text from a content value that may be a string or parts list."""

    if isinstance(parts, str):
        return parts
    if not isinstance(parts, list):
        return ""
    chunks: list[str] = []
    for part in parts:
        if isinstance(part, str):
            chunks.append(part)
        elif isinstance(part, dict):
            text = part.get("text")
            if isinstance(text, str) and part.get("type", "text") == "text":
                chunks.append(text)
    return "\n".join(chunk for chunk in chunks if chunk)


def _result_ok(result: Any, text: str) -> bool:
    if isinstance(result, dict):
        is_error = result.get("isError")
        if is_error is True:
            return False
        if is_error is False:
            return True
    lowered = text[:1000].lower()
    return not any(marker in lowered for marker in _ERROR_MARKERS)


def parse_pi_jsonl(text: str) -> dict[str, Any]:
    """Parse a pi JSONL transcript into steps, counts and usage totals."""

    session_id = ""
    cwd = ""
    started_at = ""
    steps: list[dict[str, Any]] = []
    usage_totals: dict[str, Any] = {
        "input": 0,
        "output": 0,
        "total": 0,
        "cache_read": 0,
        "cache_write": 0,
        "reasoning": 0,
        "cost_total": 0,
        "turns": 0,
        "model": "",
    }
    counts = {"turns": 0, "tool_calls": 0, "assistant_texts": 0, "thinking": 0}
    seen_user = False
    turn_index = 0
    pending_results: list[dict[str, Any]] = []

    def push(step: dict[str, Any]) -> None:
        step["i"] = len(steps)
        steps.append(step)

    def take_result(tool_call_id: str) -> dict[str, Any] | None:
        for index, cached in enumerate(pending_results):
            if cached.get("tool_call_id") == tool_call_id:
                return pending_results.pop(index)
        return None

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except (ValueError, TypeError):
            continue
        if not isinstance(event, dict):
            continue
        kind = event.get("type")

        if kind == "session":
            session_id = str(event.get("id") or "")
            cwd = str(event.get("cwd") or "")
            started_at = str(event.get("timestamp") or "")
            continue

        if kind == "message_end":
            message = event.get("message")
            if not isinstance(message, dict):
                continue
            if message.get("role") == "user" and not seen_user:
                seen_user = True
                prompt = _join_text_parts(message.get("content"))
                if prompt:
                    push({"kind": "user", "text": prompt})
            continue

        if kind == "turn_end":
            message = event.get("message")
            if not isinstance(message, dict):
                continue
            turn_index += 1
            counts["turns"] += 1
            usage_totals["turns"] += 1

            usage = message.get("usage")
            if isinstance(usage, dict):
                usage_totals["input"] += _number(usage.get("input"))
                usage_totals["output"] += _number(usage.get("output"))
                usage_totals["total"] += _number(usage.get("totalTokens"))
                usage_totals["cache_read"] += _number(usage.get("cacheRead"))
                usage_totals["cache_write"] += _number(usage.get("cacheWrite"))
                usage_totals["reasoning"] += _number(usage.get("reasoning"))
                cost = usage.get("cost")
                if isinstance(cost, dict):
                    usage_totals["cost_total"] += _number(cost.get("total"))

            model = message.get("model") or message.get("responseModel")
            if isinstance(model, str) and model:
                usage_totals["model"] = model

            content = message.get("content")
            if isinstance(content, str):
                content = [{"type": "text", "text": content}]
            if not isinstance(content, list):
                continue
            for part in content:
                if not isinstance(part, dict):
                    continue
                part_type = part.get("type")
                if part_type == "text":
                    chunk = part.get("text")
                    if isinstance(chunk, str) and chunk.strip():
                        counts["assistant_texts"] += 1
                        push(
                            {
                                "kind": "assistant",
                                "turn": turn_index,
                                "text": chunk,
                            }
                        )
                elif part_type == "thinking":
                    thought = part.get("thinking")
                    if not isinstance(thought, str):
                        thought = part.get("text")
                    if isinstance(thought, str) and thought.strip():
                        counts["thinking"] += 1
                        push(
                            {
                                "kind": "thinking",
                                "turn": turn_index,
                                "thinking": thought,
                            }
                        )
                elif part_type == "toolCall":
                    counts["tool_calls"] += 1
                    tool_call_id = str(part.get("id") or "")
                    push(
                        {
                            "kind": "tool_call",
                            "turn": turn_index,
                            "tool": str(part.get("name") or ""),
                            "args": part.get("arguments"),
                            "tool_call_id": tool_call_id,
                        }
                    )
                    matched = take_result(tool_call_id)
                    if matched is not None:
                        push(matched)
            # Results that did not match a tool call in this turn are flushed in
            # appearance order so no result is ever dropped.
            for cached in pending_results:
                push(cached)
            pending_results.clear()
            continue

        if kind == "tool_execution_end":
            result = event.get("result")
            if isinstance(result, dict):
                body = _join_text_parts(result.get("content"))
            elif isinstance(result, str):
                body = result
            else:
                body = ""
            pending_results.append(
                {
                    "kind": "tool_result",
                    "tool": str(event.get("toolName") or ""),
                    "tool_call_id": str(event.get("toolCallId") or ""),
                    "chars": len(body),
                    "preview": body[:_PREVIEW_CHARS],
                    "ok": _result_ok(result, body),
                }
            )
            continue

    for cached in pending_results:
        push(cached)
    pending_results.clear()

    return {
        "session_id": session_id,
        "cwd": cwd,
        "started_at": started_at,
        "steps": steps,
        "usage_totals": usage_totals,
        "counts": counts,
    }
