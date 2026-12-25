"""A29c: pi as an executor -- drain the pipe, translate the events.

The failure this guards against is not "wrong answer", it is **a ticket that
never finishes**: pi's JSONL fills the 64 KB pipe buffer, pi blocks on write,
never exits, and the loop's probe keeps answering "working" while nothing runs.
"""

from __future__ import annotations

import io
import json
import sys
import time
from pathlib import Path

import pytest

from xys_superagent.adapters.exec_pi import PiExecutor, summarize_events
from xys_superagent.core.ticket import Mandate
from xys_superagent.core.types import REPORT_READY, Message, WorkRef

PY = sys.executable


def _event(text: str, *, usage: dict | None = None, stop: str = "stop") -> str:
    return json.dumps(
        {
            "type": "turn_end",
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": text}],
                "usage": usage or {"input": 10, "output": 2, "totalTokens": 12, "cost": {"total": 0.001}},
                "stopReason": stop,
            },
        }
    )


def test_summary_comes_from_turn_end_not_from_the_transcript():
    lines = [
        json.dumps({"type": "session", "id": "s1"}),
        _event("第一步的答案"),
        json.dumps({"type": "agent_end", "messages": [{"role": "assistant", "content": "全量转录"}]}),
    ]
    text, usage, stop = summarize_events(lines)
    assert text == "第一步的答案"
    assert usage["total"] == 12
    assert stop == "stop"


def test_text_mode_falls_back_to_plain_lines():
    text, usage, _ = summarize_events(["OK", "done"])
    assert text == "OK\ndone"
    assert usage is None


def test_large_output_does_not_block_the_process(tmp_path: Path):
    """300 KB written in one go: without a drain this hangs forever."""

    script = (
        "import sys\n"
        "line = '{\"type\":\"progress\",\"pad\":\"' + 'x' * 900 + '\"}\\n'\n"
        "for _ in range(340):\n"
        "    sys.stdout.write(line)\n"
        "sys.stdout.write(%r)\n" % (_event("finished") + "\n")
    )
    exe = PiExecutor([PY, "-c", script], mode="json")
    handle = exe.hand_off(Mandate(scope_paths=[str(tmp_path)], allowed_actions=["write"], max_rounds=1),
                          WorkRef(workspace=str(tmp_path), summary="big output"))

    deadline = time.time() + 20
    while time.time() < deadline:
        report = exe._probe(handle, exe._procs[handle]).report
        if report is not None and report.status == REPORT_READY:
            break
        time.sleep(0.1)
    assert report is not None
    assert report.status == REPORT_READY, "process never finished: stdout was not drained"
    assert "finished" in report.summary
    exe.close()


def test_running_process_reports_progress_with_partial_text(tmp_path: Path):
    script = (
        "import sys, time\n"
        "sys.stdout.write(%r); sys.stdout.flush()\n"
        "time.sleep(30)\n" % (_event("已经开始") + "\n")
    )
    exe = PiExecutor([PY, "-c", script], mode="json")
    handle = exe.hand_off(Mandate(scope_paths=[str(tmp_path)], allowed_actions=["write"], max_rounds=1),
                          WorkRef(workspace=str(tmp_path), summary="slow"))
    time.sleep(0.6)
    report = exe._probe(handle, exe._procs[handle]).report
    assert report is not None
    assert report.status != REPORT_READY
    assert "已经开始" in report.summary
    exe.stop(handle, "test done")


def test_usage_is_forwarded_to_the_ledger(monkeypatch):
    """A final report carries real usage; without it the cost row stays empty."""

    seen: dict = {}

    class _FakeProc:
        def __init__(self) -> None:
            self.stdout = io.StringIO("")
            self.stderr = io.StringIO("")
            self.stdin = io.StringIO("")

        def poll(self):
            return 0

    exe = PiExecutor([PY, "-c", "pass"], mode="json")
    fake = _FakeProc()
    exe._procs["h1"] = fake
    from collections import deque

    exe._lines["h1"] = deque([_event("ok")])
    delivery = exe._probe("h1", fake)
    seen["usage"] = delivery.report.usage
    assert seen["usage"]["total"] == 12

def test_pi_is_started_with_stdin_closed(tmp_path: Path):
    """pi blocks forever on an open-but-empty stdin pipe.

    Reproduced against pi 1.10.0: ``bash -lc 'exec pi -p ...'`` with
    ``stdin=PIPE`` prints nothing and never exits, so the ticket looks busy.
    Closing stdin is what makes "one-shot" actually one-shot.
    """

    script = "import sys; data = sys.stdin.read(); print('stdin-bytes', len(data))"
    exe = PiExecutor([PY, "-c", script], mode="text")
    handle = exe.hand_off(Mandate(scope_paths=[str(tmp_path)], allowed_actions=["read"], max_rounds=1),
                          WorkRef(workspace=str(tmp_path), summary="probe stdin"))
    deadline = time.time() + 15
    report = None
    while time.time() < deadline:
        delivery = exe.deliver(handle, Message(intent="probe"))
        report = delivery.report
        if report is not None and report.status == REPORT_READY:
            break
        time.sleep(0.1)
    assert report is not None and report.status == REPORT_READY
    assert "stdin-bytes 0" in report.summary
    exe.close()
