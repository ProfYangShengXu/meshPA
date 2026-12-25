"""One MCP entry per native session, plus leases and collection.

The host (superagent) issues one binding per session (``A27``).  This adapter
turns that binding into something an executor can *see*: a named entry in the
executor's MCP config (``aio-<session>``), whose command pins
``--profile <id>@<revision>``.

Why one entry per session instead of one shared entry:

    session A starts -> shared entry says coding@2
    session B starts -> shared entry is overwritten to review@1
    => A's next tool call runs under B's identity, silently

Overwrite is silent: A does not error out, it just "loses permissions".
So the entry name carries the session, and the identity is frozen in argv.

Why argv and not environment: when the gateway is a *Windows* process started
from WSL (``python.exe -m app.main``), environment variables do not cross the
boundary unless listed in ``WSLENV`` -- ``AIMCP_PROFILE`` is dropped without a
word and the session quietly degrades to unbound.  ``--profile`` cannot be
dropped by an interop layer.

Reclamation is not a background daemon: the loop calls :meth:`gc` at handoff
and at settle.  A resident watcher here would be a second scheduler deciding
"who still deserves an identity" -- that decision belongs to the loop.
"""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

ENTRY_PREFIX = "aio-"
SESSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")
DEFAULT_TTL = 7200


class EntryError(RuntimeError):
    """The entry store could not be written or the identity is malformed."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


@dataclass
class EntryLease:
    session: str
    server: str
    profile: str
    revision: int
    created_at: float
    expires_at: float
    ticket_id: str = ""
    meta: dict[str, Any] = field(default_factory=dict)

    def expired(self, now: float) -> bool:
        return now >= self.expires_at


def _read_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8") or "{}")
    except json.JSONDecodeError as exc:
        raise EntryError("BAD_CONFIG", f"{path} is not valid JSON: {exc}") from exc
    return data if isinstance(data, dict) else {}


def _write_json(path: Path, data: dict[str, Any]) -> None:
    """Write a temp file then replace: a half-written JSON blocks every start."""

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


class McpEntryRegistry:
    """``mcpServers`` entries for live sessions + their leases.

    ``config`` is the executor's MCP config (pi: ``~/.pi/agent/mcp.json``).
    Leases live in a sidecar next to it so a crash cannot leave an entry that
    the host has forgotten about.
    """

    def __init__(
        self,
        config: str | Path,
        *,
        repo: str,
        python: str,
        objects_path: str,
        ttl: int = DEFAULT_TTL,
        now: Any = time.time,
    ) -> None:
        self.config = Path(config).expanduser()
        self.repo = str(repo)
        self.python = str(python)
        self.objects_path = str(objects_path)
        self.ttl = max(60, int(ttl))
        self._now = now

    # -- paths -------------------------------------------------------------

    @property
    def leases_path(self) -> Path:
        return self.config.with_suffix(self.config.suffix + ".leases.json")

    # -- leases ------------------------------------------------------------

    def leases(self) -> list[EntryLease]:
        raw = _read_json(self.leases_path).get("leases") or {}
        out: list[EntryLease] = []
        for name, item in raw.items():
            if not isinstance(item, dict):
                continue
            out.append(
                EntryLease(
                    session=str(item.get("session") or name),
                    server=str(item.get("server") or f"{ENTRY_PREFIX}{name}"),
                    profile=str(item.get("profile") or ""),
                    revision=int(item.get("revision") or 0),
                    created_at=float(item.get("created_at") or 0),
                    expires_at=float(item.get("expires_at") or 0),
                    ticket_id=str(item.get("ticket_id") or ""),
                    meta=dict(item.get("meta") or {}),
                )
            )
        return out

    def _save_leases(self, leases: list[EntryLease]) -> None:
        _write_json(self.leases_path, {"version": 1, "leases": {x.session: asdict(x) for x in leases}})

    # -- command -----------------------------------------------------------

    def command(self, *, profile: str, revision: int, session: str) -> list[str]:
        inner = (
            f"cd {self.repo} && exec {self.python} -m app.main --serve --encoder hashing "
            f"--capability-objects {self.objects_path} --profile {profile}@{revision}"
        )
        # The trailing argv carries caller/session for `ps`; neither is identity.
        return ["bash", "-c", inner, "superagent", session]

    # -- actions -----------------------------------------------------------

    def ensure(
        self,
        *,
        session: str,
        profile: str,
        revision: int,
        ticket_id: str = "",
        ttl: int | None = None,
    ) -> EntryLease:
        """Idempotent: the same session name yields the same entry, no duplicates."""

        session = str(session or "").strip()
        if not SESSION_RE.match(session):
            raise EntryError("BAD_SESSION", f"session name not usable as an entry name: {session!r}")
        if not profile:
            raise EntryError("BAD_PROFILE", "profile must not be empty")

        now = self._now()
        server = f"{ENTRY_PREFIX}{session}"
        lease = EntryLease(
            session=session,
            server=server,
            profile=profile,
            revision=int(revision),
            created_at=now,
            expires_at=now + (self.ttl if ttl is None else max(60, int(ttl))),
            ticket_id=ticket_id,
        )

        data = _read_json(self.config)
        servers = dict(data.get("mcpServers") or {})
        servers[server] = {
            "command": "bash",
            "args": self.command(profile=profile, revision=int(revision), session=session)[1:],
            "description": f"AIO session {profile}@{int(revision)} (lease until {int(lease.expires_at)})",
        }
        data["mcpServers"] = servers
        _write_json(self.config, data)

        leases = [x for x in self.leases() if x.session != session]
        leases.append(lease)
        self._save_leases(leases)
        return lease

    def drop(self, session: str) -> dict[str, Any]:
        server = f"{ENTRY_PREFIX}{session}"
        data = _read_json(self.config)
        servers = dict(data.get("mcpServers") or {})
        removed = servers.pop(server, None) is not None
        if removed:
            data["mcpServers"] = servers
            _write_json(self.config, data)
        leases = self.leases()
        kept = [x for x in leases if x.session != session]
        if len(kept) != len(leases):
            self._save_leases(kept)
        return {"session": session, "entry_removed": removed, "lease_removed": len(kept) != len(leases)}

    def gc(self, *, apply: bool = True) -> dict[str, Any]:
        """Three kinds of garbage; never touches entries without the ``aio-`` prefix."""

        now = self._now()
        data = _read_json(self.config)
        servers = dict(data.get("mcpServers") or {})
        leases = self.leases()

        expired: list[str] = []
        orphan_entry: list[str] = []
        dropped: list[str] = []
        kept: list[EntryLease] = []

        for lease in leases:
            if lease.server not in servers:
                dropped.append(lease.session)
                continue
            if lease.expired(now):
                expired.append(lease.server)
                servers.pop(lease.server, None)
                continue
            kept.append(lease)

        live = {x.server for x in kept}
        for name in list(servers):
            if not name.startswith(ENTRY_PREFIX) or name in live:
                continue
            orphan_entry.append(name)
            servers.pop(name, None)

        changed = bool(expired or orphan_entry or dropped)
        if apply and changed:
            data["mcpServers"] = servers
            _write_json(self.config, data)
            self._save_leases(kept)

        return {
            "applied": bool(apply and changed),
            "expired_removed": expired,
            "orphan_entry_removed": orphan_entry,
            "lease_dropped": dropped,
            "alive": [x.session for x in kept],
            "entries_total": len(servers),
        }


__all__ = ["DEFAULT_TTL", "ENTRY_PREFIX", "EntryError", "EntryLease", "McpEntryRegistry"]
