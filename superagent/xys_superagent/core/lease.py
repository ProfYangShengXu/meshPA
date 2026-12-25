"""Single-writer loop lease stored in the ledger's ``meta`` table.

One ledger serves one pass loop.  A process-level lock already refuses a second
connection in the common case, but a crashed process or a lock-less platform
can still leave two loops racing to dispatch and write.  The lease makes the
rule durable and observable: the owner is ``<hostname>:<pid>``, every pass
refreshes ``heartbeat_at``, and a fresh heartbeat owned by another process is a
hard refusal instead of a silent takeover.  Only an expired lease (no
heartbeat for longer than the TTL) may be taken over, which is how a crashed
owner is recovered.

The store is duck-typed: it only needs ``get_meta``/``set_meta``/``delete_meta``.
A store without those methods has no meta table and simply skips leasing.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

#: Meta table key holding the lease JSON.
LEASE_META_NAME = "loop_lease"
#: A lease with no heartbeat for longer than this is considered abandoned.
DEFAULT_LEASE_TTL_S = 60.0


class LeaseHeld(RuntimeError):
    """Another live loop owns the ledger; starting a second writer is refused."""

    def __init__(
        self,
        owner: str,
        heartbeat_at: float,
        now: float,
        ttl_s: float,
        path: str = "",
    ) -> None:
        self.owner = owner
        self.heartbeat_at = heartbeat_at
        self.ttl_s = ttl_s
        age = max(0.0, now - heartbeat_at)
        where = f" for ledger {path}" if path else ""
        super().__init__(
            f"loop lease{where} is held by {owner} "
            f"(heartbeat {age:.0f}s ago, ttl {ttl_s:.0f}s). "
            "Refusing to start a second writer. Stop the process that owns "
            "the lease, or if it is gone wait for the lease to expire and "
            "retry; verify no loop is running before clearing meta "
            f"'{LEASE_META_NAME}'."
        )


@dataclass(frozen=True)
class LoopLease:
    """The durable identity of the one loop allowed to write this ledger."""

    owner: str
    acquired_at: float
    heartbeat_at: float

    def expired(self, now: float, ttl_s: float = DEFAULT_LEASE_TTL_S) -> bool:
        """True when the lease has not been refreshed within ``ttl_s``."""

        return (now - self.heartbeat_at) > ttl_s

    def to_json(self) -> str:
        return json.dumps(
            {
                "owner": self.owner,
                "acquired_at": self.acquired_at,
                "heartbeat_at": self.heartbeat_at,
            },
            ensure_ascii=False,
            sort_keys=True,
        )

    @classmethod
    def parse(cls, raw: Any) -> "LoopLease | None":
        """Parse stored JSON; malformed or missing values mean "no lease"."""

        if raw is None:
            return None
        data: Any = raw
        if isinstance(raw, str):
            try:
                data = json.loads(raw)
            except (TypeError, ValueError):
                return None
        if not isinstance(data, dict):
            return None
        owner = data.get("owner")
        if not isinstance(owner, str) or not owner:
            return None
        try:
            acquired_at = float(data.get("acquired_at", 0.0) or 0.0)
            heartbeat_at = float(data.get("heartbeat_at", 0.0) or 0.0)
        except (TypeError, ValueError):
            return None
        return cls(owner=owner, acquired_at=acquired_at, heartbeat_at=heartbeat_at)


def _meta_store(store: Any) -> bool:
    return all(
        callable(getattr(store, name, None))
        for name in ("get_meta", "set_meta", "delete_meta")
    )


def read_lease(store: Any, name: str = LEASE_META_NAME) -> LoopLease | None:
    if not _meta_store(store):
        return None
    return LoopLease.parse(store.get_meta(name))


def acquire_lease(
    store: Any,
    owner: str,
    now: float,
    *,
    ttl_s: float = DEFAULT_LEASE_TTL_S,
    name: str = LEASE_META_NAME,
) -> tuple[LoopLease, str]:
    """Take or refresh the lease; return ``(lease, action)``.

    ``action`` is ``"acquired"`` (no prior owner), ``"refreshed"`` (same owner
    re-entering, e.g. a restart in the same process) or ``"taken_over"`` (the
    previous owner's heartbeat expired).  A fresh lease owned by someone else
    raises :class:`LeaseHeld` -- it is never silently stolen.
    """

    if not _meta_store(store):
        return LoopLease(owner, now, now), "disabled"
    existing = read_lease(store, name)
    if existing is not None and existing.owner != owner:
        if not existing.expired(now, ttl_s):
            raise LeaseHeld(
                existing.owner,
                existing.heartbeat_at,
                now,
                ttl_s,
                path=str(getattr(store, "path", "") or ""),
            )
        action = "taken_over"
        acquired_at = now
    elif existing is not None:
        action = "refreshed"
        acquired_at = existing.acquired_at or now
    else:
        action = "acquired"
        acquired_at = now
    lease = LoopLease(owner=owner, acquired_at=acquired_at, heartbeat_at=now)
    store.set_meta(name, lease.to_json())
    return lease, action


def heartbeat_lease(
    store: Any,
    owner: str,
    now: float,
    *,
    ttl_s: float = DEFAULT_LEASE_TTL_S,
    name: str = LEASE_META_NAME,
) -> LoopLease:
    """Refresh ``heartbeat_at``; refuse if another owner now holds the lease."""

    if not _meta_store(store):
        return LoopLease(owner, now, now)
    existing = read_lease(store, name)
    if existing is not None and existing.owner != owner:
        raise LeaseHeld(
            existing.owner,
            existing.heartbeat_at,
            now,
            ttl_s,
            path=str(getattr(store, "path", "") or ""),
        )
    acquired_at = existing.acquired_at if existing is not None else now
    lease = LoopLease(owner=owner, acquired_at=acquired_at, heartbeat_at=now)
    store.set_meta(name, lease.to_json())
    return lease


def release_lease(store: Any, owner: str, name: str = LEASE_META_NAME) -> bool:
    """Delete the lease if ``owner`` still holds it.  A stolen lease is untouched."""

    if not _meta_store(store):
        return False
    existing = read_lease(store, name)
    if existing is None or existing.owner != owner:
        return False
    store.delete_meta(name)
    return True
