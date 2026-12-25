"""Admission: may this event start work?

Three outcomes only: Admit, Candidate, Reject(reason).  A message is an input
to the decision; it cannot change the policy.

Capability admission is deliberately fail-closed: if a request declares
``needs`` and the table is unavailable, the request is refused instead of being
admitted on an untested assumption.  A refusal names every missing id, both in
``reason`` (for humans and the reply note) and in ``Decision.missing`` (for the
caller, so nobody has to parse text).
"""

from __future__ import annotations

from .capabilities import CapabilityTable
from .ticket import covers_path
from .types import (
    BOT,
    DECISION_ADMIT,
    DECISION_CANDIDATE,
    DECISION_REJECT,
    PERSON,
    Decision,
    Policy,
    Trigger,
)


def _where(trigger: Trigger) -> str:
    thread = trigger.thread or "-"
    return f"source={trigger.source_id} thread={thread} actor={trigger.actor}"


def _capability_gap(
    trigger: Trigger,
    policy: Policy,
    capabilities: CapabilityTable | None,
) -> Decision | None:
    """Return a refusal when ``needs`` cannot be met, else ``None``."""

    needs = tuple(dict.fromkeys(trigger.work.needs))
    if not needs:
        return None
    where = _where(trigger)
    if capabilities is None:
        # Cannot check the table: refuse rather than let an unverified claim
        # through.  This is the difference between "no needs" and "cannot tell".
        return Decision(
            DECISION_REJECT,
            "capability_table_unavailable",
            where,
            missing=needs,
        )
    unknown = tuple(sorted(need for need in needs if need not in capabilities))
    if unknown:
        return Decision(
            DECISION_REJECT,
            "unknown_capability:" + ",".join(unknown),
            where,
            missing=unknown,
        )
    executor = trigger.work.executor or policy.default_executor
    if not executor:
        return Decision(
            DECISION_REJECT,
            "needs_without_executor:" + ",".join(needs),
            where,
            missing=needs,
        )
    granted = policy.can_use.get(executor, frozenset())
    not_granted = tuple(sorted(need for need in needs if need not in granted))
    if not_granted:
        return Decision(
            DECISION_REJECT,
            f"capability_not_granted:{executor}:" + ",".join(not_granted),
            where,
            missing=not_granted,
        )
    return None


def admit(
    trigger: Trigger,
    policy: Policy,
    capabilities: CapabilityTable | None = None,
) -> Decision:
    """Decide one trigger against the team policy.

    ``where`` is filled for every outcome, not only rejections: a decision
    without a location cannot be acted on.
    """

    where = _where(trigger)

    if trigger.actor_kind not in (PERSON, BOT):
        return Decision(DECISION_REJECT, "unknown_actor_kind", where)

    if trigger.actor_kind == BOT:
        if trigger.actor not in policy.allowed_bots:
            return Decision(DECISION_REJECT, "bot_not_allowed", where)
        # A bot may produce a candidate; it may never produce a firm request.
        return Decision(DECISION_CANDIDATE, "bot_can_only_propose", where)

    if trigger.actor not in policy.allowed_people:
        return Decision(DECISION_REJECT, "actor_not_allowed", where)
    if not trigger.mentions_agent:
        return Decision(DECISION_REJECT, "not_explicit_request", where)
    if not trigger.text.strip():
        return Decision(DECISION_REJECT, "empty_request", where)

    requested = trigger.work.scope_paths or policy.default_scope_paths
    if any(not isinstance(path, str) or not path.strip() for path in requested):
        return Decision(DECISION_REJECT, "empty_scope", where)

    if policy.allowed_scope_roots:
        for path in requested:
            if not any(
                covers_path(root, path) for root in policy.allowed_scope_roots
            ):
                return Decision(
                    DECISION_REJECT,
                    f"scope_outside_policy:{path or '.'}",
                    where,
                )

    capability_refusal = _capability_gap(trigger, policy, capabilities)
    if capability_refusal is not None:
        return capability_refusal

    return Decision(DECISION_ADMIT, "", where)
