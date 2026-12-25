"""§18.2 的六个目录对象，长在现有能力表上，不另起词表。

本模块只描述对象形状与不变量，不做 I/O（读数在 ``ingest/capability_objects.py``，
装配在 ``app/main.py``）。六个对象的落点：

* :class:`AgentDefinition` —— superagent 的角色配置；
* :class:`CapabilityCard` —— 一行 ``capabilities.toml``；字段就是既有
  ``id/name/when/inputs/outputs/provider/cost/evidence`` 加 ``kind/side_effect/deps/
  version_summary/providers``，没有第二套字段名；
* :class:`Provider` —— 谁实现某个能力；``provider_id`` 复用 catalog 的
  ``skill:`` / ``tool:`` id，不为外部服务单造前缀；
* :class:`CapabilityProfile` —— 有 revision 的模板；
* :class:`CapabilityBinding` —— 直接复用 ``core.binding``，这里只 re-export；
* :class:`Invocation` —— 网关记录的一次调用事实。

这里**没有**控制器、状态机或任务账本。``CapabilityDirectory`` 只是一个只读
查表 + 选择器：它不调度任务、不保存任务状态、不替宿主做跨 Agent 决策。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Iterable
from uuid import uuid4

from core.binding import (
    BINDING_PROFILE_STALE,
    BINDING_PROFILE_UNKNOWN,
    BINDING_UNBOUND_DEFAULT,
    BindingError,
    CapabilityBinding,
)
from core.digest import digest_of
from core.errors import INVALID_ARGS

VALID_SIDE_EFFECTS = frozenset({"read", "write"})
VALID_PROVIDER_HEALTH = frozenset({"up", "down", "unknown"})


class CapabilityObjectError(ValueError):
    """对象表不成立（缺字段、重复 id、改了字段却没升 revision）。"""


class ProfileRevisionError(CapabilityObjectError):
    """同一 ``profile_id`` 的内容变了，但 revision 没升。"""


def _text(value: Any, field_name: str, where: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise CapabilityObjectError(f"{where}: {field_name} 必须是非空字符串")
    return value.strip()


def _strings(value: Any, field_name: str, where: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)):
        raise CapabilityObjectError(f"{where}: {field_name} 必须是字符串数组")
    out: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise CapabilityObjectError(f"{where}: {field_name} 含空项或非字符串")
        out.append(item.strip())
    return tuple(out)


# ---------------------------------------------------------------------------
# 1. AgentDefinition
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AgentDefinition:
    """一个角色：运行时、模型策略、指令、默认 profile、记忆范围。

    只是配置。``runtime`` 决定用哪个适配器；``default_profile`` 指向
    :class:`CapabilityProfile`。没有 "current agent" 全局变量。
    """

    agent_id: str
    runtime: str
    model_policy: str
    instructions_ref: str
    default_profile: str
    memory_scope: str
    execution_policy: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        where = f"agent {self.agent_id or '?'}"
        for name in ("agent_id", "runtime", "model_policy", "instructions_ref", "default_profile", "memory_scope"):
            object.__setattr__(self, name, _text(getattr(self, name), name, where))

    def to_dict(self) -> dict[str, Any]:
        return {
            "agent_id": self.agent_id,
            "runtime": self.runtime,
            "model_policy": self.model_policy,
            "instructions_ref": self.instructions_ref,
            "default_profile": self.default_profile,
            "memory_scope": self.memory_scope,
            "execution_policy": dict(self.execution_policy),
        }

    @classmethod
    def from_mapping(cls, raw: dict[str, Any], where: str = "agent") -> "AgentDefinition":
        if not isinstance(raw, dict):
            raise CapabilityObjectError(f"{where}: 必须是表")
        return cls(
            agent_id=str(raw.get("agent_id") or raw.get("id") or ""),
            runtime=str(raw.get("runtime", "")),
            model_policy=str(raw.get("model_policy", "")),
            instructions_ref=str(raw.get("instructions_ref", "")),
            default_profile=str(raw.get("default_profile", "")),
            memory_scope=str(raw.get("memory_scope", "")),
            execution_policy=dict(raw.get("execution_policy") or {}),
        )


# ---------------------------------------------------------------------------
# 2. CapabilityCard
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CapabilityCard:
    """一行能力声明。字段全部落在既有 ``capabilities.toml`` 上。"""

    capability_id: str
    kind: str
    purpose: str
    inputs: tuple[str, ...]
    outputs: tuple[str, ...]
    side_effect: str
    deps: tuple[str, ...]
    provider_ids: tuple[str, ...]
    version_summary: str
    cost: str = "medium"
    evidence: str = ""

    def __post_init__(self) -> None:
        where = f"capability {self.capability_id or '?'}"
        object.__setattr__(self, "capability_id", _text(self.capability_id, "capability_id", where))
        object.__setattr__(self, "kind", _text(self.kind, "kind", where))
        object.__setattr__(self, "purpose", _text(self.purpose, "purpose", where))
        object.__setattr__(self, "inputs", _strings(self.inputs, "inputs", where))
        object.__setattr__(self, "outputs", _strings(self.outputs, "outputs", where))
        side_effect = str(self.side_effect or "read").strip().lower()
        if side_effect not in VALID_SIDE_EFFECTS:
            raise CapabilityObjectError(f"{where}: side_effect 必须是 {sorted(VALID_SIDE_EFFECTS)}")
        object.__setattr__(self, "side_effect", side_effect)
        object.__setattr__(self, "deps", _strings(self.deps, "deps", where))
        object.__setattr__(self, "provider_ids", _strings(self.provider_ids, "providers", where))
        if not self.provider_ids:
            raise CapabilityObjectError(f"{where}: 至少需要一个 provider")
        version = str(self.version_summary or "").strip()
        if not version:
            version = self.compute_version_summary()
        object.__setattr__(self, "version_summary", version)

    def payload(self, *, include_version: bool = True) -> dict[str, Any]:
        data: dict[str, Any] = {
            "capability_id": self.capability_id,
            "kind": self.kind,
            "purpose": self.purpose,
            "inputs": list(self.inputs),
            "outputs": list(self.outputs),
            "side_effect": self.side_effect,
            "deps": list(self.deps),
            "provider_ids": list(self.provider_ids),
            "cost": self.cost,
            "evidence": self.evidence,
        }
        if include_version:
            data["version_summary"] = self.version_summary
        return data

    def compute_version_summary(self) -> str:
        return digest_of(self.payload(include_version=False))

    def to_dict(self) -> dict[str, Any]:
        return self.payload()

    @classmethod
    def from_mapping(cls, raw: dict[str, Any], where: str = "capability") -> "CapabilityCard":
        if not isinstance(raw, dict):
            raise CapabilityObjectError(f"{where}: 必须是表")
        cap_id = str(raw.get("id") or raw.get("capability_id") or "").strip()
        providers = raw.get("providers")
        if providers is None:
            provider = raw.get("provider")
            providers = [provider] if isinstance(provider, str) and provider.strip() else []
        return cls(
            capability_id=cap_id,
            kind=str(raw.get("kind") or "skill"),
            purpose=str(raw.get("when") or raw.get("purpose") or ""),
            inputs=tuple(raw.get("inputs") or ()),
            outputs=tuple(raw.get("outputs") or ()),
            side_effect=str(raw.get("side_effect") or "read"),
            deps=tuple(raw.get("deps") or ()),
            provider_ids=tuple(providers),
            version_summary=str(raw.get("version_summary") or ""),
            cost=str(raw.get("cost") or "medium"),
            evidence=str(raw.get("evidence") or ""),
        )


# ---------------------------------------------------------------------------
# 3. Provider
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Provider:
    """某个能力的实现者。``provider_id`` 复用 catalog id，不新造前缀。"""

    provider_id: str
    capability_id: str
    adapter: str
    host: str
    contract_version: str
    data_scope: str
    health: str = "unknown"
    valid_until: float = 0.0

    def __post_init__(self) -> None:
        where = f"provider {self.provider_id or '?'}"
        for name in ("provider_id", "capability_id", "adapter", "host", "contract_version", "data_scope"):
            object.__setattr__(self, name, _text(getattr(self, name), name, where))
        health = str(self.health or "unknown").strip().lower()
        if health not in VALID_PROVIDER_HEALTH:
            raise CapabilityObjectError(f"{where}: health 必须是 {sorted(VALID_PROVIDER_HEALTH)}")
        object.__setattr__(self, "health", health)

    def is_healthy(self, now: float) -> bool:
        if self.health != "up":
            return False
        return self.valid_until <= 0 or now < self.valid_until

    def expired(self, now: float) -> bool:
        return self.valid_until > 0 and now >= self.valid_until

    def to_dict(self, *, selected: bool = False) -> dict[str, Any]:
        return {
            "provider_id": self.provider_id,
            "capability_id": self.capability_id,
            "adapter": self.adapter,
            "host": self.host,
            "contract_version": self.contract_version,
            "data_scope": self.data_scope,
            "health": self.health,
            "valid_until": self.valid_until,
            "selected": selected,
        }

    @classmethod
    def from_mapping(cls, raw: dict[str, Any], where: str = "provider") -> "Provider":
        if not isinstance(raw, dict):
            raise CapabilityObjectError(f"{where}: 必须是表")
        try:
            valid_until = float(raw.get("valid_until", 0.0) or 0.0)
        except (TypeError, ValueError) as exc:
            raise CapabilityObjectError(f"{where}: valid_until 必须是数字") from exc
        return cls(
            provider_id=str(raw.get("provider_id") or raw.get("id") or ""),
            capability_id=str(raw.get("capability_id") or ""),
            adapter=str(raw.get("adapter") or ""),
            host=str(raw.get("host") or ""),
            contract_version=str(raw.get("contract_version") or ""),
            data_scope=str(raw.get("data_scope") or ""),
            health=str(raw.get("health") or "unknown"),
            valid_until=valid_until,
        )


# ---------------------------------------------------------------------------
# 4. CapabilityProfile
# ---------------------------------------------------------------------------


VALID_WORKSPACE_MODES = frozenset({"read-only", "read-write"})


@dataclass(frozen=True)
class CapabilityProfile:
    """有 revision 的模板。改任何字段都必须升 revision。

    §19 的会话绑定需要模板回答四件事：**能发现什么**（``base_capabilities``）、
    **能调用什么**（``callable_capabilities``，空表示与可见范围相同）、
    **工作区是读还是写**（``workspace_mode``）、**默认模型策略**
    （``model_policy``，由宿主交给 runtime，模型不能自填身份）。这些字段
    都在同一张对象表里，不另起词表。
    """

    profile_id: str
    revision: int
    base_capabilities: tuple[str, ...]
    discovery_collections: tuple[str, ...]
    provider_policy: str
    default_budget_micros: int | None = None
    digest: str = ""
    # §19.2：调用者由宿主绑定；profile 只声明能力面上的差异。
    callable_capabilities: tuple[str, ...] = ()
    workspace_mode: str = "read-only"
    model_policy: str = ""
    instructions_ref: str = ""

    def __post_init__(self) -> None:
        where = f"profile {self.profile_id or '?'}"
        object.__setattr__(self, "profile_id", _text(self.profile_id, "profile_id", where))
        if not isinstance(self.revision, int) or isinstance(self.revision, bool) or self.revision < 1:
            raise CapabilityObjectError(f"{where}: revision 必须是 >=1 的整数")
        object.__setattr__(self, "base_capabilities", _strings(self.base_capabilities, "base_capabilities", where))
        object.__setattr__(
            self, "discovery_collections", _strings(self.discovery_collections, "discovery_collections", where)
        )
        object.__setattr__(self, "provider_policy", _text(self.provider_policy, "provider_policy", where))
        if self.default_budget_micros is not None and self.default_budget_micros < 0:
            raise CapabilityObjectError(f"{where}: default_budget_micros 不能为负")
        object.__setattr__(
            self,
            "callable_capabilities",
            _strings(self.callable_capabilities, "callable_capabilities", where),
        )
        mode = str(self.workspace_mode or "read-only").strip().lower()
        if mode not in VALID_WORKSPACE_MODES:
            raise CapabilityObjectError(
                f"{where}: workspace_mode 必须是 {sorted(VALID_WORKSPACE_MODES)}，得到 {mode!r}"
            )
        object.__setattr__(self, "workspace_mode", mode)
        if not isinstance(self.model_policy, str):
            raise CapabilityObjectError(f"{where}: model_policy 必须是字符串")
        if not isinstance(self.instructions_ref, str):
            raise CapabilityObjectError(f"{where}: instructions_ref 必须是字符串")
        digest = str(self.digest or "")
        if not digest:
            digest = digest_of(self.payload(include_digest=False))
        object.__setattr__(self, "digest", digest)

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

    def to_dict(self) -> dict[str, Any]:
        return self.payload()

    def with_revision(self, revision: int) -> "CapabilityProfile":
        from dataclasses import replace

        return replace(self, revision=revision, digest="")

    @classmethod
    def from_mapping(cls, raw: dict[str, Any], where: str = "profile") -> "CapabilityProfile":
        if not isinstance(raw, dict):
            raise CapabilityObjectError(f"{where}: 必须是表")
        try:
            revision = int(raw.get("revision", 1))
        except (TypeError, ValueError) as exc:
            raise CapabilityObjectError(f"{where}: revision 不合法") from exc
        budget = raw.get("default_budget_micros")
        return cls(
            profile_id=str(raw.get("profile_id") or raw.get("id") or ""),
            revision=revision,
            base_capabilities=tuple(raw.get("base_capabilities") or ()),
            discovery_collections=tuple(raw.get("discovery_collections") or ()),
            provider_policy=str(raw.get("provider_policy") or "any"),
            default_budget_micros=None if budget is None else int(budget),
            digest=str(raw.get("digest") or ""),
            callable_capabilities=tuple(raw.get("callable_capabilities") or ()),
            workspace_mode=str(raw.get("workspace_mode") or "read-only"),
            model_policy=str(raw.get("model_policy") or ""),
            instructions_ref=str(raw.get("instructions_ref") or ""),
        )


# ---------------------------------------------------------------------------
# 6. Invocation
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Invocation:
    """网关记录的一次调用事实；不是任务账本。"""

    invocation_id: str
    binding_id: str
    capability_id: str
    capability_version: str
    provider_id: str
    result: str
    duration_ms: int
    cost_micros: int
    evidence_ref: str
    created_at: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "invocation_id": self.invocation_id,
            "binding_id": self.binding_id,
            "capability_id": self.capability_id,
            "capability_version": self.capability_version,
            "provider_id": self.provider_id,
            "result": self.result,
            "duration_ms": self.duration_ms,
            "cost_micros": self.cost_micros,
            "evidence_ref": self.evidence_ref,
            "created_at": self.created_at,
        }

    @classmethod
    def from_mapping(cls, raw: dict[str, Any]) -> "Invocation":
        return cls(
            invocation_id=str(raw.get("invocation_id", "")),
            binding_id=str(raw.get("binding_id", "")),
            capability_id=str(raw.get("capability_id", "")),
            capability_version=str(raw.get("capability_version", "")),
            provider_id=str(raw.get("provider_id", "")),
            result=str(raw.get("result", "")),
            duration_ms=int(raw.get("duration_ms", 0) or 0),
            cost_micros=int(raw.get("cost_micros", 0) or 0),
            evidence_ref=str(raw.get("evidence_ref", "")),
            created_at=float(raw.get("created_at", 0.0) or 0.0),
        )


# ---------------------------------------------------------------------------
# 只读查表 + 选择器（不是控制器）
# ---------------------------------------------------------------------------


class CapabilityDirectory:
    """对象表的只读视图：查卡片、选提供者、核 profile revision。

    明确不做的事：不保存任务状态、不调度、不写任务账本、不在普通调用上
    逐次找宿主。普通调用由网关直接执行；这里只在装配/授权边界被查询。
    """

    def __init__(
        self,
        *,
        cards: Iterable[CapabilityCard] = (),
        providers: Iterable[Provider] = (),
        profiles: Iterable[CapabilityProfile] = (),
        agents: Iterable[AgentDefinition] = (),
        minimal_default: Iterable[str] = (),
    ) -> None:
        self._cards: dict[str, CapabilityCard] = {}
        for card in cards:
            if card.capability_id in self._cards:
                raise CapabilityObjectError(f"duplicate capability id: {card.capability_id!r}")
            self._cards[card.capability_id] = card
        self._providers: dict[str, list[Provider]] = {}
        for provider in providers:
            self._providers.setdefault(provider.capability_id, []).append(provider)
        self._profiles: dict[str, CapabilityProfile] = {}
        for profile in profiles:
            self.add_profile(profile)
        self._agents: dict[str, AgentDefinition] = {}
        for agent in agents:
            if agent.agent_id in self._agents:
                raise CapabilityObjectError(f"duplicate agent id: {agent.agent_id!r}")
            self._agents[agent.agent_id] = agent
        self._minimal_default = tuple(dict.fromkeys(str(x) for x in minimal_default))

    # -- cards / providers ------------------------------------------------

    def card(self, name: str) -> CapabilityCard | None:
        return self._cards.get(name)

    def cards(self) -> tuple[CapabilityCard, ...]:
        return tuple(self._cards.values())

    def agent(self, agent_id: str) -> AgentDefinition | None:
        return self._agents.get(agent_id)

    def agents(self) -> tuple[AgentDefinition, ...]:
        return tuple(self._agents.values())

    def providers_for(self, capability_id: str) -> tuple[Provider, ...]:
        explicit = self._providers.get(capability_id)
        if explicit:
            return tuple(explicit)
        card = self._cards.get(capability_id)
        if card is None:
            return ()
        # 没登记 Provider 时退回卡片上的 provider_ids，health 明示 unknown。
        return tuple(
            Provider(
                provider_id=pid,
                capability_id=capability_id,
                adapter="",
                host="",
                contract_version="",
                data_scope="",
                health="unknown",
            )
            for pid in card.provider_ids
        )

    def select_provider(self, capability_id: str, *, now: float) -> Provider | None:
        """默认选健康者；没有健康者时退回 unknown，绝不选 down。"""

        providers = self.providers_for(capability_id)
        for provider in providers:
            if provider.is_healthy(now):
                return provider
        for provider in providers:
            if provider.health == "unknown" and not provider.expired(now):
                return provider
        return None

    def diagnostics(self, capability_id: str, *, now: float) -> list[dict[str, Any]]:
        """诊断视图：健康与离线都列出来，选中项单独标。"""

        selected = self.select_provider(capability_id, now=now)
        out: list[dict[str, Any]] = []
        for provider in self.providers_for(capability_id):
            out.append(provider.to_dict(selected=selected is not None and provider.provider_id == selected.provider_id))
        return out

    # -- profiles ---------------------------------------------------------

    def add_profile(self, profile: CapabilityProfile) -> None:
        existing = self._profiles.get(profile.profile_id)
        if existing is not None:
            if profile.revision < existing.revision:
                raise ProfileRevisionError(
                    f"profile {profile.profile_id!r}: revision 不能回退 "
                    f"({existing.revision} -> {profile.revision})"
                )
            if profile.revision == existing.revision and profile.digest != existing.digest:
                raise ProfileRevisionError(
                    f"profile {profile.profile_id!r}: 内容变了但 revision 仍是 "
                    f"{profile.revision}；必须升 revision"
                )
        self._profiles[profile.profile_id] = profile

    def profile(self, profile_id: str) -> CapabilityProfile | None:
        return self._profiles.get(profile_id)

    def profiles(self) -> tuple[CapabilityProfile, ...]:
        return tuple(self._profiles.values())

    def validate_binding(self, binding: CapabilityBinding, *, now: float) -> None:
        """旧 revision 的绑定不许静默生效。"""

        if not binding.profile_id:
            return
        profile = self._profiles.get(binding.profile_id)
        if profile is None:
            raise BindingError(
                BINDING_PROFILE_UNKNOWN,
                "绑定引用的 profile 不在目录里",
                {"profile_id": binding.profile_id},
            )
        if binding.profile_revision != profile.revision:
            raise BindingError(
                BINDING_PROFILE_STALE,
                "绑定的 profile revision 已过期，必须由宿主重新签发",
                {
                    "profile_id": binding.profile_id,
                    "binding_revision": binding.profile_revision,
                    "current_revision": profile.revision,
                },
            )
        if binding.profile_digest and binding.profile_digest != profile.digest:
            raise BindingError(
                BINDING_PROFILE_STALE,
                "绑定的 profile 内容摘要与当前模板不一致",
                {
                    "profile_id": binding.profile_id,
                    "binding_digest": binding.profile_digest,
                    "current_digest": profile.digest,
                },
            )

    # -- 最小默认集 -------------------------------------------------------

    def minimal_default(self) -> tuple[str, ...]:
        return self._minimal_default

    def minimal_default_catalog_ids(self) -> tuple[str, ...]:
        """最小默认集展开成 catalog id，供 search 过滤与未绑定 call 判定。"""

        out: list[str] = []
        for capability_id in self._minimal_default:
            for provider in self.providers_for(capability_id):
                out.append(provider.provider_id)
        return tuple(dict.fromkeys(out))

    def assert_unbound_allowed(self, name: str) -> None:
        """未绑定请求只能使用明确配置的最小默认集。"""

        allowed_caps = set(self._minimal_default)
        allowed_catalog = set(self.minimal_default_catalog_ids())
        if name in allowed_caps or name in allowed_catalog:
            return
        raise BindingError(
            BINDING_UNBOUND_DEFAULT,
            "未绑定请求只能使用最小默认集",
            {
                "requested": name,
                "minimal_default": sorted(allowed_caps),
                "minimal_default_catalog_ids": sorted(allowed_catalog),
            },
        )


# ---------------------------------------------------------------------------
# 热池：宿主只给身份信封，绑定由网关按 profile 合成
#
# 热池 = 某个 binding 的可见集，只在会话内存在，不落库；冷池是目录形态。
# 身份信封不引入新协议：``<profile_id>@<revision>`` 就是宿主签发的全部信息，
# 其余字段（可见集、可调用集、工作区模式、预算）全部从对象表读出来。
# ---------------------------------------------------------------------------

PROFILE_ENVELOPE = "<profile_id>@<revision>"


def parse_profile_envelope(spec: str) -> tuple[str, int]:
    """把 ``<profile_id>@<revision>`` 拆成 ``(profile_id, revision)``。

    格式不合法不新造错误码：复用 ``INVALID_ARGS``，错误里写清楚期望格式。
    """

    raw = str(spec or "").strip()
    profile_id, sep, revision = raw.partition("@")
    profile_id = profile_id.strip()
    revision = revision.strip()
    if not sep or not profile_id or not revision:
        raise BindingError(
            INVALID_ARGS,
            f"profile 期望格式 {PROFILE_ENVELOPE}，得到 {raw!r}",
            {"profile": raw, "expected": PROFILE_ENVELOPE},
        )
    try:
        value = int(revision)
    except ValueError:
        value = 0
    if value < 1:
        raise BindingError(
            INVALID_ARGS,
            f"profile 的 revision 必须是 >=1 的整数，得到 {revision!r}",
            {"profile": raw, "expected": PROFILE_ENVELOPE},
        )
    return profile_id, value


def _catalog_ids_for(directory: CapabilityDirectory, capability_ids: Iterable[str]) -> tuple[str, ...]:
    """能力 id 展开成 catalog id；本来就是 catalog id 的原样保留。"""

    out: list[str] = []
    for capability_id in capability_ids:
        providers = directory.providers_for(capability_id)
        if providers:
            out.extend(provider.provider_id for provider in providers)
        else:
            out.append(capability_id)
    return tuple(dict.fromkeys(out))


def binding_from_profile(
    directory: CapabilityDirectory,
    spec: str,
    *,
    catalog_digest: str = "",
    caller: str = "",
    ttl_s: int = 3600,
) -> CapabilityBinding:
    """按 profile 合成一次会话绑定。

    可见集来自 ``base_capabilities``，可调用集来自 ``callable_capabilities``
    （空表示与可见集相同）——发现与授权因此是两件事。revision 不等于当前
    模板就报 ``BINDING_PROFILE_STALE``，绝不静默生效。

    每次合成都会生成独立的 ``binding_id`` / ``session_binding_id``；默认带
    1 小时有效期，显式传 ``ttl_s<=0`` 表示参数非法而不是“永不过期”。
    """

    if isinstance(ttl_s, bool) or not isinstance(ttl_s, (int, float)) or ttl_s <= 0:
        raise BindingError(
            INVALID_ARGS,
            f"ttl_s 必须是正数，得到 {ttl_s!r}",
            {"ttl_s": ttl_s, "expected": "> 0 的秒数"},
        )

    profile_id, revision = parse_profile_envelope(spec)
    profile = directory.profile(profile_id)
    if profile is None:
        raise BindingError(
            BINDING_PROFILE_UNKNOWN,
            "profile 不在对象表里",
            {"profile_id": profile_id},
        )
    if revision != profile.revision:
        raise BindingError(
            BINDING_PROFILE_STALE,
            "profile revision 已过期，必须由宿主按当前模板重新签发",
            {
                "profile_id": profile_id,
                "requested_revision": revision,
                "current_revision": profile.revision,
            },
        )
    now = time.time()
    profile_label = f"profile:{profile_id}@{revision}"
    return CapabilityBinding(
        binding_id=f"b-{uuid4().hex[:12]}",
        session_binding_id=f"sb-{uuid4().hex[:12]}",
        profile_revision=revision,
        catalog_digest=catalog_digest,
        profile_id=profile_id,
        profile_digest=profile.digest,
        profile_label=profile_label,
        issued_at=now,
        expires_at=now + float(ttl_s),
        caller=caller or "profile",
        workspace_mode=profile.workspace_mode,
        allowed_ids=_catalog_ids_for(directory, profile.base_capabilities),
        callable_ids=_catalog_ids_for(directory, profile.callable_capabilities),
        discovery_collections=profile.discovery_collections,
        provider_policy=profile.provider_policy,
        cost_budget_micros=profile.default_budget_micros,
    )


__all__ = [
    "AgentDefinition",
    "CapabilityBinding",
    "CapabilityCard",
    "CapabilityDirectory",
    "CapabilityObjectError",
    "CapabilityProfile",
    "Invocation",
    "PROFILE_ENVELOPE",
    "ProfileRevisionError",
    "Provider",
    "binding_from_profile",
    "parse_profile_envelope",
    "VALID_PROVIDER_HEALTH",
    "VALID_SIDE_EFFECTS",
    "VALID_WORKSPACE_MODES",
]
