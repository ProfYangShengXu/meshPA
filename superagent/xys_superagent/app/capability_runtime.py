"""Runtime wiring for the §17.4 pair 4 types (capability contract vs provider).

``build_app`` already loads the capability table.  This module turns every row
into the three separated objects and binds them with
:func:`xys_superagent.core.abstractions.bind_provider`, so the startup path
refuses a table whose declared inputs, outputs or side effects cannot be
served by its own provider.  The resulting :class:`ProviderBinding` map is
handed to the loop, which consults it before dispatching a ticket that declares
``needs``.

No second schema: a card is projected from the same ``capabilities.toml`` row.
"""

from __future__ import annotations

from typing import Any

from ..core.abstractions import (
    CapabilityContract,
    CapabilityMixup,
    Provider,
    ProviderBinding,
    UsageMethod,
    bind_provider,
)
from ..core.capabilities import Capability, CapabilityTable


class CapabilityWiringError(ValueError):
    """The table cannot be projected into a contract/provider binding."""


def contract_for(capability: Capability) -> CapabilityContract:
    """Project one table row into a :class:`CapabilityContract`."""

    try:
        return CapabilityContract.from_capability(
            capability, side_effects=capability.side_effects
        )
    except CapabilityMixup as exc:
        raise CapabilityWiringError(
            f"capability {capability.id!r}: contract rejected: {exc}"
        ) from exc


def provider_for(capability: Capability, *, host: str, adapter: str = "") -> Provider:
    """One concrete provider for the row.

    ``provider_id`` is the table's existing ``provider`` field (a ``skill:`` /
    ``mcp:`` / ``pkg:`` id), never a newly invented prefix.  The provider
    declares exactly what the contract declares; widening it here would make
    substitution checks meaningless.
    """

    return Provider(
        provider_id=capability.provider,
        adapter=adapter or capability.kind,
        host=host,
        supported_versions=("1",),
        inputs=capability.inputs,
        outputs=capability.outputs,
        side_effects=capability.side_effects,
    )


def bind_capabilities(
    table: CapabilityTable, *, host: str = "local", adapter: str = ""
) -> dict[str, ProviderBinding]:
    """Bind every capability in the table; fail startup on the first mismatch."""

    bindings: dict[str, ProviderBinding] = {}
    for capability in table.capabilities:
        contract = contract_for(capability)
        provider = provider_for(capability, host=host, adapter=adapter)
        method = UsageMethod(
            method_id=f"use:{capability.id}",
            contract_id=capability.id,
            provider_id=capability.provider,
            instructions=capability.when,
        )
        try:
            bindings[capability.id] = bind_provider(contract, provider, method)
        except CapabilityMixup as exc:
            raise CapabilityWiringError(
                f"capability {capability.id!r}: binding rejected: {exc}"
            ) from exc
    return bindings


def capability_card(capability: Capability) -> dict[str, Any]:
    """The §18.2 CapabilityCard payload for one row (no write, just a card).

    Used by the read-only merge report when a card cannot safely be written
    into All_in_one_mcp's catalog.  It keeps the field names of the published
    catalog so a future merge is a copy, not a translation.
    """

    return {
        "capability_id": capability.id,
        "kind": capability.kind,
        "purpose": capability.when,
        "inputs": list(capability.inputs),
        "outputs": list(capability.outputs),
        "side_effect": capability.side_effect,
        "deps": list(capability.deps),
        "provider_ids": list(capability.providers),
        "version_summary": capability.version_summary,
        "cost": capability.cost,
        "evidence": capability.evidence,
    }


__all__ = [
    "CapabilityWiringError",
    "bind_capabilities",
    "capability_card",
    "contract_for",
    "provider_for",
]
