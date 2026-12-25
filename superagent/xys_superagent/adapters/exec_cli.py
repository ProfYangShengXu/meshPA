"""Hand work to an arbitrary command line.

The second executor implementation exists to prove the port is real: swapping
it for the bridge-backed one changes ``app/build.py`` and nothing in ``core/``
or ``ports/``.  The mandate travels as environment variables, the log stays on
the pipe, and a missing executable raises instead of pretending to start.

The environment also answers "which ticket is this?": ``XYS_TICKET_ID`` (the id
already inside ``work.dispatch_key``, never a guess) and ``XYS_PROFILE`` (only
when a frozen lease was granted, never a default).  Next to it, the same four
facts are written to ``<workspace>/.xys-handoff.json`` so the middle layer can
attach an artifact to a ticket by reading the workspace instead of guessing
from mtime.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import time
import uuid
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


class ExecutorUnavailable(RuntimeError):
    """The configured command could not be started."""


#: The anchor file written into the workspace at hand-off time.
HANDOFF_PREFIX = ".xys-handoff"
HANDOFF_FILE = f"{HANDOFF_PREFIX}.json"
#: A second attempt in the same workspace must not erase the first one.
HANDOFF_COPIES = 100


def ticket_id_from_dispatch_key(dispatch_key: str) -> str:
    """The ticket id carried by a dispatch key ``<ticket_id>:r<round>``.

    ``app/loop.py`` builds every dispatch key as ``f"{ticket.id}:r{rounds + 1}"``
    and ``core/rebuild.py`` rebuilds the same shape, so the id is *already* on
    the work reference the executor receives -- this reads that field instead of
    adding a second way to pass the same fact.

    A key with another shape (a caller's own dedup id) yields ``""``: an
    unknown ticket is reported as unknown, never guessed from a prefix.
    """

    head, separator, tail = str(dispatch_key or "").strip().rpartition(":r")
    if not separator or not head or not tail.isdigit() or int(tail) < 1:
        return ""
    return head


def _lease_profile(lease: Any) -> str:
    """The profile id of a frozen lease; ``""`` when no lease was granted."""

    profile_id = getattr(getattr(lease, "profile", None), "profile_id", "")
    return profile_id if isinstance(profile_id, str) else ""


def _lease_receipt(lease: Any) -> dict[str, Any] | None:
    """The binding facts this adapter actually received with the lease.

    No lease/binding means no receipt at all (``None``) -- never a placeholder
    built from an expected value.  The loop records this receipt verbatim.
    """

    binding = getattr(lease, "binding", None)
    if binding is None or not hasattr(binding, "binding_id"):
        return None
    return {
        "binding_id": getattr(binding, "binding_id", ""),
        "generation": getattr(binding, "generation", 0),
        "native_session_id": getattr(binding, "native_session_id", ""),
    }


class CliExecutor:
    """Run one process per assignment; probes read its exit status."""

    #: The frozen lease travels to the child (``XYS_PROFILE`` + the workspace
    #: anchor) and the adapter returns the receipt it was handed with it, so a
    #: lease-needing ticket is allowed through.
    supports_binding = True

    def __init__(
        self,
        command: Sequence[str] | str,
        *,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        popen: Any = subprocess.Popen,
        log_limit: int = 2000,
        sandbox: Any = None,
    ) -> None:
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
        self._procs: dict[str, Any] = {}
        #: The lease of the hand-off in progress, set by ``hand_off_session``.
        #: None means "no frozen identity was granted" -- not "use a default".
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
        # The anchor is written before the process starts: a child that reads
        # it on its first line must find it, not race the parent.  If the
        # process cannot start, the file is removed again -- it marks an
        # attempt that exists, never one that failed to begin.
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
            raise ExecutorUnavailable(
                f"executor command not found: {self.command[0]!r}; "
                "fix [executor] command in the config"
            ) from exc
        except OSError as exc:
            self._drop_anchor(anchor)
            raise ExecutorUnavailable(f"cannot start {self.command!r}: {exc}") from exc
        self._procs[handle] = process
        return Assignment(handle)

    def hand_off_session(self, mandate: Mandate, work: WorkRef, lease: Any) -> Assignment:
        """Hand off with the frozen lease ``loop._dispatch`` obtained for it.

        A command line has no use for the binding, but it does need to know
        *which* identity is doing the work, so the profile id travels as
        ``XYS_PROFILE`` and into the workspace anchor.  Delegating back through
        ``hand_off`` keeps a subclass (``PiExecutor``) on its own override: the
        method is an override of the hand-off, not a second copy of it.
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

    def close(self) -> None:
        for handle in list(self._procs):
            self.stop(handle, "executor closed")

    def __enter__(self) -> "CliExecutor":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -- internals ---------------------------------------------------------

    def _workspace_dir(self, workspace: str) -> Path | None:
        """The directory the anchor belongs in, or None when it does not exist.

        ``workspace`` is a logical name in most deployments and an absolute
        path in the profile deployments; a relative name is resolved against
        the executor's own cwd, which is where the command runs.  A workspace
        that is not a directory has nowhere to put an anchor, and creating it
        here would invent a directory nobody asked for.
        """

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
        """Write ``<workspace>/.xys-handoff.json`` without overwriting one.

        Four keys only: the importer reads a ticket id, an identity, a
        workspace and a start time.  No ticket id means no anchor, because a
        file that cannot name its ticket is the guessing this CU removes.
        ``profile`` is written as an empty string when no lease exists: the key
        is present so a reader can tell "no lease" from "field missing".
        """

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

    def _boundary(self) -> dict[str, Any] | None:
        """执行记录里的边界：strong（bwrap）或 path_guard（降级，带标记）。"""

        if self.sandbox is None:
            return None
        describe = getattr(self.sandbox, "describe", None)
        return describe() if callable(describe) else None

    def _probe(self, handle: str, process: Any) -> Delivery:
        code = process.poll()
        if code is None:
            return Delivery(
                True,
                "running",
                Report(
                    status=REPORT_PROGRESS,
                    summary="",
                    at=time.time(),
                    boundary=self._boundary(),
                ),
            )
        out = self._read(process.stdout)
        err = self._read(process.stderr)
        self._close(process)
        self._procs.pop(handle, None)
        status = REPORT_READY if code == 0 else REPORT_FAILED
        summary = (out or err).strip()[-self.log_limit :]
        boundary = self._boundary()
        if boundary is not None and boundary.get("degraded"):
            # 降级必须写在结果与日志里，不能只存在于文档里。
            summary = f"[sandbox degraded={boundary['degraded']}] {summary}".strip()
        return Delivery(
            True,
            f"exit {code}",
            Report(
                status=status, summary=summary, at=time.time(), boundary=boundary
            ),
        )

    @staticmethod
    def _read(stream: Any) -> str:
        if stream is None:
            return ""
        try:
            return stream.read() or ""
        except (OSError, ValueError):
            return ""

    @staticmethod
    def _close(process: Any) -> None:
        for stream in (process.stdin, process.stdout, process.stderr):
            try:
                if stream is not None:
                    stream.close()
            except (OSError, ValueError):
                pass
