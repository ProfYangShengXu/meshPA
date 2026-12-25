"""Resource claims: one canonical resource, one writer at a time.

Two agents editing one repository collide on files; two agents on two
repositories do not.  The unit of mutual exclusion is therefore the
*resource*, not the workspace string and not the agent.  A workspace is only
an alias for the canonical resource id: ``demo``, ``./demo/`` and
``demo\\`` all name the same resource, so all three must contend for the same
claim.

The board is derived from live attempts, not from the seven-row stage table.
A ticket that reported ``ready`` while its background process is still
writing keeps its claim; the old rule ("only ``stage == working``") released
the resource at exactly that moment (architecture review section 13.1).  Old
ledger rows that predate attempts still work: a ``working`` ticket without an
assignment is treated as a legacy claim, and a raw ``{workspace: ticket}``
mapping can still seed a board.

A claim is identified by an attempt key, not just by the ticket.  A second
write node of the *same* ticket is not the same holder as the first one and
must not reuse the old lock.  Re-entering with the same claim key is
idempotent, which keeps retries safe.
"""

from __future__ import annotations

import posixpath
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

from .types import Stage

#: Claim modes.  The board currently admits one holder per resource, so a
#: ``read`` claim is exclusive too; the field exists so the persisted shape
#: matches section 13.2 and a future reader can share.
READ = "read"
WRITE = "write"
MODES = frozenset({READ, WRITE})

#: Attempt statuses that mean "this attempt can no longer write".  Kept as
#: strings so ``slot`` does not import ``rebuild`` (which imports ``slot``).
TERMINAL_ATTEMPT_STATUSES = frozenset({"done", "cancelled"})


def resource_id(workspace: object) -> str:
    """Return the canonical id a workspace string is an alias for.

    The transform is lexical and pure: separators are unified, ``.``/``..``
    and repeated separators are folded, trailing separators are dropped, and
    a Windows drive letter is lower-cased.  No filesystem call is made, so two
    spellings of one directory meet only when they are lexically the same.
    """

    if not isinstance(workspace, str):
        return ""
    raw = workspace.strip().replace("\\", "/")
    if not raw:
        return ""
    normalised = posixpath.normpath(raw)
    if normalised == ".":
        return ""
    if len(normalised) >= 2 and normalised[1] == ":":
        # Drive paths are case-insensitive on Windows: ``C:\\Work`` and
        # ``c:/work`` are one resource, while a POSIX path stays case-sensitive.
        normalised = normalised.lower()
    elif normalised.startswith("//"):
        # A UNC share is case-insensitive for the same reason.
        normalised = normalised.lower()
    return normalised


def has_live_work(ticket: object) -> bool:
    """True while the ticket's current attempt can still write.

    The last report is the freshest word on background work (the same rule as
    ``Ticket.snapshot``).  A ticket whose turn ended and has no background
    process is done writing even though its assignment id is still on the
    record.  A dispatched-but-unfinished attempt is live.
    """

    report = getattr(ticket, "last_report", None)
    background = (
        bool(getattr(report, "background_running", False))
        if report is not None
        else bool(getattr(ticket, "background_running", False))
    )
    if background:
        return True
    return bool(getattr(ticket, "assignment", None)) and not bool(
        getattr(ticket, "assignment_done", False)
    )


def _claim_key(ticket: object) -> str:
    ticket_id = str(getattr(ticket, "id", "") or "")
    rounds = int(getattr(ticket, "rounds", 0) or 0)
    return f"{ticket_id}:r{rounds}" if rounds else ticket_id


def _is_cancelled(ticket: object, cancelled: Iterable[str]) -> bool:
    keys = {str(getattr(ticket, "key", "") or ""), str(getattr(ticket, "id", "") or "")}
    return any(key and key in cancelled for key in keys)


def _order(ticket: object) -> tuple[float, str]:
    return (float(getattr(ticket, "created_at", 0.0) or 0.0), str(getattr(ticket, "id", "")))


@dataclass(frozen=True)
class Claim:
    """One attempt's hold on one canonical resource."""

    resource_id: str
    ticket_id: str
    claim_id: str
    mode: str = WRITE


def claim_for_ticket(ticket: object) -> Claim | None:
    """The claim one ticket's live (or legacy) attempt holds, if any."""

    rid = resource_id(getattr(ticket, "workspace", ""))
    ticket_id = str(getattr(ticket, "id", "") or "")
    if not rid or not ticket_id or getattr(ticket, "done", False):
        return None
    if has_live_work(ticket):
        return Claim(rid, ticket_id, _claim_key(ticket), WRITE)
    if getattr(ticket, "stage", None) == Stage.WORKING:
        # Legacy ledger rows predate attempts: a working ticket still holds.
        return Claim(rid, ticket_id, _claim_key(ticket), WRITE)
    return None


@dataclass
class SlotBoard:
    """Who currently holds each resource, keyed by canonical resource id."""

    holders: dict[str, Claim] = field(default_factory=dict)

    def __post_init__(self) -> None:
        # Accept the historical ``{workspace: ticket_id}`` mapping too; old
        # boards (and hand-written fixtures) stay readable.
        normalised: dict[str, Claim] = {}
        for key, value in self.holders.items():
            rid = resource_id(key)
            if not rid:
                continue
            if isinstance(value, Claim):
                claim = Claim(rid, value.ticket_id, value.claim_id, value.mode)
            else:
                ticket_id = str(value)
                claim = Claim(rid, ticket_id, ticket_id, WRITE)
            normalised.setdefault(rid, claim)
        self.holders = normalised

    # -- rebuild ---------------------------------------------------------

    @classmethod
    def from_tickets(
        cls,
        tickets: Iterable[object],
        attempts: Mapping[str, Any] | Iterable[Any] | None = None,
        cancelled: Iterable[str] = (),
    ) -> "SlotBoard":
        """Rebuild the board from tickets, or from their live attempts.

        ``attempts`` is the ``rebuild`` attempt map when the caller has one.
        Without it the ticket's own live-attempt fields are used, which is
        what a pass uses (they are always fresher than a cached attempt map).
        """

        if attempts is not None:
            return cls.from_attempts(tickets, attempts, cancelled)
        board = cls()
        for ticket in sorted(tickets, key=_order):
            if _is_cancelled(ticket, cancelled):
                continue
            claim = claim_for_ticket(ticket)
            if claim is not None:
                board.holders.setdefault(claim.resource_id, claim)
        return board

    @classmethod
    def from_attempts(
        cls,
        tickets: Iterable[object],
        attempts: Mapping[str, Any] | Iterable[Any],
        cancelled: Iterable[str] = (),
    ) -> "SlotBoard":
        """Rebuild only from *non-terminal* attempts.

        A ticket with no live attempt falls back to its own state so legacy
        rows (``working``, no rounds) are not silently freed on an upgrade.
        """

        values = attempts.values() if isinstance(attempts, Mapping) else attempts
        live: dict[str, Any] = {}
        for attempt in values:
            if getattr(attempt, "status", "") in TERMINAL_ATTEMPT_STATUSES:
                continue
            ticket_id = str(getattr(attempt, "ticket_id", "") or "")
            if not ticket_id:
                continue
            current = live.get(ticket_id)
            if current is None or int(getattr(attempt, "round", 0)) >= int(
                getattr(current, "round", 0)
            ):
                live[ticket_id] = attempt

        board = cls()
        for ticket in sorted(tickets, key=_order):
            if getattr(ticket, "done", False) or _is_cancelled(ticket, cancelled):
                continue
            attempt = live.get(str(getattr(ticket, "id", "") or ""))
            if attempt is not None:
                rid = resource_id(getattr(ticket, "workspace", ""))
                if rid:
                    claim_id = str(
                        getattr(attempt, "dispatch_key", "") or _claim_key(ticket)
                    )
                    board.holders.setdefault(
                        rid, Claim(rid, str(ticket.id), claim_id, WRITE)
                    )
                continue
            claim = claim_for_ticket(ticket)
            if claim is not None:
                board.holders.setdefault(claim.resource_id, claim)
        return board

    # -- queries ---------------------------------------------------------

    def claim_for(self, workspace: str) -> Claim | None:
        return self.holders.get(resource_id(workspace))

    def holder(self, workspace: str) -> str | None:
        claim = self.claim_for(workspace)
        return claim.ticket_id if claim is not None else None

    def free(self, workspace: str) -> bool:
        rid = resource_id(workspace)
        return not rid or rid not in self.holders

    def held_resources(self) -> dict[str, str]:
        """``resource id -> ticket id``, the shape ``rebuild`` persists."""

        return {rid: claim.ticket_id for rid, claim in self.holders.items()}

    # -- mutation --------------------------------------------------------

    def try_acquire(
        self,
        workspace: str,
        ticket_id: str,
        claim_id: str | None = None,
        mode: str = WRITE,
    ) -> bool:
        """Take the resource, or return False without evicting anyone.

        ``claim_id`` identifies the attempt/node.  Re-entering with the same
        claim is idempotent; a different claim id -- including a second write
        node of the same ticket -- is refused while the resource is held.
        """

        rid = resource_id(workspace)
        if not rid or not ticket_id:
            return False
        if mode not in MODES:
            raise ValueError("claim mode must be 'read' or 'write'")
        node = str(claim_id or ticket_id)
        current = self.holders.get(rid)
        if current is None:
            self.holders[rid] = Claim(rid, ticket_id, node, mode)
            return True
        if current.claim_id == node:
            return True
        return False

    def release(self, ticket_id: str) -> None:
        for rid, claim in list(self.holders.items()):
            if claim.ticket_id == ticket_id:
                del self.holders[rid]

    def release_claim(self, ticket_id: str, claim_id: str) -> None:
        for rid, claim in list(self.holders.items()):
            if claim.ticket_id == ticket_id and claim.claim_id == str(claim_id):
                del self.holders[rid]

    def release_workspace(self, workspace: str) -> None:
        self.holders.pop(resource_id(workspace), None)
