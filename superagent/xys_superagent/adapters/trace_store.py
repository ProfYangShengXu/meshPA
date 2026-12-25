"""Read-only pointer from an attempt to its executor process transcript.

The ledger records *that* an attempt was dispatched and *what* the executor
reported, but the agent's process data (pi's JSONL stream) lives in the
contactor's own SQLite store, inside a ``stdout`` artifact of the task.  This
module locates that transcript and extracts only the header facts (session id,
start time, cwd) so a ledger row can point at it without copying megabytes of
process data.

Strictly read-only and exception-swallowing on purpose: a missing or locked
contactor database must never crash the poll loop.  Only the first JSONL line
is parsed; the full text is measured, never decoded into objects.  Stdlib
only, no core imports.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import urllib.parse
from typing import Any, Mapping

#: Default contactor store when ``[executor].tasks_db`` is not configured.
DEFAULT_TASKS_DB = "C:/Users/45140/AppData/Local/contactor/tasks.db"

_WINDOWS_DRIVE = re.compile(r"^([A-Za-z]):[\\/](.*)$")


def _resolve_tasks_db(config: Any) -> str:
    """Configured path, else the default; map ``C:/...`` to WSL ``/mnt/c/...``."""

    path = ""
    if isinstance(config, Mapping):
        executor = config.get("executor", {})
        if isinstance(executor, Mapping):
            raw = executor.get("tasks_db", "")
            if isinstance(raw, str):
                path = raw.strip()
    if not path:
        path = DEFAULT_TASKS_DB
    if not os.path.exists(path):
        match = _WINDOWS_DRIVE.match(path)
        if match:
            drive, rest = match.group(1).lower(), match.group(2).replace("\\", "/")
            candidate = f"/mnt/{drive}/{rest}"
            if os.path.exists(candidate):
                return candidate
    return path


_TASK_QUERY = (
    "SELECT taskId, contextId, agent, state, artifacts"
    " FROM tasks WHERE taskId = ?"
)


def _read_task_row(path: str, assignment: str) -> Any:
    """Query one task row read-only, tolerating WAL-on-drvfs refusing ``mode=ro``.

    A live WAL database on a Windows drive mounted in WSL can fail with
    ``disk I/O error`` in ``mode=ro`` because SQLite cannot use the ``-shm``
    file.  ``immutable=1`` reads the main file without locks, which is enough
    for a pointer lookup and never writes anything.
    """

    quoted = urllib.parse.quote(path, safe="/:") if path.startswith("/") else path
    last_error: Exception | None = None
    for suffix in ("?mode=ro", "?mode=ro&immutable=1"):
        connection: sqlite3.Connection | None = None
        try:
            connection = sqlite3.connect(f"file:{quoted}{suffix}", uri=True, timeout=5.0)
            return connection.execute(_TASK_QUERY, (str(assignment),)).fetchone()
        except sqlite3.Error as exc:
            last_error = exc
        finally:
            if connection is not None:
                try:
                    connection.close()
                except sqlite3.Error:
                    pass
    if last_error is not None:
        raise last_error
    return None


def _line_count(text: str) -> int:
    if not text:
        return 0
    return text.count("\n") + (0 if text.endswith("\n") else 1)


def _load_task(config: Any, assignment: str) -> dict[str, Any] | None:
    """Read one task row's stdout artifact text (read-only, None on failure)."""

    if not assignment:
        return None
    path = _resolve_tasks_db(config)
    if not os.path.exists(path):
        return None
    try:
        row = _read_task_row(path, assignment)
    except Exception:  # noqa: BLE001 - a pointer lookup must never break the loop
        return None
    if row is None:
        return None
    task_id, context_id, agent, state, artifacts_raw = row
    try:
        artifacts = json.loads(artifacts_raw) if artifacts_raw else None
        if isinstance(artifacts, Mapping):
            artifacts = artifacts.get("artifacts")
        if not isinstance(artifacts, list) or not artifacts:
            return None
        artifact = next(
            (
                item
                for item in artifacts
                if isinstance(item, Mapping) and item.get("name") == "stdout"
            ),
            None,
        )
        if artifact is None:
            artifact = artifacts[0]
        if not isinstance(artifact, Mapping):
            return None
        parts = artifact.get("parts")
        if not isinstance(parts, list) or not parts:
            return None
        first = parts[0]
        if not isinstance(first, Mapping):
            return None
        text = first.get("text")
        if not isinstance(text, str) or not text:
            return None
    except Exception:  # noqa: BLE001 - malformed store data is just "no pointer"
        return None
    return {
        "taskId": str(task_id) if task_id is not None else str(assignment),
        "ticket_id": "" if context_id is None else str(context_id),
        "agent": "" if agent is None else str(agent),
        "state": "" if state is None else str(state),
        "artifact_id": str(artifact.get("artifactId", "") or ""),
        "name": str(artifact.get("name") or "stdout"),
        "text": text,
    }


def locate_transcript(config: Any, assignment: str) -> dict[str, Any] | None:
    """Locate the process transcript for ``assignment`` in contactor's store.

    Returns ``None`` for every failure mode (no database, unknown task, broken
    artifacts JSON, non-JSON first line) instead of raising, because the caller
    is the live poll loop.
    """

    found = _load_task(config, assignment)
    if found is None:
        return None
    text = found["text"]
    try:
        first_line = text.split("\n", 1)[0].strip()
        header = json.loads(first_line)
        if not isinstance(header, Mapping):
            return None
    except Exception:  # noqa: BLE001 - malformed store data is just "no pointer"
        return None
    return {
        "store": "contactor.tasks",
        "taskId": found["taskId"],
        "ticket_id": found["ticket_id"],
        "agent": found["agent"],
        "state": found["state"],
        "artifact_id": found["artifact_id"],
        "name": found["name"],
        "bytes": len(text),
        "lines": _line_count(text),
        "session_id": str(header.get("id", "") or ""),
        "session_started_at": str(header.get("timestamp", "") or ""),
        "cwd": str(header.get("cwd", "") or ""),
    }


def load_transcript(config: Any, assignment: str) -> dict[str, Any] | None:
    """Return the stdout artifact text plus its task metadata, or ``None``.

    Used by the ``trace`` CLI: unlike :func:`locate_transcript` it does not
    require a parseable first line, because the parser skips bad lines itself.
    """

    found = _load_task(config, assignment)
    if found is None:
        return None
    text = found["text"]
    return {
        "taskId": found["taskId"],
        "ticket_id": found["ticket_id"],
        "agent": found["agent"],
        "state": found["state"],
        "artifact_id": found["artifact_id"],
        "bytes": len(text),
        "lines": _line_count(text),
        "text": text,
    }


def load_transcript_text(config: Any, assignment: str) -> str | None:
    """Return only the raw pi JSONL text for ``assignment``, or ``None``."""

    found = load_transcript(config, assignment)
    return None if found is None else found["text"]
