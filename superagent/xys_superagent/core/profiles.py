"""§19 profiles: the role template the host binds to one execution session.

This module holds the *shape* of ``AgentDefinition`` and ``CapabilityProfile``
and the two rules that make a revision meaningful:

* a profile's content digest is derived from exactly the fields the gateway
  also digests, so a host-issued binding can pin ``profile_digest`` and the
  gateway can detect drift without trusting the model;
* a content change with the same ``revision`` is refused, and a lower
  revision never replaces a higher one.

No controller, state machine or task ledger is added here.  The table is a
read-only lookup; the host (``app/profile_runtime.py``) issues bindings and the
gateway enforces them.  ``core/`` remains standard-library only.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any, Iterable, Mapping

READ_ONLY = "read-only"
READ_WRITE = "read-write"
VALID_WORKSPACE_MODES = frozenset({READ_ONLY, READ_WRITE})


class ProfileError(ValueError):
    """The profile table cannot be used as a session template."""

    def __init__(self, code: str, message: str, detail: Mapping[str, Any] | None = None) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.detail = dict(detail or {})


def canonical_digest(payload: Mapping[str, Any]) -> str:
    """Same canonical bytes the capability module digests (sorted, compact)."""

    body = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return "sha256:" + hashlib.sha256(body).hexdigest()


def _text(value: Any, field: str, where: str) -> str:
    if not isinstance(value, str):
        raise ProfileError("PROFILE_INVALID", f"{where}: {field} 必须是字符串")
    return value.strip()


def _strings(value: Any, field: str, where: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)):
        raise ProfileError("PROFILE_INVALID", f"{where}: {field} 必须是字符串数组")
    out: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise ProfileError("PROFILE_INVALID", f"{where}: {field} 含空项或非字符串")
        out.append(item.strip())
    return tuple(out)


@dataclass(frozen=True)
class AgentSpec:
    """AgentDefinition: a role, not a running process and not an identity."""

    agent_id: str
    runtime: str
    model_policy: str
    instructions_ref: str
    default_profile: str
    memory_scope: str

    def __post_init__(self) -> None:
        for name in (
            "agent_id",
            "runtime",
            "model_policy",
            "instructions_ref",
            "default_profile",
            "memory_scope",
        ):
            object.__setattr__(self, name, _text(getattr(self, name), name, f"agent {self.agent_id or '?'}"))

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any], where: str = "agent") -> "AgentSpec":
        if not isinstance(raw, Mapping):
            raise ProfileError("PROFILE_INVALID", f"{where}: 必须是表")
        return cls(
            agent_id=str(raw.get("agent_id") or raw.get("id") or ""),
            runtime=str(raw.get("runtime") or ""),
            model_policy=str(raw.get("model_policy") or ""),
            instructions_ref=str(raw.get("instructions_ref") or ""),
            default_profile=str(raw.get("default_profile") or ""),
            memory_scope=str(raw.get("memory_scope") or ""),
        )


@dataclass(frozen=True)
class ProfileSpec:
    """CapabilityProfile: what may be discovered, what may be called, and how.

    ``base_capabilities`` is the discovery surface; ``callable_capabilities``
    is the (usually narrower) call surface.  An empty callable tuple means
    "same as discovery", kept for old tables.  ``workspace_mode`` is the
    second, independent gate: a read-only profile never writes even if a bug
    puts a write tool in its callable set.
    """

    profile_id: str
    revision: int
    base_capabilities: tuple[str, ...]
    callable_capabilities: tuple[str, ...] = ()
    discovery_collections: tuple[str, ...] = ()
    provider_policy: str = "any"
    default_budget_micros: int | None = None
    workspace_mode: str = READ_ONLY
    model_policy: str = ""
    instructions_ref: str = ""
    digest: str = ""

    def __post_init__(self) -> None:
        where = f"profile {self.profile_id or '?'}"
        object.__setattr__(self, "profile_id", _text(self.profile_id, "profile_id", where))
        if not isinstance(self.revision, int) or isinstance(self.revision, bool) or self.revision < 1:
            raise ProfileError("PROFILE_INVALID", f"{where}: revision 必须是 >=1 的整数")
        object.__setattr__(self, "base_capabilities", _strings(self.base_capabilities, "base_capabilities", where))
        object.__setattr__(
            self, "callable_capabilities", _strings(self.callable_capabilities, "callable_capabilities", where)
        )
        object.__setattr__(
            self, "discovery_collections", _strings(self.discovery_collections, "discovery_collections", where)
        )
        object.__setattr__(self, "provider_policy", _text(self.provider_policy, "provider_policy", where))
        if self.default_budget_micros is not None and self.default_budget_micros < 0:
            raise ProfileError("PROFILE_INVALID", f"{where}: default_budget_micros 不能为负")
        mode = str(self.workspace_mode or READ_ONLY).strip().lower()
        if mode not in VALID_WORKSPACE_MODES:
            raise ProfileError("PROFILE_INVALID", f"{where}: workspace_mode 必须是 {sorted(VALID_WORKSPACE_MODES)}")
        object.__setattr__(self, "workspace_mode", mode)
        object.__setattr__(self, "model_policy", _text(self.model_policy, "model_policy", where))
        object.__setattr__(self, "instructions_ref", _text(self.instructions_ref, "instructions_ref", where))
        if not self.digest:
            object.__setattr__(self, "digest", canonical_digest(self.payload(include_digest=False)))

    @property
    def effective_callable(self) -> tuple[str, ...]:
        return self.callable_capabilities or self.base_capabilities

    def payload(self, *, include_digest: bool = True) -> dict[str, Any]:
        data: dict[str, Any] = {
            "profile_id": self.profile_id,
            "revision": self.revision,
            "base_capabilities": list(self.base_capabilities),
            "callable_capabilities": list(self.callable_capabilities),
            "discovery_collections": list(self.discovery_collections),
            "provider_policy": self.provider_policy,
            "default_budget_micros": self.default_budget_micros,
            "workspace_mode": self.workspace_mode,
            "model_policy": self.model_policy,
            "instructions_ref": self.instructions_ref,
        }
        if include_digest:
            data["digest"] = self.digest
        return data

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any], where: str = "profile") -> "ProfileSpec":
        if not isinstance(raw, Mapping):
            raise ProfileError("PROFILE_INVALID", f"{where}: 必须是表")
        try:
            revision = int(raw.get("revision", 1))
        except (TypeError, ValueError) as exc:
            raise ProfileError("PROFILE_INVALID", f"{where}: revision 不合法") from exc
        budget = raw.get("default_budget_micros")
        return cls(
            profile_id=str(raw.get("profile_id") or raw.get("id") or ""),
            revision=revision,
            base_capabilities=tuple(raw.get("base_capabilities") or ()),
            callable_capabilities=tuple(raw.get("callable_capabilities") or ()),
            discovery_collections=tuple(raw.get("discovery_collections") or ()),
            provider_policy=str(raw.get("provider_policy") or "any"),
            default_budget_micros=None if budget is None else int(budget),
            workspace_mode=str(raw.get("workspace_mode") or READ_ONLY),
            model_policy=str(raw.get("model_policy") or ""),
            instructions_ref=str(raw.get("instructions_ref") or ""),
            digest=str(raw.get("digest") or ""),
        )


@dataclass(frozen=True)
class ProfileTable:
    """Agents and profiles, loaded from the single object table."""

    profiles: tuple[ProfileSpec, ...] = ()
    agents: tuple[AgentSpec, ...] = ()

    def __post_init__(self) -> None:
        ids: set[str] = set()
        for profile in self.profiles:
            if profile.profile_id in ids:
                raise ProfileError("PROFILE_DUPLICATE", f"duplicate profile id: {profile.profile_id}")
            ids.add(profile.profile_id)
        agent_ids: set[str] = set()
        for agent in self.agents:
            if agent.agent_id in agent_ids:
                raise ProfileError("PROFILE_DUPLICATE", f"duplicate agent id: {agent.agent_id}")
            agent_ids.add(agent.agent_id)
            if agent.default_profile not in ids:
                raise ProfileError(
                    "PROFILE_UNKNOWN",
                    f"agent {agent.agent_id!r} default_profile {agent.default_profile!r} is not in the table",
                )

    def profile(self, profile_id: str) -> ProfileSpec | None:
        for profile in self.profiles:
            if profile.profile_id == profile_id:
                return profile
        return None

    def agent(self, agent_id: str) -> AgentSpec | None:
        for agent in self.agents:
            if agent.agent_id == agent_id:
                return agent
        return None

    def select(self, *, profile_id: str = "", agent_id: str = "", default: str = "") -> tuple[AgentSpec | None, ProfileSpec]:
        """Resolve the session's template.  Explicit wins over agent default."""

        agent = self.agent(agent_id) if agent_id else None
        chosen = profile_id or (agent.default_profile if agent else "") or default
        if not chosen:
            raise ProfileError("PROFILE_REQUIRED", "no profile selected; a session must be bound to one")
        profile = self.profile(chosen)
        if profile is None:
            raise ProfileError("PROFILE_UNKNOWN", f"unknown profile: {chosen}")
        return agent, profile

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any], where: str = "objects") -> "ProfileTable":
        if not isinstance(raw, Mapping):
            raise ProfileError("PROFILE_INVALID", f"{where}: 必须是表")
        profiles = raw.get("profile", ())
        agents = raw.get("agent", ())
        if not isinstance(profiles, (list, tuple)) or not isinstance(agents, (list, tuple)):
            raise ProfileError("PROFILE_INVALID", f"{where}: [[profile]] / [[agent]] 必须是表数组")
        return cls(
            profiles=tuple(ProfileSpec.from_mapping(item, f"{where} profile {i}") for i, item in enumerate(profiles, 1)),
            agents=tuple(AgentSpec.from_mapping(item, f"{where} agent {i}") for i, item in enumerate(agents, 1)),
        )


__all__ = [
    "AgentSpec",
    "ProfileError",
    "ProfileSpec",
    "ProfileTable",
    "READ_ONLY",
    "READ_WRITE",
    "VALID_WORKSPACE_MODES",
    "canonical_digest",
]
