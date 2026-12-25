"""Where work is handed to.

One ticket, one assignment, one opaque handle.  The core never interprets the
handle; only the adapter knows what it points at.
"""

from __future__ import annotations

from typing import Protocol

from ..core.ticket import Mandate
from ..core.types import Assignment, Delivery, Message, WorkRef


class ExecutorPort(Protocol):
    """Something that accepts work and reports on it.

    An adapter that can carry a frozen session binding declares
    ``supports_binding = True``; a ticket that needs a lease is refused before
    hand-off on any adapter that does not.  The loop reads the attribute with
    ``getattr(..., False)``, so an adapter without the declaration counts as
    unable to carry a binding.  ``hand_off``/``hand_off_session`` must always
    return an :class:`Assignment` (an empty ``receipt`` dict means "explicitly
    observed nothing").
    """

    def hand_off(self, mandate: Mandate, work: WorkRef) -> Assignment:
        """Start the work and return a handle for later messages."""

    def deliver(self, assignment: Assignment, message: Message) -> Delivery:
        """Send a message, or ask for the current state when probing.

        Reports come back through this same call, which is why ``Delivery``
        may carry one.
        """

    def stop(self, assignment: Assignment, reason: str) -> None:
        """End the work, with a reason kept in the ledger."""
