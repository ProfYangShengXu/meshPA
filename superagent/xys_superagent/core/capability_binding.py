"""Host-side lifecycle for session-level capability bindings (A27, review §19).

The host (superagent) owns the binding: it issues one per native session, fixes
the frozen profile revision and catalog digest, and revokes it when the session
ends or reconnects.  The model never supplies identity: the gateway is started
with :func:`binding_env`, which pins the caller/session/binding for *that*
process.  There is deliberately no ``set_current_agent`` and no mutable
"current agent" global -- two sessions are two clients, not two switches on one
process (review §19.2 step 2).

Two sets are kept apart:

* ``allowed_ids``  -- what may be *discovered* (search results);
* ``callable_ids`` -- what may actually be *invoked* (call).

A read-only review session may discover a write tool so it can explain why it
will not use it; the call is still refused.  "Allowed to discover" is not
"authorised to call".

**Guarantee boundary (probe result, 2026-12-14).**  The dsh ACP probe found
P1 (two sessions on one process keep their replies apart) and P2 (cancelling A
leaves B alive) *supported*, but P3 *partially supported*: a dropped connection
quiesces every session on it and a reconnect is a **new process**, so
"a late event from an old generation is refused or merely audited" has **no
action point at the protocol layer** -- such an event cannot physically arrive.
Consequence: the generation check below is enforced by **this host-side
binding**, not by the executor protocol.  Swapping in an executor that can
resume a native session across connections means re-verifying P3 before
trusting `generation` here.
"""

from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass, replace
from typing import Any, Callable, Iterable

READ_ONLY = "read-only"
READ_WRITE = "read-write"
VALID_MODES = frozenset({READ_ONLY, READ_WRITE})

BINDING_EXPIRED = "BINDING_EXPIRED"
BINDING_REVOKED = "BINDING_REVOKED"
BINDING_STALE_GENERATION = "BINDING_STALE_GENERATION"
BINDING_UNKNOWN = "BINDING_UNKNOWN"
BINDING_NOT_CALLABLE = "BINDING_NOT_CALLABLE"
BINDING_OUT_OF_SCOPE = "BINDING_OUT_OF_SCOPE"


class BindingError(ValueError):
    def __init__(self, code: str, reason: str, detail: dict[str, Any] | None = None) -> None:
        super().__init__(f"{code}: {reason}")
        self.code = code
        self.reason = reason
        self.detail = dict(detail or {})

    def to_dict(self) -> dict[str, Any]:
        return {"binding": self.code, "reason": self.reason, **self.detail}


def _string_tuple(value: Any, field_name: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)) or not all(
        isinstance(item, str) and item.strip() for item in value
    ):
        raise BindingError(BINDING_OUT_OF_SCOPE, f"{field_name} 必须是字符串数组")
    return tuple(item.strip() for item in value)


def _matches_one(pattern: str, ident: str, kind: str, group: str | None) -> bool:
    if pattern == "*":
        return True
    if pattern.endswith("*"):
        return ident.startswith(pattern[:-1])
    if pattern.startswith("kind:"):
        return kind == pattern[len("kind:") :]
    if pattern.startswith("group:"):
        return group == pattern[len("group:") :]
    return ident == pattern


def _matches(patterns: Iterable[str], ident: str, kind: str, group: str | None) -> bool:
    return any(_matches_one(pattern, ident, kind, group) for pattern in patterns)


@dataclass(frozen=True)
class CapabilityBinding:
    """One session's capability boundary (the JSON shape is shared with the gateway)."""

    binding_id: str
    session_binding_id: str
    profile_revision: int
    #: §18.2 profile reference and content digest, so the gateway can refuse a
    #: binding whose revision moved on.  Empty keeps old bindings loadable.
    profile_id: str = ""
    profile_digest: str = ""
    catalog_digest: str = ""
    issued_at: float = 0.0
    expires_at: float = 0.0
    caller: str = ""
    agent_id: str = ""
    node_id: str = ""
    native_session_id: str = ""
    generation: int = 0
    workspace_mode: str = READ_ONLY
    allowed_ids: tuple[str, ...] = ()
    callable_ids: tuple[str, ...] = ()
    discovery_collections: tuple[str, ...] = ()
    provider_policy: str = "any"
    cost_budget_micros: int | None = None
    allow_delegation: bool = False
    revoked: bool = False

    def __post_init__(self) -> None:
        if not self.binding_id or not self.session_binding_id:
            raise BindingError(BINDING_OUT_OF_SCOPE, "binding_id / session_binding_id 不能为空")
        if not isinstance(self.profile_revision, int) or isinstance(self.profile_revision, bool):
            raise BindingError(BINDING_OUT_OF_SCOPE, "profile_revision 必须是整数")
        if not isinstance(self.generation, int) or isinstance(self.generation, bool):
            raise BindingError(BINDING_OUT_OF_SCOPE, "generation 必须是整数")
        if self.workspace_mode not in VALID_MODES:
            raise BindingError(BINDING_OUT_OF_SCOPE, f"workspace_mode 必须是 {sorted(VALID_MODES)}")

    @property
    def effective_callable_ids(self) -> tuple[str, ...]:
        return self.callable_ids or self.allowed_ids

    def to_dict(self) -> dict[str, Any]:
        return {
            "binding_id": self.binding_id,
            "session_binding_id": self.session_binding_id,
            "profile_revision": self.profile_revision,
            "profile_id": self.profile_id,
            "profile_digest": self.profile_digest,
            "catalog_digest": self.catalog_digest,
            "issued_at": self.issued_at,
            "expires_at": self.expires_at,
            "caller": self.caller,
            "agent_id": self.agent_id,
            "node_id": self.node_id,
            "native_session_id": self.native_session_id,
            "generation": self.generation,
            "workspace_mode": self.workspace_mode,
            "allowed_ids": list(self.allowed_ids),
            "callable_ids": list(self.effective_callable_ids),
            "discovery_collections": list(self.discovery_collections),
            "provider_policy": self.provider_policy,
            "cost_budget_micros": self.cost_budget_micros,
            "allow_delegation": self.allow_delegation,
            "revoked": self.revoked,
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, separators=(",", ":"))

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "CapabilityBinding":
        if not isinstance(raw, dict):
            raise BindingError(BINDING_OUT_OF_SCOPE, "绑定必须是 JSON 对象")
        try:
            revision = int(raw["profile_revision"])
            generation = int(raw.get("generation", 0))
        except (KeyError, TypeError, ValueError) as exc:
            raise BindingError(BINDING_OUT_OF_SCOPE, f"profile_revision/generation 不合法: {exc}") from exc
        budget = raw.get("cost_budget_micros")
        return cls(
            binding_id=str(raw.get("binding_id", "")),
            session_binding_id=str(raw.get("session_binding_id", "")),
            profile_revision=revision,
            profile_id=str(raw.get("profile_id", "")),
            profile_digest=str(raw.get("profile_digest", "")),
            catalog_digest=str(raw.get("catalog_digest", "")),
            issued_at=float(raw.get("issued_at", 0.0) or 0.0),
            expires_at=float(raw.get("expires_at", 0.0) or 0.0),
            caller=str(raw.get("caller", "")),
            agent_id=str(raw.get("agent_id", "")),
            node_id=str(raw.get("node_id", "")),
            native_session_id=str(raw.get("native_session_id", "")),
            generation=generation,
            workspace_mode=str(raw.get("workspace_mode", READ_ONLY)),
            allowed_ids=_string_tuple(raw.get("allowed_ids"), "allowed_ids"),
            callable_ids=_string_tuple(raw.get("callable_ids"), "callable_ids"),
            discovery_collections=_string_tuple(raw.get("discovery_collections"), "discovery_collections"),
            provider_policy=str(raw.get("provider_policy", "any")),
            cost_budget_micros=None if budget is None else int(budget),
            allow_delegation=bool(raw.get("allow_delegation", False)),
            revoked=bool(raw.get("revoked", False)),
        )

    # -- scope -----------------------------------------------------------

    def state(self, now: float | None = None) -> str:
        if self.revoked:
            return BINDING_REVOKED
        if self.expires_at and (time.time() if now is None else now) >= self.expires_at:
            return BINDING_EXPIRED
        return "active"

    def assert_active(self, now: float | None = None) -> None:
        state = self.state(now)
        if state != "active":
            raise BindingError(state, f"绑定 {self.binding_id} 已失效")

    def visible(self, ident: str, kind: str, group: str | None = None) -> bool:
        if _matches(self.allowed_ids, ident, kind, group):
            return True
        return bool(self.discovery_collections) and group in self.discovery_collections

    def visible_id(self, ident: str, kind: str, group: str | None = None) -> bool:
        return self.visible(ident, kind, group)

    def allows_call(self, ident: str, kind: str, group: str | None = None) -> bool:
        return _matches(self.effective_callable_ids, ident, kind, group)

    def assert_call_allowed(self, ident: str, kind: str, group: str | None = None) -> None:
        # "Allowed to discover" is not "authorised to call".
        if not self.allows_call(ident, kind, group):
            raise BindingError(
                BINDING_NOT_CALLABLE,
                "该能力在可见范围内，但未获准调用",
                {"id": ident, "workspace_mode": self.workspace_mode},
            )


class BindingRegistry:
    """Active bindings and their audit trail.  No mutable "current agent"."""

    def __init__(self, *, now: Callable[[], float] | None = None, id_factory: Callable[[], str] | None = None) -> None:
        self._now = now or time.time
        self._id_factory = id_factory or (lambda: uuid.uuid4().hex)
        self._active: dict[str, CapabilityBinding] = {}
        self._audit: list[dict[str, Any]] = []

    # -- lifecycle -------------------------------------------------------

    def issue(
        self,
        session_binding_id: str,
        *,
        profile_revision: int,
        profile_id: str = "",
        profile_digest: str = "",
        catalog_digest: str = "",
        caller: str = "",
        agent_id: str = "",
        node_id: str = "",
        native_session_id: str = "",
        workspace_mode: str = READ_ONLY,
        allowed_ids: Iterable[str] = (),
        callable_ids: Iterable[str] = (),
        discovery_collections: Iterable[str] = (),
        provider_policy: str = "any",
        cost_budget_micros: int | None = None,
        ttl_s: float = 3600.0,
        now: float | None = None,
    ) -> CapabilityBinding:
        moment = self._now() if now is None else now
        binding = CapabilityBinding(
            binding_id=f"b-{self._id_factory()[:16]}",
            session_binding_id=session_binding_id,
            profile_revision=int(profile_revision),
            profile_id=profile_id,
            profile_digest=profile_digest,
            catalog_digest=catalog_digest,
            issued_at=moment,
            expires_at=moment + float(ttl_s),
            caller=caller,
            agent_id=agent_id,
            node_id=node_id,
            native_session_id=native_session_id,
            generation=1,
            workspace_mode=workspace_mode,
            allowed_ids=tuple(allowed_ids),
            callable_ids=tuple(callable_ids),
            discovery_collections=tuple(discovery_collections),
            provider_policy=provider_policy,
            cost_budget_micros=cost_budget_micros,
        )
        self._active[session_binding_id] = binding
        self._audit.append({"event": "issue", "binding_id": binding.binding_id, "generation": binding.generation})
        return binding

    def reconnect(
        self,
        session_binding_id: str,
        *,
        profile_revision: int,
        catalog_digest: str = "",
        allowed_ids: Iterable[str] = (),
        callable_ids: Iterable[str] = (),
        discovery_collections: Iterable[str] = (),
        provider_policy: str = "any",
        cost_budget_micros: int | None = None,
        ttl_s: float = 3600.0,
        now: float | None = None,
    ) -> CapabilityBinding:
        """New connection: new generation, new binding; the old one is superseded.

        The new scope is *whatever the host recomputes now*.  Nothing is copied
        from the old binding, so a temporary grant from the previous connection
        cannot come back just because the role name is unchanged.
        """

        old = self._active.get(session_binding_id)
        if old is None:
            raise BindingError(BINDING_UNKNOWN, f"没有可恢复的会话绑定: {session_binding_id}")
        moment = self._now() if now is None else now
        binding = replace(
            old,
            binding_id=f"b-{self._id_factory()[:16]}",
            profile_revision=int(profile_revision),
            catalog_digest=catalog_digest,
            issued_at=moment,
            expires_at=moment + float(ttl_s),
            generation=old.generation + 1,
            allowed_ids=tuple(allowed_ids),
            callable_ids=tuple(callable_ids),
            discovery_collections=tuple(discovery_collections),
            provider_policy=provider_policy,
            cost_budget_micros=cost_budget_micros,
            revoked=False,
        )
        self._active[session_binding_id] = binding
        self._audit.append(
            {
                "event": "reconnect",
                "superseded_binding_id": old.binding_id,
                "old_generation": old.generation,
                "binding_id": binding.binding_id,
                "generation": binding.generation,
            }
        )
        return binding

    def close(self, session_binding_id: str) -> None:
        binding = self._active.pop(session_binding_id, None)
        if binding is not None:
            self._audit.append({"event": "close", "binding_id": binding.binding_id, "generation": binding.generation})

    # -- validation / audit ---------------------------------------------

    def validate(self, binding: CapabilityBinding, *, now: float | None = None) -> CapabilityBinding:
        self._check_active(binding, now=now)
        return binding

    def _check_active(self, binding: CapabilityBinding, *, now: float | None = None) -> None:
        moment = self._now() if now is None else now
        binding.assert_active(moment)
        current = self._active.get(binding.session_binding_id)
        if current is None:
            raise BindingError(BINDING_REVOKED, f"会话绑定已回收: {binding.session_binding_id}")
        if current.binding_id != binding.binding_id or current.generation != binding.generation:
            raise BindingError(
                BINDING_STALE_GENERATION,
                "旧代次绑定不能再使用",
                {"presented": binding.generation, "current": current.generation},
            )

    def note_stale(self, binding: CapabilityBinding, event: str) -> dict[str, Any]:
        """Old-generation events go to the audit trail, never to a live session."""

        record = {
            "event": "stale_event",
            "disposition": "audit_only",
            "binding_id": binding.binding_id,
            "session_binding_id": binding.session_binding_id,
            "generation": binding.generation,
            "payload": event,
        }
        self._audit.append(record)
        return record

    def audit(self) -> tuple[dict[str, Any], ...]:
        return tuple(dict(item) for item in self._audit)


def binding_env(binding: CapabilityBinding) -> dict[str, str]:
    """Environment for a *fresh* per-session gateway client.

    The host spawns a new client for each session and passes this environment;
    it is not a switch on a shared process.  The gateway reads the caller and
    the binding from the host, never from a tool argument.
    """

    return {
        "AIMCP_CALLER": binding.caller,
        "AIMCP_SESSION": binding.session_binding_id,
        "AIMCP_BINDING": binding.to_json(),
    }


__all__ = [
    "BINDING_EXPIRED",
    "BINDING_NOT_CALLABLE",
    "BINDING_OUT_OF_SCOPE",
    "BINDING_REVOKED",
    "BINDING_STALE_GENERATION",
    "BINDING_UNKNOWN",
    "BindingError",
    "BindingRegistry",
    "CapabilityBinding",
    "READ_ONLY",
    "READ_WRITE",
    "binding_env",
]
