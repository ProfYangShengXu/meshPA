"""A27：宿主侧绑定生命周期（代次 / 回收 / 可见≠可调用）。

这些测试不碰网络：只验证 superagent 这一侧的绑定归属与代次规则。
网关侧的执行拒绝见 All_in_one_mcp/tests/test_binding_a27.py。
"""

from __future__ import annotations

import json

import pytest

from xys_superagent.core.capability_binding import (
    BINDING_EXPIRED,
    BINDING_NOT_CALLABLE,
    BINDING_REVOKED,
    BINDING_STALE_GENERATION,
    BINDING_UNKNOWN,
    READ_ONLY,
    BindingError,
    BindingRegistry,
    CapabilityBinding,
    binding_env,
)


class _Ids:
    def __init__(self) -> None:
        self._n = 0

    def __call__(self) -> str:
        self._n += 1
        return f"{self._n:016d}"


class _Clock:
    def __init__(self, start: float = 1_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now


def _registry() -> tuple[BindingRegistry, _Clock]:
    clock = _Clock()
    return BindingRegistry(now=clock, id_factory=_Ids()), clock


def _issue(registry: BindingRegistry, *, callable_ids: list[str] | None = None) -> CapabilityBinding:
    return registry.issue(
        "sb-review",
        profile_revision=3,
        catalog_digest="sha256:cat1",
        caller="superagent",
        agent_id="review-agent",
        node_id="node-review",
        native_session_id="acp-1",
        workspace_mode=READ_ONLY,
        allowed_ids=["tool:git.diff", "tool:file.read", "tool:repo.apply_patch"],
        callable_ids=callable_ids if callable_ids is not None else ["tool:git.diff", "tool:file.read"],
        discovery_collections=["code-review"],
        provider_policy="local-only",
        ttl_s=3600,
    )


def test_discovery_is_not_call_authorization():
    registry, _ = _registry()
    binding = _issue(registry)
    # 可见：写工具在 allowed_ids 里，审查会话能看到它。
    assert binding.visible("tool:repo.apply_patch", "tool", "code-review")
    # 不可调用：callable_ids 里没有它。
    assert not binding.allows_call("tool:repo.apply_patch", "tool", "code-review")
    with pytest.raises(BindingError) as raised:
        binding.assert_call_allowed("tool:repo.apply_patch", "tool", "code-review")
    assert raised.value.code == BINDING_NOT_CALLABLE


def test_t34_reconnect_bumps_generation_and_rejects_the_old_binding():
    registry, clock = _registry()
    old = _issue(registry)
    clock.now += 1
    new = registry.reconnect(
        "sb-review",
        profile_revision=4,
        catalog_digest="sha256:cat1",
        allowed_ids=["tool:git.diff", "tool:file.read", "tool:repo.apply_patch"],
        callable_ids=["tool:git.diff", "tool:file.read"],
        discovery_collections=["code-review"],
        provider_policy="local-only",
        ttl_s=3600,
    )
    assert new.generation == old.generation + 1
    assert new.binding_id != old.binding_id

    assert registry.validate(new).binding_id == new.binding_id
    with pytest.raises(BindingError) as raised:
        registry.validate(old)
    assert raised.value.code == BINDING_STALE_GENERATION


def test_t34_same_role_does_not_restore_a_temporary_grant():
    registry, clock = _registry()
    old = _issue(registry, callable_ids=["tool:git.diff", "tool:file.read", "tool:temp.dataset"])
    assert old.allows_call("tool:temp.dataset", "tool", "temp-data")

    clock.now += 1
    # 同一 agent_id / 角色名重连；宿主重新计算范围，临时数据源不再列入。
    new = registry.reconnect(
        "sb-review",
        profile_revision=4,
        catalog_digest="sha256:cat1",
        allowed_ids=["tool:git.diff", "tool:file.read", "tool:repo.apply_patch"],
        callable_ids=["tool:git.diff", "tool:file.read"],
        discovery_collections=["code-review"],
        provider_policy="local-only",
        ttl_s=3600,
    )
    assert new.agent_id == old.agent_id == "review-agent"
    assert not new.allows_call("tool:temp.dataset", "tool", "temp-data")
    with pytest.raises(BindingError) as raised:
        registry.validate(old)
    assert raised.value.code == BINDING_STALE_GENERATION


def test_close_reclaims_the_binding():
    registry, _ = _registry()
    binding = _issue(registry)
    registry.close("sb-review")
    with pytest.raises(BindingError) as raised:
        registry.validate(binding)
    assert raised.value.code == BINDING_REVOKED


def test_expired_binding_is_rejected():
    registry, clock = _registry()
    binding = registry.issue(
        "sb-review",
        profile_revision=3,
        allowed_ids=["tool:git.diff"],
        callable_ids=["tool:git.diff"],
        ttl_s=5,
    )
    clock.now += 10
    with pytest.raises(BindingError) as raised:
        registry.validate(binding)
    assert raised.value.code == BINDING_EXPIRED


def test_reconnect_without_an_active_session_is_refused():
    registry, _ = _registry()
    with pytest.raises(BindingError) as raised:
        registry.reconnect("sb-missing", profile_revision=1)
    assert raised.value.code == BINDING_UNKNOWN


def test_stale_generation_events_are_audited_not_routed():
    registry, clock = _registry()
    old = _issue(registry)
    clock.now += 1
    registry.reconnect(
        "sb-review",
        profile_revision=4,
        allowed_ids=["tool:git.diff"],
        callable_ids=["tool:git.diff"],
        ttl_s=3600,
    )
    record = registry.note_stale(old, "agent_message_chunk:answer-from-old-turn")
    assert record["disposition"] == "audit_only"
    assert record["generation"] == old.generation
    assert record["payload"].endswith("answer-from-old-turn")
    # 审计不等于放行：旧绑定仍然不能 validate。
    with pytest.raises(BindingError) as raised:
        registry.validate(old)
    assert raised.value.code == BINDING_STALE_GENERATION
    assert any(item["event"] == "stale_event" for item in registry.audit())


def test_env_is_per_session_and_there_is_no_current_agent_switch():
    registry, _ = _registry()
    first = _issue(registry)
    second = registry.issue(
        "sb-coding",
        profile_revision=3,
        caller="superagent",
        agent_id="coding-agent",
        workspace_mode="read-write",
        allowed_ids=["tool:repo.apply_patch"],
        callable_ids=["tool:repo.apply_patch"],
        ttl_s=3600,
    )
    env_first = binding_env(first)
    env_second = binding_env(second)
    assert env_first != env_second
    assert env_first["AIMCP_CALLER"] == "superagent"
    assert env_first["AIMCP_SESSION"] == "sb-review"
    parsed = CapabilityBinding.from_dict(json.loads(env_first["AIMCP_BINDING"]))
    assert parsed.binding_id == first.binding_id and parsed.generation == first.generation

    # 没有进程级"当前 Agent"开关：两个会话靠两个客户端，而不是一次 set。
    assert not hasattr(registry, "current")
    assert not hasattr(registry, "set_current")


def test_binding_json_roundtrip_keeps_the_two_sets_distinct():
    registry, _ = _registry()
    binding = _issue(registry)
    restored = CapabilityBinding.from_dict(json.loads(binding.to_json()))
    assert restored.allowed_ids == binding.allowed_ids
    assert restored.effective_callable_ids == binding.effective_callable_ids
    assert set(restored.allowed_ids) - set(restored.effective_callable_ids) == {"tool:repo.apply_patch"}
