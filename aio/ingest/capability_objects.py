"""读 §18.2 的对象表，并把 id 校验交给 ``ingest.check_ids`` 的同一条守卫。

两处输入：

* ``capabilities.toml``（superagent 仓库）—— 既有能力表；本模块只读它的
  ``[[capability]]``，新字段 ``kind/side_effect/deps/version_summary/providers``
  都加在同一张表上；
* ``capability_objects.toml``（All_in_one_mcp 的 ``data/``）—— Provider /
  CapabilityProfile / AgentDefinition 与最小默认集。

这里不新增 id 命名空间：``Provider.provider_id`` 必须是 catalog 里已有的
``skill:`` / ``tool:`` id，``Profile.base_capabilities`` / ``minimal_default``
必须引用能力表里已有的 id。校验函数 ``check_object_ids`` 由
``ingest/check_ids.py`` 复用，输出与 A1 的差集报告同形。
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from core.capability_objects import (
    AgentDefinition,
    CapabilityCard,
    CapabilityDirectory,
    CapabilityObjectError,
    CapabilityProfile,
    Provider,
)

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OBJECTS = ROOT / "data" / "capability_objects.toml"
DEFAULT_TEMPLATES = ROOT / "data" / "identity_templates.toml"
OBJECTS_ENV = "CAPABILITY_OBJECTS"


class ObjectTableError(ValueError):
    """对象表不可读或格式不合法。"""


@dataclass
class ObjectTable:
    providers: list[Provider] = field(default_factory=list)
    profiles: list[CapabilityProfile] = field(default_factory=list)
    agents: list[AgentDefinition] = field(default_factory=list)
    minimal_default: tuple[str, ...] = ()

    def is_empty(self) -> bool:
        return not (self.providers or self.profiles or self.agents or self.minimal_default)

    def to_dict(self) -> dict[str, Any]:
        return {
            "providers": [p.to_dict() for p in self.providers],
            "profiles": [p.to_dict() for p in self.profiles],
            "agents": [a.to_dict() for a in self.agents],
            "minimal_default": list(self.minimal_default),
        }


def resolve_objects_path(explicit: str | Path | None = None) -> Path | None:
    """显式参数 → ``$CAPABILITY_OBJECTS`` → ``data/capability_objects.toml``。"""

    if explicit:
        return Path(explicit)
    env = os.environ.get(OBJECTS_ENV)
    if env:
        return Path(env)
    return DEFAULT_OBJECTS if DEFAULT_OBJECTS.is_file() else None


def _read_toml(path: str | Path) -> dict[str, Any]:
    target = Path(path)
    if not target.is_file():
        raise ObjectTableError(f"对象表不存在: {target}")
    try:
        with target.open("rb") as fh:
            data = tomllib.load(fh)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ObjectTableError(f"{target} 不是合法 TOML: {exc}") from exc
    if not isinstance(data, dict):
        raise ObjectTableError(f"{target} 顶层必须是表")
    return data


def load_capability_cards(path: str | Path) -> list[CapabilityCard]:
    """读能力表的 ``[[capability]]``，构造 CapabilityCard（不写回）。"""

    data = _read_toml(path)
    raw_caps = data.get("capability")
    if not isinstance(raw_caps, list):
        raise ObjectTableError(f"{path} 缺少 [[capability]] 数组")
    cards: list[CapabilityCard] = []
    for index, raw in enumerate(raw_caps, 1):
        if not isinstance(raw, dict):
            raise ObjectTableError(f"{path} 第 {index} 个 capability 不是表")
        try:
            cards.append(CapabilityCard.from_mapping(raw, where=f"{path} capability {index}"))
        except CapabilityObjectError as exc:
            raise ObjectTableError(str(exc)) from exc
    return cards


def load_object_table(path: str | Path) -> ObjectTable:
    """读 Provider / Profile / Agent / 最小默认集。缺省段按空处理。"""

    data = _read_toml(path)
    table = ObjectTable()
    for name, factory, bucket in (
        ("provider", Provider.from_mapping, table.providers),
        ("profile", CapabilityProfile.from_mapping, table.profiles),
        ("agent", AgentDefinition.from_mapping, table.agents),
    ):
        raw_items = data.get(name, [])
        if raw_items is None:
            raw_items = []
        if not isinstance(raw_items, list):
            raise ObjectTableError(f"{path}: [[{name}]] 必须是表数组")
        for index, raw in enumerate(raw_items, 1):
            if not isinstance(raw, dict):
                raise ObjectTableError(f"{path}: 第 {index} 个 {name} 不是表")
            try:
                bucket.append(factory(raw, where=f"{path} {name} {index}"))
            except CapabilityObjectError as exc:
                raise ObjectTableError(str(exc)) from exc
    policy = data.get("policy") or {}
    if not isinstance(policy, dict):
        raise ObjectTableError(f"{path}: [policy] 必须是表")
    minimal = policy.get("minimal_default", [])
    if isinstance(minimal, str):
        minimal = [minimal]
    if not isinstance(minimal, list) or not all(isinstance(item, str) and item.strip() for item in minimal):
        raise ObjectTableError(f"{path}: policy.minimal_default 必须是字符串数组")
    table.minimal_default = tuple(item.strip() for item in minimal)
    return table


def _profile_ids_of(profiles: Any) -> set[str]:
    """从目录 / 对象表 / 列表 / 路径提取 profile_id 集合，供模板校验。"""

    if isinstance(profiles, (str, Path)):
        profiles = load_object_table(profiles).profiles
    accessor = getattr(profiles, "profiles", profiles)
    items = accessor() if callable(accessor) else accessor
    out: set[str] = set()
    for item in items or ():
        if isinstance(item, str):
            out.add(item.strip())
        else:
            out.add(str(getattr(item, "profile_id", "") or "").strip())
    out.discard("")
    return out


def load_identity_templates(
    path: str | Path = DEFAULT_TEMPLATES,
    profiles: Any = None,
) -> dict[str, dict[str, str]]:
    """读会话身份模板；只接受 ``profile_id`` / ``note``，禁止硬编码 ``revision``。

    返回 ``{template_name: {profile_id, note}}``。模板名是角色名，可以不同于
    ``profile_id``；给出 ``profiles``（目录 / 对象表 / profile id 列表 / 对象表
    路径）时校验每个 ``profile_id`` 都落在 profiles 里。模板的 revision 由调用方
    在绑定前从对象表现取，避免 profile 升版时模板集体 STALE。
    """

    data = _read_toml(path)
    raw_templates = data.get("template")
    if not isinstance(raw_templates, dict) or not raw_templates:
        raise ObjectTableError(f"{path} 缺少 [template.*] 模板")
    known = _profile_ids_of(profiles) if profiles is not None else None
    templates: dict[str, dict[str, str]] = {}
    for name, raw in raw_templates.items():
        if not isinstance(raw, dict):
            raise ObjectTableError(f"{path}: template.{name} 必须是表")
        if "revision" in raw:
            raise ObjectTableError(f"{path}: template.{name} 不许写 revision，必须从对象表现取")
        allowed = {"profile_id", "note"}
        extra = sorted(set(raw) - allowed)
        if extra:
            raise ObjectTableError(f"{path}: template.{name} 含不允许的字段 {extra}")
        values: dict[str, str] = {}
        for field in ("profile_id", "note"):
            value = raw.get(field)
            if not isinstance(value, str) or not value.strip():
                raise ObjectTableError(f"{path}: template.{name}.{field} 必须是非空字符串")
            values[field] = value.strip()
        if known is not None and values["profile_id"] not in known:
            raise ObjectTableError(
                f"{path}: template.{name}.profile_id={values['profile_id']!r} 不在 profiles 里"
            )
        templates[str(name)] = values
    return templates


def build_directory(capabilities_path: str | Path, objects_path: str | Path) -> CapabilityDirectory:
    """把能力表与对象表装成只读目录；重复 id / revision 回退在这里就报错。"""

    cards = load_capability_cards(capabilities_path)
    objects = load_object_table(objects_path)
    try:
        return CapabilityDirectory(
            cards=cards,
            providers=objects.providers,
            profiles=objects.profiles,
            agents=objects.agents,
            minimal_default=objects.minimal_default,
        )
    except CapabilityObjectError as exc:
        raise ObjectTableError(str(exc)) from exc


def _duplicates(items: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    dup: list[str] = []
    for item in items:
        if item in seen and item not in dup:
            dup.append(item)
        seen.add(item)
    return dup


def check_object_ids(
    catalog_ids: Iterable[str],
    capability_ids: Iterable[str],
    table: ObjectTable,
) -> dict[str, Any]:
    """新对象走与 A1 同一条断言：引用必须落在既有 id 空间里。

    返回五类差集 + 三类重复 id；空表示一致。
    """

    catalog = set(catalog_ids)
    capabilities = set(capability_ids)
    profile_ids = {profile.profile_id for profile in table.profiles}

    missing_providers = sorted(
        {
            provider.provider_id
            for provider in table.providers
            if provider.provider_id not in catalog
        }
    )
    missing_provider_capabilities = sorted(
        {
            provider.capability_id
            for provider in table.providers
            if provider.capability_id not in capabilities
        }
    )
    # 身份模板可以用 ``skill:*`` 这类通配模式表达“看见某类 catalog 条目”；
    # profile 也可以直接引用 catalog id（如 ``skill:arxiv``），两者都不按缺失处理。
    def _known(capability_id: str) -> bool:
        return (
            capability_id in capabilities
            or capability_id in catalog
            or capability_id.endswith("*")
        )

    missing_base_capabilities = sorted(
        {
            capability_id
            for profile in table.profiles
            for capability_id in profile.base_capabilities
            if not _known(capability_id)
        }
    )
    # §19：profile 还可以单独声明"可调用"子集；它同样只能引用既有能力 id。
    missing_callable_capabilities = sorted(
        {
            capability_id
            for profile in table.profiles
            for capability_id in profile.callable_capabilities
            if not _known(capability_id)
        }
    )
    missing_profiles = sorted(
        {
            agent.default_profile
            for agent in table.agents
            if agent.default_profile not in profile_ids
        }
    )
    missing_minimal_default = sorted(
        {capability_id for capability_id in table.minimal_default if capability_id not in capabilities}
    )
    return {
        "missing_providers": missing_providers,
        "missing_provider_capabilities": missing_provider_capabilities,
        "missing_base_capabilities": missing_base_capabilities,
        "missing_callable_capabilities": missing_callable_capabilities,
        "missing_profiles": missing_profiles,
        "missing_minimal_default": missing_minimal_default,
        "duplicate_providers": _duplicates(p.provider_id for p in table.providers),
        "duplicate_profiles": _duplicates(p.profile_id for p in table.profiles),
        "duplicate_agents": _duplicates(a.agent_id for a in table.agents),
    }


def object_failed(report: dict[str, Any]) -> bool:
    return any(
        report.get(key)
        for key in (
            "missing_providers",
            "missing_provider_capabilities",
            "missing_base_capabilities",
            "missing_callable_capabilities",
            "missing_profiles",
            "missing_minimal_default",
            "duplicate_providers",
            "duplicate_profiles",
            "duplicate_agents",
        )
    )


__all__ = [
    "DEFAULT_OBJECTS",
    "DEFAULT_TEMPLATES",
    "OBJECTS_ENV",
    "ObjectTable",
    "ObjectTableError",
    "build_directory",
    "check_object_ids",
    "load_capability_cards",
    "load_identity_templates",
    "load_object_table",
    "object_failed",
    "resolve_objects_path",
]
