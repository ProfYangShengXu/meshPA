"""pi as an executor: drain its output, translate it into a Report.

Two problems this adapter exists for, both found on 2026-12-14 against pi 1.10.0:

1. **The pipe deadlocks.**  ``pi -p --mode json`` writes one JSON event per line;
   a five-turn task already prints ~130 KB.  The generic CLI executor leaves
   ``stdout`` unread until the process exits, and the OS pipe buffer is 64 KB --
   so pi blocks on write, never exits, and the ticket sits in ``working`` until
   the liveness judge marks it stalled.  This adapter drains the pipe in a
   background thread from the moment the process starts.
2. **The output is not a report.**  ``turn_end`` carries the answer text and the
   token usage; the generic probe would return the whole event stream as
   ``summary``.  Here it is parsed into ``(summary, usage)``.

``mode="text"`` (plain ``pi -p``) is supported too: its stdout is a few bytes,
and the last line is the answer -- useful when usage accounting is not wanted.

``PiExecutor`` implements ``ExecutorPort`` on its own: adapters are parallel
leaves and must not import each other (``scripts/check_layering.py``), so the
process lifecycle (spawn / stop / stream handling) lives here instead of being
inherited from ``exec_cli.CliExecutor``.  The duplication is deliberate and is
the price of being able to replace one executor without the other.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import threading
import time
import uuid
from collections import deque
from pathlib import Path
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

MAX_LINES = 4000
SUMMARY_CHARS = 2000

#: The anchor file written into the workspace at hand-off time.  Same four-key
#: shape as the CLI adapter's anchor, kept local because adapters must not
#: import each other.
HANDOFF_PREFIX = ".xys-handoff"
HANDOFF_FILE = f"{HANDOFF_PREFIX}.json"
HANDOFF_COPIES = 100


def ticket_id_from_dispatch_key(dispatch_key: str) -> str:
    """The ticket id carried by a dispatch key ``<ticket_id>:r<round>``."""

    head, separator, tail = str(dispatch_key or "").strip().rpartition(":r")
    if not separator or not head or not tail.isdigit() or int(tail) < 1:
        return ""
    return head


def _lease_profile(lease: Any) -> str:
    """The profile id of a frozen lease; ``""`` when no lease was granted."""

    profile_id = getattr(getattr(lease, "profile", None), "profile_id", "")
    if isinstance(profile_id, str) and profile_id:
        return profile_id
    profile_id = getattr(getattr(lease, "binding", None), "profile_id", "")
    return profile_id if isinstance(profile_id, str) else ""


def _lease_receipt(lease: Any) -> dict[str, Any] | None:
    """The binding facts this adapter actually received with the lease.

    No lease/binding means no receipt at all (``None``) -- never a placeholder
    built from an expected value.
    """

    binding = getattr(lease, "binding", None)
    if binding is None or not hasattr(binding, "binding_id"):
        return None
    return {
        "binding_id": getattr(binding, "binding_id", ""),
        "generation": getattr(binding, "generation", 0),
        "native_session_id": getattr(binding, "native_session_id", ""),
    }


class PiExecutorUnavailable(RuntimeError):
    """The configured pi command could not be started."""


def summarize_events(lines: Sequence[str]) -> tuple[str, dict[str, Any] | None, str]:
    """Return ``(answer_text, usage, stop_reason)`` from pi's JSONL.

    ``turn_end`` is the last complete assistant turn; ``agent_end`` carries the
    whole transcript and is deliberately ignored (it repeats every message).
    Non-JSON lines are kept as a text fallback so ``mode="text"`` works too.
    """

    text = ""
    plain: list[str] = []
    usage: dict[str, Any] | None = None
    stop = ""
    for line in lines:
        line = line.strip()
        if not line:
            continue
        if not line.startswith("{"):
            plain.append(line)
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            plain.append(line)
            continue
        if event.get("type") != "turn_end":
            continue
        message = event.get("message") or {}
        parts = [c.get("text", "") for c in (message.get("content") or []) if c.get("type") == "text"]
        if parts:
            text = "".join(parts)
        raw_usage = message.get("usage") or {}
        if raw_usage:
            usage = {
                "input": raw_usage.get("input"),
                "output": raw_usage.get("output"),
                "total": raw_usage.get("totalTokens"),
                "cost": (raw_usage.get("cost") or {}).get("total"),
                "model": event.get("responseModel") or raw_usage.get("model"),
            }
        stop = str(message.get("stopReason") or stop)
    if not text and plain:
        text = "\n".join(plain[-40:])
    return text.strip(), usage, stop


def _spawn_without_stdin(argv: Any, **kwargs: Any) -> Any:
    """Start pi with ``stdin`` closed.

    pi reads stdin when it is not a terminal: an *open but empty* pipe means
    "waiting for the prompt to arrive", so it never prints anything and never
    exits.  The generic CLI executor opens a pipe for follow-up messages, which
    is exactly the wrong default for a one-shot harness.
    """

    kwargs["stdin"] = subprocess.DEVNULL
    return subprocess.Popen(argv, **kwargs)


class PiExecutor:
    """One pi process per assignment, plus a drain thread and a JSONL→Report translation."""

    #: The frozen lease travels to the child (``XYS_PROFILE`` + the workspace
    #: anchor) and the adapter returns the receipt it was handed with it, so a
    #: lease-needing ticket is allowed through.
    supports_binding = True

    def __init__(
        self,
        command: Sequence[str] | str,
        *,
        mode: str = "json",
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        popen: Any = _spawn_without_stdin,
        log_limit: int = 2000,
        sandbox: Any = None,
    ) -> None:
        if mode not in {"json", "text"}:
            raise ValueError(f"mode must be 'json' or 'text', got {mode!r}")
        if isinstance(command, str):
            argv = shlex.split(command)
        else:
            argv = list(command)
        if not argv:
            raise ValueError("executor.command must not be empty")
        self.command = argv
        self.cwd = cwd
        self._env = dict(env) if env else None
        self._popen = popen
        self.log_limit = log_limit
        #: None = 本机直跑（旧行为）；非 None = 每条命令套 OS 级可写边界。
        self.sandbox = sandbox
        self.mode = mode
        self._procs: dict[str, Any] = {}
        self._lines: dict[str, deque[str]] = {}
        self._drains: dict[str, threading.Thread] = {}
        #: The lease of the hand-off in progress, set by ``hand_off_session``.
        self._lease: Any = None

    # -- ExecutorPort -------------------------------------------------------

    def hand_off(self, mandate: Mandate, work: WorkRef) -> Assignment:
        handle = f"cli-{uuid.uuid4().hex[:12]}"
        environment = dict(os.environ)
        if self._env:
            environment.update(self._env)
        environment["XYS_WORKSPACE"] = work.workspace
        environment["XYS_BRANCH"] = work.branch
        environment["XYS_SCOPE"] = ",".join(mandate.scope_paths)
        environment["XYS_ACTIONS"] = ",".join(sorted(mandate.allowed_actions))
        environment["XYS_MAX_ROUNDS"] = str(mandate.max_rounds)
        environment["XYS_SUMMARY"] = work.summary
        ticket_id = ticket_id_from_dispatch_key(work.dispatch_key)
        if ticket_id:
            environment["XYS_TICKET_ID"] = ticket_id
        profile_id = _lease_profile(self._lease)
        if profile_id:
            environment["XYS_PROFILE"] = profile_id
        anchor = self._write_handoff(work, ticket_id, profile_id, time.time())
        argv = self.command
        if self.sandbox is not None:
            # 边界不是一句话：命令从 bwrap 里起，根只读、只有白名单可写。
            argv = self.sandbox.wrap(argv, cwd=self.cwd)
            environment.update(self.sandbox.env())
        try:
            process = self._popen(
                argv,
                cwd=self.cwd,
                env=environment,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
            )
        except FileNotFoundError as exc:
            self._drop_anchor(anchor)
            raise PiExecutorUnavailable(
                f"executor command not found: {self.command[0]!r}; "
                "fix [executor] command in the config"
            ) from exc
        except OSError as exc:
            self._drop_anchor(anchor)
            raise PiExecutorUnavailable(f"cannot start {self.command!r}: {exc}") from exc
        self._procs[handle] = process
        buffer: deque[str] = deque(maxlen=MAX_LINES)
        self._lines[handle] = buffer
        thread = threading.Thread(
            target=self._drain,
            args=(handle, process, buffer),
            name=f"pi-drain-{handle}",
            daemon=True,
        )
        thread.start()
        self._drains[handle] = thread
        return handle

    def hand_off_session(self, mandate: Mandate, work: WorkRef, lease: Any) -> Assignment:
        """Hand off with the frozen lease ``loop._dispatch`` obtained for it.

        Delegating back through ``hand_off`` keeps a subclass override in
        charge; the receipt is filled only from a lease that actually carried a
        binding.  ``None`` means "no receipt came back", never a placeholder.
        """

        self._lease = lease
        try:
            assignment = self.hand_off(mandate, work)
        finally:
            self._lease = None
        receipt = _lease_receipt(lease)
        if receipt is None:
            return assignment if isinstance(assignment, Assignment) else Assignment(str(assignment))
        return Assignment(str(assignment), receipt=receipt)

    def deliver(self, assignment: Assignment, message: Message) -> Delivery:
        process = self._procs.get(assignment)
        if process is None:
            return Delivery(False, f"unknown assignment {assignment!r}")
        if message.intent == "probe":
            return self._probe(assignment, process)
        if process.poll() is not None:
            return Delivery(False, f"process already exited with {process.returncode}")
        try:
            assert process.stdin is not None
            process.stdin.write(message.text + "\n")
            process.stdin.flush()
        except (BrokenPipeError, ValueError) as exc:
            return Delivery(False, f"stdin closed: {exc}")
        return Delivery(True, "written to stdin")

    def stop(self, assignment: Assignment, reason: str) -> None:
        self._kill(assignment)
        self._join(assignment)
        self._lines.pop(assignment, None)

    def close(self) -> None:
        for handle in list(self._procs):
            self.stop(handle, "executor closed")
        for handle in list(self._drains):
            self._join(handle)
        self._lines.clear()

    def __enter__(self) -> "PiExecutor":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -- internals ---------------------------------------------------------

    def _workspace_dir(self, workspace: str) -> Path | None:
        """The directory the anchor belongs in, or None when it does not exist."""

        if not isinstance(workspace, str) or not workspace.strip():
            return None
        path = Path(workspace).expanduser()
        if not path.is_absolute():
            base = Path(self.cwd).expanduser() if self.cwd else Path.cwd()
            path = base / path
        return path if path.is_dir() else None

    def _write_handoff(
        self, work: WorkRef, ticket_id: str, profile_id: str, started_at: float
    ) -> Path | None:
        """Write ``<workspace>/.xys-handoff.json`` without overwriting one."""

        if not ticket_id:
            return None
        directory = self._workspace_dir(work.workspace)
        if directory is None:
            return None
        payload = {
            "ticket_id": ticket_id,
            "profile": profile_id,
            "workspace": work.workspace,
            "started_at": started_at,
        }
        text = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        base = directory / HANDOFF_FILE
        for index in range(HANDOFF_COPIES):
            target = (
                base
                if index == 0
                else base.with_name(f"{HANDOFF_PREFIX}.{index}.json")
            )
            try:
                with target.open("x", encoding="utf-8") as handle:
                    handle.write(text)
            except FileExistsError:
                continue
            except OSError:
                return None
            return target
        return None

    @staticmethod
    def _drop_anchor(anchor: Path | None) -> None:
        if anchor is None:
            return
        try:
            anchor.unlink()
        except OSError:
            pass

    def _probe(self, handle: str, process: Any) -> Delivery:
        code = process.poll()
        buffer = self._lines.get(handle)
        lines = list(buffer) if buffer is not None else []
        text, usage, stop = summarize_events(lines) if self.mode == "json" else ("\n".join(lines).strip(), None, "")

        if code is None:
            return Delivery(
                True,
                "running",
                Report(
                    status=REPORT_PROGRESS,
                    summary=text[-SUMMARY_CHARS:],
                    at=time.time(),
                    usage=usage,
                    raw_status=stop,
                ),
            )

        self._join(handle)
        self._close(process)
        self._procs.pop(handle, None)
        self._lines.pop(handle, None)
        summary = (text or "\n".join(lines)).strip()[-self.log_limit :]
        return Delivery(
            True,
            f"exit {code}",
            Report(
                status=REPORT_READY if code == 0 else REPORT_FAILED,
                summary=summary,
                at=time.time(),
                usage=usage,
                raw_status=stop or f"exit {code}",
            ),
        )

    def _kill(self, assignment: Assignment) -> None:
        process = self._procs.pop(assignment, None)
        if process is None:
            return
        if process.poll() is not None:
            self._close(process)
            return
        try:
            process.terminate()
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
        except (OSError, ProcessLookupError):
            pass
        self._close(process)

    def _drain(self, handle: str, process: Any, buffer: deque[str]) -> None:
        stream = process.stdout
        if stream is None:
            return
        try:
            for line in stream:
                buffer.append(line.rstrip("\n"))
        except (OSError, ValueError):
            return

    def _join(self, handle: str) -> None:
        thread = self._drains.pop(handle, None)
        if thread is not None and thread.is_alive():
            thread.join(timeout=2)

    @staticmethod
    def _close(process: Any) -> None:
        for stream in (process.stdin, process.stdout, process.stderr):
            try:
                if stream is not None:
                    stream.close()
            except (OSError, ValueError):
                pass


__all__ = ["PiExecutor", "summarize_events", "ticket_id_from_dispatch_key"]
