"""The host side of §19: pick a profile, freeze it, issue one binding per session.

The host owns the binding; the model never supplies identity and there is no
``set_current_agent``.  A session is one native session, and its binding pins:

* the profile **revision** and **content digest**;
* the catalog digest the session started from;
* the discovery set and the (usually narrower) callable set;
* the workspace mode, model policy and budget.

``AIMCP_BINDING`` is passed to the per-session gateway through the environment,
exactly as the gateway's ``load_binding`` expects.  The executor gets the same
lease so a native session can be opened with the pinned model policy.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from ..core.capabilities import CapabilityTable
from ..core.capability_binding import (
    BindingError,
    BindingRegistry,
    CapabilityBinding,
    READ_ONLY,
    READ_WRITE,
)
from ..core.profiles import AgentSpec, ProfileError, ProfileSpec, ProfileTable
from ..adapters.objects_toml import provider_ids_for

#: model_policy name -> the concrete route the runtime pins.  A policy is not a
#: model string the model may choose; it is resolved by the host here.  The
#: three names match ``capability_objects.toml`` and the ACP session descriptor.
DEFAULT_MODEL_POLICIES: dict[str, str] = {
    "code-default": "deepseek-official/deepseek-v4-flash",
    "review-default": "deepseek-official/deepseek-v4-flash",
    "minimax-design": "minimax/MiniMax-M4",
}


def file_digest(path: str | Path) -> str:
    """The catalog digest the gateway itself will report.

    The publisher's ``index/catalog.json`` carries the authoritative
    ``catalog_digest``; hashing the raw JSONL would pin a different value and
    every call would fail on ``BINDING_CATALOG_DRIFT``.  For a plain file (no
    published index) fall back to the bytes.
    """

    target = Path(path)
    if target.suffix.lower() == ".json":
        try:
            payload = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            payload = None
        if isinstance(payload, dict) and isinstance(payload.get("catalog_digest"), str):
            return str(payload["catalog_digest"])
    digest = hashlib.sha256()
    with target.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return "sha256:" + digest.hexdigest()


@dataclass(frozen=True)
class SessionLease:
    """One native session's frozen boundary, handed to the executor."""

    profile: ProfileSpec
    agent: AgentSpec | None
    binding: CapabilityBinding
    model_policy: str
    model: str
    runtime: str
    allowed_ids: tuple[str, ...]
    callable_ids: tuple[str, ...]

    @property
    def workspace_mode(self) -> str:
        return self.binding.workspace_mode

    def to_dict(self) -> dict[str, Any]:
        return {
            "profile_id": self.profile.profile_id,
            "profile_revision": self.profile.revision,
            "profile_digest": self.profile.digest,
            "model_policy": self.model_policy,
            "model": self.model,
            "runtime": self.runtime,
            "workspace_mode": self.workspace_mode,
            "allowed_ids": list(self.allowed_ids),
            "callable_ids": list(self.callable_ids),
            "binding": self.binding.to_dict(),
        }

    def env(self) -> dict[str, str]:
        """Environment for a *fresh per-session* gateway client.

        The caller/session/binding are host facts.  A model that asks the
        gateway to use another binding has no entry point: the gateway reads
        this environment, not a tool argument.
        """

        return {
            "AIMCP_CALLER": self.binding.caller,
            "AIMCP_SESSION": self.binding.session_binding_id,
            "AIMCP_BINDING": self.binding.to_json(),
            "XYS_PROFILE": self.profile.profile_id,
            "XYS_PROFILE_REVISION": str(self.profile.revision),
            "XYS_MODEL_POLICY": self.model_policy,
            "XYS_MODEL": self.model,
            "XYS_WORKSPACE_MODE": self.workspace_mode,
        }


class ProfileRuntime:
    """Read-only profile table + the host's live binding registry."""

    def __init__(
        self,
        table: ProfileTable,
        capabilities: CapabilityTable,
        *,
        catalog_digest: str = "",
        model_policies: Mapping[str, str] | None = None,
        registry: BindingRegistry | None = None,
        default_profile: str = "",
    ) -> None:
        self.table = table
        self.capabilities = capabilities
        self.catalog_digest = catalog_digest
        self.model_policies = dict(DEFAULT_MODEL_POLICIES)
        if model_policies:
            self.model_policies.update({str(k): str(v) for k, v in model_policies.items()})
        self.registry = registry or BindingRegistry()
        self.default_profile = default_profile

    # -- selection -------------------------------------------------------

    def select(self, *, profile_id: str = "", agent_id: str = "") -> tuple[AgentSpec | None, ProfileSpec]:
        return self.table.select(profile_id=profile_id, agent_id=agent_id, default=self.default_profile)

    def resolved_model(self, profile: ProfileSpec) -> str:
        if not profile.model_policy:
            raise ProfileError("PROFILE_MODEL_UNKNOWN", f"profile {profile.profile_id!r} declares no model_policy")
        model = self.model_policies.get(profile.model_policy)
        if not model:
            raise ProfileError(
                "PROFILE_MODEL_UNKNOWN",
                f"model_policy {profile.model_policy!r} is not resolved by this host",
            )
        return model

    def expanded_ids(self, profile: ProfileSpec) -> tuple[tuple[str, ...], tuple[str, ...]]:
        allowed = provider_ids_for(self.capabilities, profile.base_capabilities)
        callable_ids = provider_ids_for(self.capabilities, profile.effective_callable)
        return allowed, callable_ids

    # -- binding lifecycle ----------------------------------------------

    def lease_for(
        self,
        *,
        session_binding_id: str,
        profile_id: str = "",
        agent_id: str = "",
        caller: str = "",
        node_id: str = "",
        native_session_id: str = "",
        ttl_s: float = 3600.0,
    ) -> SessionLease:
        agent, profile = self.select(profile_id=profile_id, agent_id=agent_id)
        model = self.resolved_model(profile)
        allowed, callable_ids = self.expanded_ids(profile)
        binding = self.registry.issue(
            session_binding_id,
            profile_revision=profile.revision,
            profile_id=profile.profile_id,
            profile_digest=profile.digest,
            catalog_digest=self.catalog_digest,
            caller=caller,
            agent_id=agent.agent_id if agent else "",
            node_id=node_id,
            native_session_id=native_session_id,
            workspace_mode=profile.workspace_mode,
            allowed_ids=allowed,
            callable_ids=callable_ids,
            discovery_collections=profile.discovery_collections,
            provider_policy=profile.provider_policy,
            cost_budget_micros=profile.default_budget_micros,
            ttl_s=ttl_s,
        )
        return SessionLease(
            profile=profile,
            agent=agent,
            binding=binding,
            model_policy=profile.model_policy,
            model=model,
            runtime=agent.runtime if agent else "dsh",
            allowed_ids=allowed,
            callable_ids=callable_ids,
        )

    def validate_lease(self, lease: SessionLease) -> SessionLease:
        """Refuse a lease whose profile moved on, instead of silently using rev N+1."""

        current = self.table.profile(lease.profile.profile_id)
        if current is None:
            raise ProfileError("PROFILE_UNKNOWN", f"profile disappeared: {lease.profile.profile_id}")
        if current.revision != lease.profile.revision or current.digest != lease.profile.digest:
            raise ProfileError(
                "PROFILE_STALE",
                f"profile {lease.profile.profile_id!r} is now revision {current.revision}; "
                f"the session pinned revision {lease.profile.revision}",
                {
                    "profile_id": lease.profile.profile_id,
                    "binding_revision": lease.profile.revision,
                    "current_revision": current.revision,
                },
            )
        try:
            self.registry.validate(lease.binding)
        except BindingError:
            raise
        return lease

    def release(self, session_binding_id: str) -> None:
        self.registry.close(session_binding_id)

    def audit(self) -> tuple[dict[str, Any], ...]:
        return self.registry.audit()


def load_runtime(
    *,
    capabilities: CapabilityTable,
    objects_path: str | Path,
    catalog_path: str | Path | None = None,
    model_policies: Mapping[str, str] | None = None,
    default_profile: str = "",
) -> ProfileRuntime:
    from ..adapters.objects_toml import load_profile_table

    table = load_profile_table(objects_path)
    digest = file_digest(catalog_path) if catalog_path and Path(catalog_path).is_file() else ""
    return ProfileRuntime(
        table,
        capabilities,
        catalog_digest=digest,
        model_policies=model_policies,
        default_profile=default_profile,
    )


__all__ = [
    "DEFAULT_MODEL_POLICIES",
    "ProfileRuntime",
    "SessionLease",
    "file_digest",
    "load_runtime",
]
