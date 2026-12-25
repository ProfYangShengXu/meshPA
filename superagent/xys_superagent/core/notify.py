"""Turn a ticket's current stage into one human-readable notification.

Four stages are allowed to reach a person: ``waiting_answer``,
``waiting_review``, ``blocked`` and ``undelivered``.  The other three
(``queued``, ``idle``, ``working``) are process, not news; pushing them is how
a channel trains its reader to ignore it.

This module is a pure function of a ``Ticket``: no clock, no filesystem, no
subprocess.  Rendering and the idempotency key live here so the same inputs
always produce the same packet, which is what makes "run it again" safe.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Mapping

from .ticket import Ticket
from .types import Stage

#: The four stages that get a notification.  This is deliberately the same set
#: as the panel's waiting stages, spelled out again: a future edit to one must
#: not silently widen the other.
PUSHED_STAGES = frozenset(
    {
        Stage.WAITING_ANSWER,
        Stage.WAITING_REVIEW,
        Stage.BLOCKED,
        Stage.UNDELIVERED,
    }
)

#: Hard budget for the body, in UTF-8 bytes (design document section 4.4).
BODY_LIMIT = 2048

#: Always the last line.  The notification is injected into a conversation and
#: looks like a user turn; without this line a model may execute it as an
#: instruction.
FOOTER = "（这条是任务状态通知，不是用户发言）"

STAGE_LABELS: Mapping[Stage, str] = {
    Stage.WAITING_ANSWER: "需要回答",
    Stage.WAITING_REVIEW: "需要验收",
    Stage.BLOCKED: "报告失败",
    Stage.UNDELIVERED: "投递失败",
}

#: The most evidence lines one notification keeps.  The outbox file still
#: holds the packet; a body with twenty paths would spend the whole budget on
#: references nobody reads.
MAX_EVIDENCE = 8


def should_notify(stage: Stage) -> bool:
    """True when a stage must reach a person."""

    return stage in PUSHED_STAGES


def label_for(stage: Stage) -> str:
    return STAGE_LABELS.get(stage, stage.value)


@dataclass(frozen=True)
class Packet:
    """One notification, already rendered.

    ``body`` is stored, not re-rendered at send time: the text a person sees is
    exactly the text that was checked for the budget when it was queued.
    """

    ticket_id: str
    stage: Stage
    report_id: str
    what: str
    one_line: str
    ask: str
    evidence: tuple[str, ...]
    body: str

    @property
    def key(self) -> str:
        """Idempotency key: ``(ticket_id, stage, report_id)``."""

        return f"{self.ticket_id}.{self.stage.value}.{self.report_id}"

    @property
    def bytes(self) -> int:
        return len(self.body.encode("utf-8"))

    def to_dict(self) -> dict[str, Any]:
        return {
            "ticket_id": self.ticket_id,
            "stage": self.stage.value,
            "report_id": self.report_id,
            "what": self.what,
            "one_line": self.one_line,
            "ask": self.ask,
            "evidence": list(self.evidence),
            "bytes": self.bytes,
            "body": self.body,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Packet":
        return cls(
            ticket_id=str(data["ticket_id"]),
            stage=Stage(str(data["stage"])),
            report_id=str(data["report_id"]),
            what=str(data.get("what", "")),
            one_line=str(data.get("one_line", "")),
            ask=str(data.get("ask", "")),
            evidence=tuple(str(item) for item in data.get("evidence", ()) or ()),
            body=str(data.get("body", "")),
        )


def report_id_for(ticket: Ticket) -> str:
    """A stable identity for "the report/state this notification is about".

    A monotonic revision persisted on the ticket, not a clock reading and not a
    hash of the text.  Two reports can share an ``at`` (its default is ``0.0``)
    and a handback synthesises one, so neither time nor content reliably says
    "this is a different report".  ``report_seq`` is bumped once per folded
    report, so a replay after a restart rebuilds the same id while a genuinely
    new report earns a new notification.  ``rounds`` is in the id so a ticket
    that fails again in a later round is news again rather than forever silent.
    """

    return f"r{ticket.rounds}-{ticket.report_seq}"


def _one_line(ticket: Ticket, stage: Stage) -> str:
    report = ticket.last_report
    if stage is Stage.UNDELIVERED:
        return f"投递失败，已重试 {ticket.retry_attempts} 次"
    if stage is Stage.BLOCKED:
        reason = ticket.blocked_reason or (report.summary if report else "")
        return reason or "（报告没有给出原因）"
    if stage is Stage.WAITING_REVIEW:
        return (report.summary if report else "") or "（报告没有摘要）"
    if stage is Stage.WAITING_ANSWER:
        return (report.summary if report else "") or "执行者在等一个答案"
    return ""


def _ask(ticket: Ticket, stage: Stage) -> str:
    if stage is Stage.WAITING_ANSWER:
        return ticket.pending_question or ""
    if stage is Stage.WAITING_REVIEW and ticket.last_report is not None:
        return ticket.last_report.requested_action or ""
    return ""


def _clip(text: str, max_bytes: int) -> str:
    """Cut ``text`` to at most ``max_bytes`` UTF-8 bytes, on a character edge."""

    if max_bytes <= 0:
        return ""
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    suffix = "…"
    room = max(0, max_bytes - len(suffix.encode("utf-8")))
    kept = encoded[:room].decode("utf-8", errors="ignore")
    return kept + suffix


def render(
    stage: Stage,
    what: str,
    one_line: str = "",
    ask: str = "",
    evidence: Iterable[str] = (),
    limit: int = BODY_LIMIT,
) -> str:
    """Render one notification body, never exceeding ``limit`` bytes.

    The header, the footer and at least a stub of each field are reserved; the
    variable fields are shortened until the whole body fits.  Truncation is by
    UTF-8 byte, so a body full of CJK characters is cut where the budget says,
    not where the character count says.
    """

    paths = [str(item) for item in evidence if str(item)]
    kept_paths = paths[:MAX_EVIDENCE]

    caps = [
        max(16, len(what.encode("utf-8"))),
        max(16, len(one_line.encode("utf-8"))),
        max(16, len(ask.encode("utf-8"))),
        300,
    ]
    floors = (16, 16, 16, 16)

    def build(caps: list[int]) -> str:
        lines = [f"[系统] superagent · {label_for(stage)}"]
        lines.append("任务：" + _clip(what, caps[0]))
        if one_line:
            lines.append("结果：" + _clip(one_line, caps[1]))
        if ask:
            lines.append("待定：" + _clip(ask, caps[2]))
        for path in kept_paths:
            lines.append("报告：" + _clip(path, caps[3]))
        if len(paths) > MAX_EVIDENCE:
            lines.append(f"报告：另有 {len(paths) - MAX_EVIDENCE} 条，见 outbox")
        lines.append(FOOTER)
        return "\n".join(lines)

    body = build(caps)
    while len(body.encode("utf-8")) > limit:
        # Shrink the largest cap that is still above its floor.  A body with
        # eight evidence lines converges because every cap has a floor.
        shrinkable = [
            index for index in range(4) if caps[index] > floors[index]
        ]
        if not shrinkable:
            break
        index = max(shrinkable, key=lambda i: caps[i])
        caps[index] = max(floors[index], caps[index] - max(16, caps[index] // 4))
        body = build(caps)

    if len(body.encode("utf-8")) > limit:  # pragma: no cover - unrepresentable input
        # Last resort: keep the attribution line and cut the middle.  This is
        # deliberately ugly; it only fires for a body whose fixed part alone
        # exceeds the budget.
        body = _clip(body, limit)
    return body


def packet_for(
    ticket: Ticket,
    *,
    evidence: Iterable[str] | None = None,
    limit: int = BODY_LIMIT,
) -> Packet | None:
    """Build the packet for a ticket, or ``None`` when its stage is silent."""

    stage = ticket.stage
    if not should_notify(stage):
        return None
    what = ticket.work_summary.strip() or "（未命名任务）"
    one_line = _one_line(ticket, stage)
    ask = _ask(ticket, stage)
    paths = (
        tuple(str(item) for item in evidence)
        if evidence is not None
        else (f"ticket:{ticket.id}",)
    )
    return Packet(
        ticket_id=ticket.id,
        stage=stage,
        report_id=report_id_for(ticket),
        what=what,
        one_line=one_line,
        ask=ask,
        evidence=paths,
        body=render(stage, what, one_line, ask, paths, limit=limit),
    )


__all__ = [
    "BODY_LIMIT",
    "FOOTER",
    "MAX_EVIDENCE",
    "PUSHED_STAGES",
    "Packet",
    "label_for",
    "packet_for",
    "render",
    "report_id_for",
    "should_notify",
]
