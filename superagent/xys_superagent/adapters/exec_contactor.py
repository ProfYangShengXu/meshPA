"""Hand work to the local contactor bridge over its flat JSON-RPC dialect.

The local bridge is A2A-flavoured but not A2A wire-compatible: ``message/send``
takes flat ``{agent, text, messageId}`` and answers ``{"task": {...}}``;
``tasks/get`` takes ``{taskId}``; a follow-up goes through ``tasks/answer``.
Task states map onto our report statuses, not the other way round.

Failure is loud on purpose.  A bridge that cannot be reached raises
:class:`BridgeUnreachable` with the address and a concrete next step; it never
returns "no work" or a fake handle.

**No binding travels over this bridge.**  The flat dialect has no field for an
opaque binding reference (``message/send`` takes ``{agent, text, messageId}``
and §13 keeps bindings above the narrow waist), and the contactor itself lives
in another repository so it cannot be extended from here.  This adapter
therefore declares ``supports_binding = False``; the loop reads that
before hand-off and blocks a ticket that needs a lease instead of letting it
run anonymously and discover the gap from an empty receipt.
"""

from __future__ import annotations

import json
import socket
import time
import urllib.error
import urllib.request
import uuid
from typing import Any, Mapping

from ..core.ticket import Mandate
from ..core.types import (
    REPORT_BLOCKED,
    REPORT_FAILED,
    REPORT_PROGRESS,
    REPORT_READY,
    REPORT_WAITING,
    Assignment,
    Delivery,
    Message,
    Report,
    WorkRef,
)

# JSON-RPC application error codes this adapter reacts to (the bridge uses
# them, even though its params are flat rather than A2A's).
TASK_NOT_FOUND = -32001
TASK_NOT_CANCELABLE = -32002
METHOD_NOT_FOUND = -32601

STATE_MAP = {
    "submitted": REPORT_PROGRESS,
    "working": REPORT_PROGRESS,
    "input-required": REPORT_WAITING,
    "auth-required": REPORT_BLOCKED,
    "completed": REPORT_READY,
    "failed": REPORT_FAILED,
    "canceled": REPORT_BLOCKED,
    "rejected": REPORT_BLOCKED,
    "unknown": REPORT_PROGRESS,
}


class BridgeUnreachable(RuntimeError):
    """No answer from the bridge address."""


class BridgeError(RuntimeError):
    """The bridge answered with a JSON-RPC error."""

    def __init__(self, message: str, *, code: int | None = None) -> None:
        super().__init__(message)
        self.code = code


class TaskNotFound(BridgeError):
    """The task handle is unknown to the bridge."""


class BridgeProtocolError(RuntimeError):
    """The bridge answered something that is not a usable task response."""


def _endpoint_help(endpoint: str) -> str:
    return (
        f"cannot reach the executor bridge at {endpoint}. "
        "Start the bridge, or fix [executor] endpoint in the config. "
        "Note: from inside WSL, 127.0.0.1 is the WSL loopback; a bridge bound "
        "to 127.0.0.1 on Windows is reachable only through the Windows host "
        "address (or WSL mirrored networking), not through 127.0.0.1."
    )


class ContactorExecutor:
    """ExecutorPort backed by the local contactor bridge."""

    #: The bridge dialect cannot carry a binding reference, so a lease-needing
    #: ticket must be blocked before hand-off rather than dispatched anonymously.
    #: Declared explicitly (not left to inspection) so the loop never has to
    #: probe by running.
    supports_binding = False

    def __init__(
        self,
        endpoint: str = "http://127.0.0.1:8791/",
        *,
        agent: str = "",
        timeout_s: float = 30.0,
        raw_text: bool = False,
    ) -> None:
        if not endpoint.startswith(("http://", "https://")):
            raise ValueError(f"endpoint must be an http(s) URL, got {endpoint!r}")
        self.endpoint = endpoint
        self.agent = agent
        self.timeout_s = float(timeout_s)
        # ★ raw_text=True：把手上的 work.summary 原样当 prompt 发给 contactor（不做
        #   mandate 包装）。给"闸门"用法用：事件里 summary 就是完整的那段 prompt。
        self.raw_text = bool(raw_text)
        self._seq = 0

    # -- ExecutorPort -------------------------------------------------------

    def hand_off(self, mandate: Mandate, work: WorkRef) -> Assignment:
        text = work.summary if self.raw_text else self._render(mandate, work)
        # The bridge reads FLAT params, not A2A's ``params.message``.  The
        # stable ``messageId`` is the idempotency key: the bridge deduplicates
        # on it, so a retry after a crash reuses the same task.
        # ★ 2026-12-21：agent 优先取工单上的（多 agent 路由），空的才回落到配置。
        params: dict[str, Any] = {
            "agent": (work.agent or self.agent),
            "text": text,
            "messageId": work.dispatch_key or uuid.uuid4().hex,
            # ★ 闸门：contactor 现在要求带 ticketId —— 这张票就是本工单。
            "ticketId": work.ticket_id,
        }
        result = self._rpc("message/send", params)
        handle = self._unwrap_task(result, "message/send").get("taskId")
        if not handle:
            raise BridgeProtocolError(
                "message/send did not return a task handle; "
                f"got result {result!r}"
            )
        # Always a legal ``Assignment``: the bridge observes nothing about a
        # binding, and an empty receipt says that explicitly instead of
        # returning a bare string (or ``None``) for the loop to guess about.
        return Assignment(str(handle), receipt={})

    def deliver(self, assignment: Assignment, message: Message) -> Delivery:
        if message.intent == "probe":
            task = self._get_task(assignment)
            return Delivery(ok=True, note="probe", report=self._to_report(task))
        # A follow-up on an existing task is ``tasks/answer`` in this bridge;
        # ``message/send`` always creates a NEW task and ignores any taskId.
        result = self._rpc(
            "tasks/answer", {"taskId": assignment, "text": message.text}
        )
        task = self._unwrap_task(result, "tasks/answer")
        return Delivery(ok=True, note="sent", report=self._to_report(task))

    def stop(self, assignment: Assignment, reason: str) -> None:
        self._rpc(
            "tasks/cancel",
            {"taskId": assignment, "metadata": {"reason": reason}},
        )

    # -- operations used by doctor -----------------------------------------

    def ping(self) -> str:
        """Confirm the endpoint answers the bridge's task query; raise clearly if not."""

        try:
            self._rpc(
                "tasks/get",
                {"taskId": f"xys_superagent-probe-{uuid.uuid4().hex}"},
            )
        except TaskNotFound:
            return f"reachable contactor bridge at {self.endpoint}"
        except BridgeError as exc:
            if exc.code == METHOD_NOT_FOUND:
                raise BridgeProtocolError(
                    f"{self.endpoint} answered but does not implement tasks/get "
                    f"(JSON-RPC {exc.code}); this is not a contactor bridge"
                ) from exc
            raise
        return f"reachable contactor bridge at {self.endpoint}"

    # -- protocol plumbing ---------------------------------------------------

    def _get_task(self, assignment: Assignment) -> Mapping[str, Any]:
        # The bridge answers ``{"task": {...}}`` and always returns the full
        # task, history included; there is no history-length knob in this
        # dialect, and the summary below is read *from* that history.
        result = self._rpc("tasks/get", {"taskId": assignment})
        return self._unwrap_task(result, "tasks/get")

    @staticmethod
    def _unwrap_task(result: Any, method: str) -> Mapping[str, Any]:
        """Return the ``task`` object, tolerating a bare-task answer too."""

        if not isinstance(result, Mapping):
            raise BridgeProtocolError(f"{method} result is not an object: {result!r}")
        task = result.get("task", result)
        if not isinstance(task, Mapping):
            raise BridgeProtocolError(
                f"{method} result has no task object: {result!r}"
            )
        return task

    def _rpc(self, method: str, params: Mapping[str, Any]) -> Any:
        self._seq += 1
        body = json.dumps(
            {"jsonrpc": "2.0", "id": self._seq, "method": method, "params": dict(params)}
        ).encode("utf-8")
        request = urllib.request.Request(
            self.endpoint,
            data=body,
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout_s) as response:
                raw = response.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            payload = exc.read().decode("utf-8", errors="replace")
            self._raise_rpc_error(payload, http_status=exc.code)
            raise
        except (urllib.error.URLError, ConnectionError, socket.timeout, TimeoutError) as exc:
            raise BridgeUnreachable(_endpoint_help(self.endpoint)) from exc

        try:
            envelope = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise BridgeProtocolError(
                f"{self.endpoint} returned non-JSON for {method}: {raw[:200]!r}"
            ) from exc
        if not isinstance(envelope, Mapping):
            raise BridgeProtocolError(f"JSON-RPC envelope is not an object: {raw[:200]!r}")
        if "error" in envelope:
            self._raise_rpc_error(envelope)
        if "result" not in envelope:
            raise BridgeProtocolError(
                f"JSON-RPC envelope has neither result nor error: {raw[:200]!r}"
            )
        return envelope["result"]

    def _raise_rpc_error(self, payload: Any, *, http_status: int | None = None) -> None:
        if isinstance(payload, str):
            try:
                data = json.loads(payload)
            except json.JSONDecodeError:
                raise BridgeProtocolError(
                    f"bridge returned HTTP {http_status} with non-JSON body: {payload[:200]!r}"
                ) from None
        else:
            data = payload
        error = data.get("error", data) if isinstance(data, Mapping) else {}
        if not isinstance(error, Mapping):
            error = {}
        code = error.get("code")
        message = str(error.get("message", "")) or f"HTTP {http_status}"
        if code == TASK_NOT_FOUND:
            raise TaskNotFound(f"task not found: {message}", code=TASK_NOT_FOUND)
        if code == TASK_NOT_CANCELABLE:
            raise BridgeError(f"task cannot be cancelled: {message}", code=TASK_NOT_CANCELABLE)
        raise BridgeError(
            f"bridge error {code if code is not None else '(none)'}: {message}",
            code=code if isinstance(code, int) else None,
        )

    def _to_report(self, task: Mapping[str, Any]) -> Report:
        # The bridge's Task carries ``state`` at the top level and the
        # conversation under ``history``; there is no nested status object.
        # A missing state is malformed, not "still running": surfacing it
        # beats silently reporting progress and refreshing the heartbeat.
        raw_state = task.get("state")
        if not isinstance(raw_state, str) or not raw_state:
            raise BridgeProtocolError(f"task has no state: {task!r}")
        summary = self._bridge_summary(task)
        mapped = STATE_MAP.get(raw_state)
        if mapped is None:
            raise BridgeProtocolError(
                f"unknown task state {raw_state!r} from {self.endpoint}"
            )
        error = self._task_error(task)
        code = error.get("code", "")
        retryable = error.get("retryable", False)
        return Report(
            status=mapped,
            summary=summary,
            background_running=(raw_state == "working"),
            at=time.time(),
            # Keep the bridge's own word on the record even though ``status``
            # is the display projection.  The record layer normalises both
            # ``canceled`` and ``cancelled`` to one execution state; the display
            # table above stays the only raw -> REPORT_* mapping.
            raw_status=raw_state,
            code=str(code) if code is not None else "",
            retryable=bool(retryable) if isinstance(retryable, bool) else False,
        )

    @staticmethod
    def _task_error(task: Mapping[str, Any]) -> Mapping[str, Any]:
        """Return the task's structured ``error`` object, or an empty mapping.

        The bridge stores the error as a JSON object; tolerate it arriving as
        an already-parsed mapping or as a JSON string, and never guess from a
        free-text message when it is absent.
        """

        error = task.get("error")
        if isinstance(error, Mapping):
            return error
        if isinstance(error, str) and error.strip():
            try:
                parsed = json.loads(error)
            except (TypeError, ValueError):
                return {}
            if isinstance(parsed, Mapping):
                return parsed
        return {}

    def _bridge_summary(self, task: Mapping[str, Any]) -> str:
        """Best human-readable line the bridge's flat Task offers."""

        pending = task.get("pending")
        if isinstance(pending, Mapping) and pending.get("question"):
            return str(pending["question"])
        error = self._task_error(task)
        if error.get("message"):
            return str(error["message"])
        history = task.get("history")
        if isinstance(history, list):
            for message in reversed(history):
                # The echoed task prompt is a user turn, not a report; skip it
                # so a probe's summary is what the agent said, not our own text.
                if isinstance(message, Mapping) and message.get("role") == "user":
                    continue
                text = self._message_text(message)
                if text:
                    return text
        return ""

    @staticmethod
    def _message_text(message: Any) -> str:
        if not isinstance(message, Mapping):
            return ""
        parts = message.get("parts")
        if not isinstance(parts, list):
            return ""
        chunks = [
            str(part.get("text", ""))
            for part in parts
            if isinstance(part, Mapping) and part.get("kind", "text") == "text"
        ]
        return "\n".join(chunk for chunk in chunks if chunk)

    @staticmethod
    def _render(mandate: Mandate, work: WorkRef) -> str:
        scopes = ", ".join(mandate.scope_paths) or "(none)"
        actions = ", ".join(sorted(mandate.allowed_actions)) or "(none)"
        return (
            f"workspace: {work.workspace}\n"
            f"branch: {work.branch or '(current)'}\n"
            f"scope: {scopes}\n"
            f"allowed actions: {actions}\n"
            f"max rounds: {mandate.max_rounds}\n"
            f"stop conditions: {', '.join(mandate.stop_conditions) or '(none)'}\n"
            f"work: {work.summary}\n"
            "If the work needs anything outside 'scope', report out_of_scope; "
            "do not widen the scope yourself."
        )
