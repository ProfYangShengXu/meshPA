"""A long-lived session executor (one instance, many sessions).

``CliExecutor`` starts one process per assignment.  §19 needs the opposite:
one runtime instance keeps serving sessions, and each session receives a
*frozen* profile/binding.  This adapter starts the host command once, speaks
newline-delimited JSON to it, and never restarts it when the profile changes --
changing profile is a session property, not a new process.

The child is not asked to plan.  It receives the host-issued lease (profile
revision, digest, model, workspace mode, binding) and performs the session's
declared action.  A real ACP executor can replace this adapter without touching
``core/`` or ``ports/``.
"""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time
import uuid
from typing import Any, Sequence

from ..core.ticket import Mandate
from ..core.types import (
    REPORT_FAILED,
    REPORT_PROGRESS,
    REPORT_READY,
    Assignment,
    Delivery,
    Message,
    Report,
    WorkRef,
)


class SessionHostUnavailable(RuntimeError):
    """The long-lived session host could not be started."""


def _lease_receipt(lease: Any) -> dict[str, Any] | None:
    """The binding facts the session host adapter actually received."""

    binding = getattr(lease, "binding", None)
    if binding is None or not hasattr(binding, "binding_id"):
        return None
    return {
        "binding_id": getattr(binding, "binding_id", ""),
        "generation": getattr(binding, "generation", 0),
        "native_session_id": getattr(binding, "native_session_id", ""),
    }


class SessionExecutor:
    def __init__(
        self,
        command: Sequence[str] | str,
        *,
        instance_id: str = "dsh-1",
        cwd: str | None = None,
        env: dict[str, str] | None = None,
    ) -> None:
        if isinstance(command, str):
            import shlex

            self.command = shlex.split(command)
        else:
            self.command = list(command)
        if not self.command:
            raise ValueError("executor.command must not be empty")
        self.instance_id = instance_id
        self.cwd = cwd
        self._env = dict(env) if env else None
        self._process: subprocess.Popen[str] | None = None
        self._lock = threading.Lock()
        self._results: dict[str, dict[str, Any]] = {}
        self._results_lock = threading.Lock()

    # -- process ---------------------------------------------------------

    def _ensure(self) -> subprocess.Popen[str]:
        if self._process is not None and self._process.poll() is None:
            return self._process
        environment = dict(os.environ)
        if self._env:
            environment.update(self._env)
        try:
            process = subprocess.Popen(
                self.command,
                cwd=self.cwd,
                env=environment,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
                start_new_session=True,
            )
        except FileNotFoundError as exc:
            raise SessionHostUnavailable(f"session host not found: {self.command[0]!r}") from exc
        assert process.stdout is not None
        ready = process.stdout.readline().strip()
        try:
            hello = json.loads(ready) if ready else {}
        except ValueError:
            hello = {}
        if hello.get("op") != "ready":
            process.kill()
            raise SessionHostUnavailable(f"session host did not become ready: {ready!r}")
        self._process = process
        return process

    def _round_trip(self, request: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            process = self._ensure()
            assert process.stdin is not None and process.stdout is not None
            process.stdin.write(json.dumps(request, ensure_ascii=False) + "\n")
            process.stdin.flush()
            line = process.stdout.readline()
        if not line:
            raise SessionHostUnavailable("session host closed its pipe")
        reply = json.loads(line)
        if reply.get("op") != "session_result":
            raise SessionHostUnavailable(f"unexpected session host reply: {reply!r}")
        return reply

    # -- ExecutorPort ----------------------------------------------------

    #: The session host receives the frozen binding in the hand-off request and
    #: the adapter returns its receipt, so a lease-needing ticket may dispatch.
    supports_binding = True

    def hand_off(self, mandate: Mandate, work: WorkRef) -> Assignment:
        raise SessionHostUnavailable(
            "SessionExecutor needs a frozen profile lease; dispatch through hand_off_session"
        )

    def hand_off_session(self, mandate: Mandate, work: WorkRef, lease: Any) -> Assignment:
        handle = f"sess-{uuid.uuid4().hex[:12]}"
        profile = lease.profile
        request = {
            "op": "session",
            "handle": handle,
            "instance_id": self.instance_id,
            "workspace": work.workspace,
            "scope_paths": list(mandate.scope_paths),
            "summary": work.summary,
            "profile": {
                "profile_id": profile.profile_id,
                "revision": profile.revision,
                "digest": profile.digest,
                "workspace_mode": profile.workspace_mode,
                "base_capabilities": list(profile.base_capabilities),
                "callable_capabilities": list(profile.callable_capabilities),
            },
            "binding": lease.binding.to_dict(),
            "model": lease.model,
            "model_policy": lease.model_policy,
            "agent_id": lease.agent.agent_id if lease.agent else "",
            "runtime": lease.runtime,
        }
        reply = self._round_trip(request)
        with self._results_lock:
            self._results[handle] = reply
        receipt = _lease_receipt(lease)
        if receipt is None:
            return Assignment(handle)
        return Assignment(handle, receipt=receipt)

    def deliver(self, assignment: Assignment, message: Message) -> Delivery:
        if message.intent == "probe":
            with self._results_lock:
                result = self._results.get(assignment)
                if result is not None:
                    self._results.pop(assignment, None)
            if result is None:
                return Delivery(True, "running", Report(status=REPORT_PROGRESS, summary="", at=time.time()))
            status = REPORT_READY if result.get("ok") else REPORT_FAILED
            return Delivery(
                True,
                "session settled",
                Report(status=status, summary=json.dumps(result, ensure_ascii=False), at=time.time()),
            )
        if self._process is not None:
            return Delivery(False, "this executor accepts one declared action per session")
        return Delivery(False, "unknown assignment")

    def stop(self, assignment: Assignment, reason: str) -> None:
        with self._results_lock:
            self._results.pop(assignment, None)

    def close(self) -> None:
        process = self._process
        self._process = None
        if process is None:
            return
        try:
            if process.stdin is not None:
                process.stdin.write(json.dumps({"op": "shutdown"}) + "\n")
                process.stdin.flush()
            process.wait(timeout=5)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            process.kill()

    def __enter__(self) -> "SessionExecutor":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


__all__ = ["SessionExecutor", "SessionHostUnavailable"]
