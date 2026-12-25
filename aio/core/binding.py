"""会话级能力绑定：检索可见范围与调用授权是两件事。

绑定由宿主（superagent）在进程启动前固定，通过宿主自有文件或环境变量
交给网关；模型不能自己填身份，也没有任何"当前 Agent"进程级变量。
一个网关进程只服务一个会话；需要两个会话时由宿主各起一个客户端，
共享只读目录（见评审 §19.2 第 2 条）。

本模块只做三件事：

1. 解析并校验宿主签发的绑定描述（``binding_id`` / ``session_binding_id`` /
   ``profile_revision`` / ``catalog_digest`` / 有效期 / 工作区模式）；
2. 在检索前给出"哪些 id 可见"，在调用前再查"这个 id 是否获准调用"；
   可见集合可以严格大于可调用集合，这就是"允许发现 ≠ 获准调用"；
3. 在执行边界再挡一次越界写入，避免网关层被绕过时直接落盘。
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

READ_ONLY = "read-only"
READ_WRITE = "read-write"
VALID_MODES = frozenset({READ_ONLY, READ_WRITE})

#: 名称末段的写动词。只有在 catalog 没有显式 ``exec_ref.side_effect`` 时兜底，
#: 且判为写比判为读更安全：读会话误拒一个读工具，远好于放过一次写。
WRITE_VERBS = frozenset(
    {
        "write",
        "create",
        "delete",
        "remove",
        "update",
        "edit",
        "modify",
        "move",
        "rename",
        "mkdir",
        "append",
        "upload",
        "send",
        "post",
        "put",
        "patch",
        "apply",
        "commit",
        "push",
        "exec",
        "run",
    }
)

BINDING_EXPIRED = "BINDING_EXPIRED"
BINDING_REVOKED = "BINDING_REVOKED"
BINDING_OUT_OF_SCOPE = "BINDING_OUT_OF_SCOPE"
BINDING_NOT_CALLABLE = "BINDING_NOT_CALLABLE"
BINDING_WRITE_DENIED = "BINDING_WRITE_DENIED"
BINDING_PROVIDER_DENIED = "BINDING_PROVIDER_DENIED"
BINDING_BUDGET_EXCEEDED = "BINDING_BUDGET_EXCEEDED"
BINDING_UNAVAILABLE = "BINDING_UNAVAILABLE"
BINDING_CATALOG_DRIFT = "BINDING_CATALOG_DRIFT"
# §18.2：profile 是有 revision 的模板；旧 revision 的绑定不许静默生效。
BINDING_PROFILE_UNKNOWN = "BINDING_PROFILE_UNKNOWN"
BINDING_PROFILE_STALE = "BINDING_PROFILE_STALE"
# 未绑定请求只能使用明确配置的最小默认集。
BINDING_UNBOUND_DEFAULT = "BINDING_UNBOUND_DEFAULT"


class BindingError(ValueError):
    """绑定不成立。``code`` 是给上层和审计看的稳定原因。"""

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
    if not isinstance(value, (list, tuple)):
        raise BindingError(BINDING_OUT_OF_SCOPE, f"{field_name} 必须是字符串数组")
    out: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise BindingError(BINDING_OUT_OF_SCOPE, f"{field_name} 含空项或非字符串")
        out.append(item.strip())
    return tuple(out)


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
    return any(_matches_one(p, ident, kind, group) for p in patterns)


def is_write_capability(entry: Any) -> bool:
    """条目是否写能力：先看 catalog 声明，再看名称兜底。"""

    exec_ref = getattr(entry, "exec_ref", {}) or {}
    declared = str(exec_ref.get("side_effect", "")).strip().lower()
    if declared in {"read", "write"}:
        return declared == "write"
    schema = getattr(entry, "schema", {}) or {}
    declared = str(schema.get("side_effect", "")).strip().lower()
    if declared in {"read", "write"}:
        return declared == "write"
    name = str(getattr(entry, "name", "") or getattr(entry, "id", ""))
    last = name.rsplit(".", 1)[-1].rsplit(":", 1)[-1].strip().lower()
    return last in WRITE_VERBS


@dataclass(frozen=True)
class CapabilityBinding:
    """一次会话的能力边界。宿主签发，网关只读消费。"""

    binding_id: str
    session_binding_id: str
    profile_revision: int
    catalog_digest: str = ""
    # §18.2 的 CapabilityProfile 引用；空串表示宿主没绑 profile（向后兼容）。
    profile_id: str = ""
    profile_digest: str = ""
    # profile 的可读标签（如 ``profile:coding@2``）；不替代唯一化的 binding_id。
    profile_label: str = ""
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
        if not isinstance(self.binding_id, str) or not self.binding_id.strip():
            raise BindingError(BINDING_OUT_OF_SCOPE, "binding_id 不能为空")
        if not isinstance(self.session_binding_id, str) or not self.session_binding_id.strip():
            raise BindingError(BINDING_OUT_OF_SCOPE, "session_binding_id 不能为空")
        if not isinstance(self.profile_revision, int) or isinstance(self.profile_revision, bool):
            raise BindingError(BINDING_OUT_OF_SCOPE, "profile_revision 必须是整数")
        if not isinstance(self.generation, int) or isinstance(self.generation, bool):
            raise BindingError(BINDING_OUT_OF_SCOPE, "generation 必须是整数")
        if self.workspace_mode not in VALID_MODES:
            raise BindingError(BINDING_OUT_OF_SCOPE, f"workspace_mode 必须是 {sorted(VALID_MODES)}")
        if self.workspace_mode == READ_WRITE and not self.caller:
            raise BindingError(BINDING_OUT_OF_SCOPE, "读写会话必须由宿主给出 caller")
        if self.cost_budget_micros is not None and self.cost_budget_micros < 0:
            raise BindingError(BINDING_OUT_OF_SCOPE, "cost_budget_micros 不能为负")

    # -- serialisation ---------------------------------------------------

    def to_dict(self) -> dict[str, Any]:
        return {
            "binding_id": self.binding_id,
            "session_binding_id": self.session_binding_id,
            "profile_revision": self.profile_revision,
            "profile_id": self.profile_id,
            "profile_digest": self.profile_digest,
            "profile_label": self.profile_label,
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
            catalog_digest=str(raw.get("catalog_digest", "")),
            profile_id=str(raw.get("profile_id", "")),
            profile_digest=str(raw.get("profile_digest", "")),
            profile_label=str(raw.get("profile_label", "")),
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

    # -- state and scope -------------------------------------------------

    @property
    def effective_callable_ids(self) -> tuple[str, ...]:
        # 没写 callable_ids 时退回 allowed_ids（向后兼容），但调用前仍会再查。
        return self.callable_ids or self.allowed_ids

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
        if self.state() != "active":
            return False
        if _matches(self.allowed_ids, ident, kind, group):
            return True
        return bool(self.discovery_collections) and group in self.discovery_collections

    def visible_entry(self, entry: Any) -> bool:
        return self.visible(entry.id, entry.kind, entry.group)

    def visible_candidate(self, candidate: Any) -> bool:
        return self.visible(candidate.id, candidate.kind, candidate.group)

    def allows_call(self, ident: str, kind: str, group: str | None = None) -> bool:
        # 关键区分：允许发现（allowed_ids）不等于获准调用（callable_ids）。
        return _matches(self.effective_callable_ids, ident, kind, group)

    def authorize_call(
        self,
        entry: Any,
        arguments: dict[str, Any] | None = None,
        *,
        now: float | None = None,
        catalog_digest: str = "",
    ) -> None:
        """调用前的最终检查：授权、工作区、提供者、健康、预算。"""

        self.assert_active(now)
        if self.catalog_digest and catalog_digest and self.catalog_digest != catalog_digest:
            raise BindingError(
                BINDING_CATALOG_DRIFT,
                "绑定的 catalog_digest 与当前目录不一致",
                {"pinned": self.catalog_digest, "current": catalog_digest},
            )
        if not self.allows_call(entry.id, entry.kind, entry.group):
            raise BindingError(
                BINDING_NOT_CALLABLE,
                "该能力在可见范围内，但未获准调用",
                {"id": entry.id, "workspace_mode": self.workspace_mode},
            )
        if entry.availability in {"unavailable", "disabled"} or entry.health == "down":
            raise BindingError(
                BINDING_UNAVAILABLE,
                "该能力当前不可用",
                {"id": entry.id, "availability": entry.availability, "health": entry.health},
            )
        if self.provider_policy == "local-only":
            provider = str((entry.exec_ref or {}).get("provider", "")).lower()
            if provider in {"cloud", "remote", "external", "saas"}:
                raise BindingError(
                    BINDING_PROVIDER_DENIED,
                    "只读本地策略不允许云端提供者",
                    {"id": entry.id, "provider": provider},
                )
        if self.workspace_mode == READ_ONLY and is_write_capability(entry):
            raise BindingError(
                BINDING_WRITE_DENIED,
                "只读会话不能调用写能力",
                {"id": entry.id},
            )
        if self.cost_budget_micros is not None:
            estimated = int((entry.exec_ref or {}).get("cost_micros", 0) or 0)
            if estimated > self.cost_budget_micros:
                raise BindingError(
                    BINDING_BUDGET_EXCEEDED,
                    "剩余预算不足以调用",
                    {"id": entry.id, "estimated": estimated, "budget": self.cost_budget_micros},
                )

    def assert_execution_allowed(self, entry: Any, arguments: dict[str, Any] | None = None) -> None:
        """执行边界复检；与 authorize_call 同源，但只保留与落盘相关的约束。"""

        self.assert_active()
        if not self.allows_call(entry.id, entry.kind, entry.group):
            raise BindingError(
                BINDING_NOT_CALLABLE,
                "执行端拒绝：该能力未获准调用",
                {"id": entry.id},
            )
        if self.workspace_mode == READ_ONLY and is_write_capability(entry):
            raise BindingError(
                BINDING_WRITE_DENIED,
                "执行端拒绝：只读会话越界写入",
                {"id": entry.id},
            )


def load_binding(source: str | Path | None) -> CapabilityBinding | None:
    """从文件路径或内联 JSON 读绑定；没有来源返回 None（未绑定）。"""

    if source is None:
        return None
    if isinstance(source, Path):
        text = source.read_text(encoding="utf-8")
    else:
        raw = str(source).strip()
        if not raw:
            return None
        if raw.startswith("{"):
            text = raw
        else:
            path = Path(raw)
            if not path.is_file():
                raise BindingError(BINDING_OUT_OF_SCOPE, f"绑定文件不存在: {raw}")
            text = path.read_text(encoding="utf-8")
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise BindingError(BINDING_OUT_OF_SCOPE, f"绑定不是合法 JSON: {exc}") from exc
    binding = CapabilityBinding.from_dict(data)
    binding.assert_active()
    return binding


class GuardedAdapterRegistry:
    """执行边界：在真正落盘前再查一次绑定，防止上层校验被绕过。"""

    def __init__(self, inner: Any, binding: CapabilityBinding) -> None:
        self._inner = inner
        self._binding = binding

    def register(self, name: str, adapter: Any) -> None:
        self._inner.register(name, adapter)

    def get(self, name: str) -> Any:
        return self._inner.get(name)

    def resolve(self, entry: Any) -> Any:
        return self._inner.resolve(entry)

    def invoke(
        self,
        entry: Any,
        arguments: dict[str, Any],
        file_path: str | None = None,
        *,
        now: float | None = None,
    ) -> Any:
        self._binding.assert_execution_allowed(entry, arguments)
        return self._inner.invoke(entry, arguments, file_path=file_path)


__all__ = [
    "BINDING_BUDGET_EXCEEDED",
    "BINDING_CATALOG_DRIFT",
    "BINDING_EXPIRED",
    "BINDING_NOT_CALLABLE",
    "BINDING_OUT_OF_SCOPE",
    "BINDING_PROFILE_STALE",
    "BINDING_PROFILE_UNKNOWN",
    "BINDING_PROVIDER_DENIED",
    "BINDING_REVOKED",
    "BINDING_UNAVAILABLE",
    "BINDING_UNBOUND_DEFAULT",
    "BINDING_WRITE_DENIED",
    "BindingError",
    "CapabilityBinding",
    "GuardedAdapterRegistry",
    "READ_ONLY",
    "READ_WRITE",
    "is_write_capability",
    "load_binding",
]
