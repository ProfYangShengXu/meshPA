"""Queue status notifications, then optionally send them.

Two rules shape this module:

* a notification is queued before it is sent, and the queue file is the
  record, so "run it again" cannot push a second copy of the same notice;
* the default is dry-run.  Rendering into files lets a person read the exact
  text before any of it reaches a conversation.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from typing import Callable, Iterable, TextIO

from ..core.notify import Packet, packet_for
from ..core.ticket import Ticket

EvidenceFor = Callable[[Ticket], Iterable[str]]


def ledger_evidence_for(ledger: str) -> EvidenceFor:
    """Point a notification at the ledger row it came from.

    One function, used by both the manual ``notify`` command and the in-loop
    settlement path, so the evidence string cannot drift between the two.
    """

    def evidence(ticket: Ticket) -> Iterable[str]:
        return (f"{ledger}#ticket={ticket.id}",)

    return evidence


@dataclass
class NotifyReport:
    """What one ``notify`` invocation did, for the caller to print and exit on."""

    new: list[Packet] = field(default_factory=list)
    already_pending: int = 0
    sent: list[Packet] = field(default_factory=list)
    failed: list[tuple[Packet, str]] = field(default_factory=list)


class Notifier:
    """Render qualifying tickets into an outbox, and drain it when asked."""

    def __init__(self, outbox: object, channel: object | None = None) -> None:
        self.outbox = outbox
        self.channel = channel

    def run(
        self,
        tickets: Iterable[Ticket],
        *,
        send: bool = False,
        evidence_for: EvidenceFor | None = None,
        out: TextIO | None = None,
        quiet: bool = False,
    ) -> NotifyReport:
        """Queue new notices; print them (dry-run) or send every pending one.

        ``send=False`` never touches the channel.  It still writes the packet
        to the outbox, so the printed text and the queued text are the same
        bytes and a later ``--send`` sends exactly what was reviewed.

        ``quiet=True`` suppresses the dry-run printing.  The loop uses it: a
        notification is queued during settlement every time a stage changes,
        and echoing its body into the pass output would be noise.
        """

        stream = out if out is not None else sys.stdout
        report = NotifyReport()

        ordered = sorted(tickets, key=lambda ticket: (ticket.created_at, ticket.id))
        for ticket in ordered:
            if ticket.done:
                continue
            evidence = evidence_for(ticket) if evidence_for is not None else None
            packet = packet_for(ticket, evidence=evidence)
            if packet is None:
                continue
            if self.outbox.is_sent(packet.key):
                continue
            if self.outbox.put(packet):
                report.new.append(packet)
            else:
                report.already_pending += 1

        if not send:
            if not quiet:
                for packet in report.new:
                    stream.write(packet.body)
                    stream.write("\n\n")
            return report

        if self.channel is None:
            raise ValueError("send=True requires a channel")
        for packet in self.outbox.pending():
            result = self.channel.send(packet, self.outbox.body_path(packet.key))
            if result.ok:
                self.outbox.mark_sent(packet)
                report.sent.append(packet)
            else:
                report.failed.append((packet, result.note))
        return report


__all__ = ["EvidenceFor", "Notifier", "NotifyReport", "ledger_evidence_for"]
