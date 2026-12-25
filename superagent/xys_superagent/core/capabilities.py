"""The capability table: what can be done, and what proves it was done.

This module holds the *shape* of the table and its invariants.  Reading a file
is an adapter concern (:mod:`xys_superagent.adapters.capabilities_toml`), which
keeps ``core/`` free of I/O.

The table is the single source of truth described in the design document
section 3.1.  Every entry must carry ``evidence``: an entry without a way to
check the result is not a capability, it is a wish.  ``scripts/check_capabilities.py``
enforces that in CI; ``build_app`` enforces it at startup for the same reason.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

#: ``cost`` is a coarse routing hint, not a price.  The three values are the
#: whole vocabulary on purpose: a finer scale invites false precision.
VALID_COSTS = frozenset({"low", "medium", "high"})

#: §18.2 CapabilityCard additions, on the same row as the old table.
VALID_KINDS = frozenset({"tool", "skill", "mcp"})
VALID_SIDE_EFFECTS = frozenset({"read", "write"})

_REQUIRED_TEXT = ("id", "name", "when", "provider")
_LIST_FIELDS = ("inputs", "outputs")


class CapabilityError(ValueError):
    """The capability table is not usable."""


def _text(data: Mapping[str, Any], field: str, where: str, capability_id: str) -> str:
    value = data.get(field)
    if not isinstance(value, str) or not value.strip():
        raise CapabilityError(
            f"{where}: capability {capability_id or '?'} is missing required "
            f"field {field!r}"
        )
    return value


def _string_list(data: Mapping[str, Any], field: str, where: str, capability_id: str) -> tuple[str, ...]:
    value = data.get(field)
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)) or not all(
        isinstance(item, str) and item.strip() for item in value
    ):
        raise CapabilityError(
            f"{where}: capability {capability_id or '?'} field {field!r} must be "
            "a list of non-empty strings"
        )
    return tuple(value)


@dataclass(frozen=True)
class Capability:
    """One thing an executor may be asked to do.

    The first eight fields are the original table.  The trailing five are the
    §18.2 CapabilityCard fields, kept on the same row instead of in a second
    schema: ``kind`` (tool/skill/mcp), ``side_effect`` (read/write), ``deps``
    (capability or catalog ids), ``version_summary`` and an optional
    ``providers`` override.  They are optional so an old table still loads;
    ``side_effect`` defaults to ``read`` because a missing declaration must not
    silently grant write authority.
    """

    id: str
    name: str
    when: str
    inputs: tuple[str, ...]
    outputs: tuple[str, ...]
    provider: str
    cost: str
    evidence: str
    kind: str = "tool"
    side_effect: str = "read"
    deps: tuple[str, ...] = ()
    version_summary: str = ""
    providers: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.kind not in VALID_KINDS:
            raise CapabilityError(
                f"capability {self.id!r} field 'kind' must be one of "
                f"{sorted(VALID_KINDS)}, got {self.kind!r}"
            )
        if self.side_effect not in VALID_SIDE_EFFECTS:
            raise CapabilityError(
                f"capability {self.id!r} field 'side_effect' must be one of "
                f"{sorted(VALID_SIDE_EFFECTS)}, got {self.side_effect!r}"
            )
        object.__setattr__(self, "deps", tuple(self.deps))
        provider_ids = tuple(self.providers) or (self.provider,)
        object.__setattr__(self, "providers", provider_ids)
        for extra in self.providers:
            if not isinstance(extra, str) or not extra.strip():
                raise CapabilityError(
                    f"capability {self.id!r} field 'providers' must be a list of "
                    "non-empty strings"
                )

    @property
    def side_effects(self) -> frozenset[str]:
        """The set :meth:`CapabilityContract.from_capability` expects."""

        return frozenset({self.side_effect})

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any], where: str = "capability") -> "Capability":
        if not isinstance(data, Mapping):
            raise CapabilityError(f"{where}: an entry must be a table")
        raw_id = data.get("id")
        capability_id = raw_id if isinstance(raw_id, str) else ""
        fields = {
            field: _text(data, field, where, capability_id) for field in _REQUIRED_TEXT
        }
        cost = data.get("cost")
        if not isinstance(cost, str) or cost not in VALID_COSTS:
            raise CapabilityError(
                f"{where}: capability {capability_id or '?'} field 'cost' must be "
                f"one of {sorted(VALID_COSTS)}, got {cost!r}"
            )
        evidence = data.get("evidence", "")
        if not isinstance(evidence, str):
            raise CapabilityError(
                f"{where}: capability {capability_id or '?'} field 'evidence' must be a string"
            )
        kind = data.get("kind", "tool")
        side_effect = data.get("side_effect", "read")
        for name, value in (("kind", kind), ("side_effect", side_effect)):
            if not isinstance(value, str):
                raise CapabilityError(
                    f"{where}: capability {capability_id or '?'} field {name!r} "
                    "must be a string"
                )
        raw_providers = data.get("providers")
        providers = _string_list(data, "providers", where, capability_id) if raw_providers is not None else ()
        deps = (
            _string_list(data, "deps", where, capability_id)
            if data.get("deps") is not None
            else ()
        )
        version_summary = data.get("version_summary", "")
        if not isinstance(version_summary, str):
            raise CapabilityError(
                f"{where}: capability {capability_id or '?'} field "
                "'version_summary' must be a string"
            )
        return cls(
            id=fields["id"],
            name=fields["name"],
            when=fields["when"],
            inputs=_string_list(data, "inputs", where, capability_id),
            outputs=_string_list(data, "outputs", where, capability_id),
            provider=fields["provider"],
            cost=cost,
            evidence=evidence,
            kind=kind,
            side_effect=side_effect,
            deps=deps,
            version_summary=version_summary,
            providers=providers,
        )


@dataclass(frozen=True)
class CapabilityTable:
    """An ordered, id-unique set of capabilities."""

    capabilities: tuple[Capability, ...] = ()

    def __post_init__(self) -> None:
        seen: set[str] = set()
        for capability in self.capabilities:
            if capability.id in seen:
                raise CapabilityError(f"duplicate capability id: {capability.id!r}")
            seen.add(capability.id)

    @property
    def ids(self) -> frozenset[str]:
        return frozenset(capability.id for capability in self.capabilities)

    def __contains__(self, capability_id: object) -> bool:
        return capability_id in self.ids

    def get(self, capability_id: str) -> Capability | None:
        for capability in self.capabilities:
            if capability.id == capability_id:
                return capability
        return None

    def missing_evidence(self) -> tuple[str, ...]:
        """Ids of entries whose evidence is absent or blank."""

        return tuple(
            capability.id
            for capability in self.capabilities
            if not capability.evidence.strip()
        )

    def require_evidence(self) -> None:
        missing = self.missing_evidence()
        if missing:
            raise CapabilityError(
                "capability entries without evidence: " + ", ".join(missing)
            )

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any], where: str = "capability table") -> "CapabilityTable":
        if not isinstance(data, Mapping):
            raise CapabilityError(f"{where}: the table must be a mapping")
        entries = data.get("capability", data.get("capabilities"))
        if entries is None:
            raise CapabilityError(f"{where}: no 'capability' entries")
        if not isinstance(entries, (list, tuple)):
            raise CapabilityError(f"{where}: 'capability' must be an array of tables")
        return cls(
            tuple(
                Capability.from_mapping(entry, where=f"{where} entry {index}")
                for index, entry in enumerate(entries)
            )
        )


__all__ = [
    "Capability",
    "CapabilityError",
    "CapabilityTable",
    "VALID_COSTS",
    "VALID_KINDS",
    "VALID_SIDE_EFFECTS",
]
