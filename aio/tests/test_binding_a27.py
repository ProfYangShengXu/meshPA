"""A27：会话级能力绑定的三条验收（T31 / T32 / T34）。

用假目录 + 假适配器跑，不启动真实付费作业，也不发真实会话消息。
绑定由"宿主"在构造网关时给出；模型没有自填身份的入口。
"""

from __future__ import annotations

import json
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import pytest

from adapters.registry import AdapterRegistry
from app.main import Gateway, build_gateway
from core.binding import (
    BINDING_BUDGET_EXCEEDED,
    BINDING_NOT_CALLABLE,
    BINDING_PROVIDER_DENIED,
    BINDING_UNAVAILABLE,
    BINDING_WRITE_DENIED,
    READ_ONLY,
    READ_WRITE,
    BindingError,
    CapabilityBinding,
    GuardedAdapterRegistry,
    load_binding,
)
from core.errors import INVALID_ARGS, NOT_AUTHORIZED
from core.models import Candidate, Entry, ExecutionResult, SearchResult, Sig

NOW = 1_800_000_000.0
CATALOG_DIGEST = "sha256:cat1"


class _NullLedger:
    def record(self, *args, **kwargs) -> None:
        pass

    def record_event(self, *args, **kwargs) -> None:
        pass


class _StubCatalog:
    def __init__(self, entries: list[Entry]) -> None:
        self._entries = list(entries)
        self._by_id = {e.id: e for e in self._entries}

    def entries(self) -> list[Entry]:
        return list(self._entries)

    def get(self, name_or_id: str) -> Entry | None:
        entry = self._by_id.get(name_or_id)
        if entry is not None and entry.status == "promoted":
            return entry
        for candidate in self._entries:
            if candidate.name == name_or_id and candidate.status == "promoted":
                return candidate
        return None


class _StubIndex:
    """返回全部候选，让网关的可见范围过滤成为唯一闸口。"""

    def __init__(self, entries: list[Entry]) -> None:
        self.entries = list(entries)

    def search(self, descriptions, k: int = 3, query_id: str = "") -> SearchResult:
        candidates = [
            Candidate(id=e.id, kind=e.kind, name=e.name, use_when=e.use_when or "use it", group=e.group)
            for e in self.entries
        ]
        return SearchResult("ok", candidates, "", query_id=query_id)

    def nearest(self, text: str, k: int = 3) -> list[Entry]:
        return self.entries[:k]


class _WriteAdapter:
    def invoke(self, entry: Entry, arguments: dict, file_path: str | None = None) -> ExecutionResult:
        target = arguments.get("path")
        if target:
            Path(target).write_text("written by fake adapter", encoding="utf-8")
        return ExecutionResult(True, output="write ran")


class _ReadAdapter:
    def invoke(self, entry: Entry, arguments: dict, file_path: str | None = None) -> ExecutionResult:
        return ExecutionResult(True, output=f"read ran: {entry.id}")


def _entry(
    ident: str,
    *,
    side_effect: str = "read",
    provider: str = "local",
    group: str | None = "code-review",
    availability: str = "ready",
    sig: tuple[Sig, ...] = (),
    cost_micros: int = 0,
) -> Entry:
    return Entry(
        id=ident,
        kind="tool",
        name=ident.split(":", 1)[1],
        group=group,
        use_when="modify source files and run the repository tests",
        availability=availability,
        sig=list(sig),
        exec_ref={
            "adapter": "fake_write" if side_effect == "write" else "fake_read",
            "side_effect": side_effect,
            "provider": provider,
            "cost_micros": cost_micros,
        },
    )


def _entries() -> list[Entry]:
    return [
        _entry("tool:repo.diff"),
        _entry("tool:file.read", group="code-review"),
        _entry("tool:repo.apply_patch", side_effect="write"),
        _entry("tool:csv.write", side_effect="write", group="data"),
        _entry("tool:cloud.summarize", side_effect="read", provider="cloud", group="research"),
    ]


def _binding(
    mode: str,
    allowed: list[str],
    callable_ids: list[str],
    *,
    agent: str,
    generation: int = 1,
    profile_revision: int = 3,
    collections: list[str] | None = None,
    extra: dict | None = None,
) -> CapabilityBinding:
    payload = {
        "binding_id": f"b-{agent}-{generation}",
        "session_binding_id": f"sb-{agent}",
        "profile_revision": profile_revision,
        "catalog_digest": CATALOG_DIGEST,
        "issued_at": NOW - 10,
        "expires_at": NOW + 3600,
        "caller": "superagent",
        "agent_id": agent,
        "node_id": f"node-{agent}",
        "native_session_id": f"acp-{agent}",
        "generation": generation,
        "workspace_mode": mode,
        "allowed_ids": allowed,
        "callable_ids": callable_ids,
        "discovery_collections": collections if collections is not None else ["code-review"],
        "provider_policy": "local-only" if mode == READ_ONLY else "any",
        "cost_budget_micros": 1000,
    }
    payload.update(extra or {})
    return CapabilityBinding.from_dict(payload)


def _gateway(binding: CapabilityBinding, entries: list[Entry]) -> Gateway:
    inner = AdapterRegistry()
    inner.register("fake_write", _WriteAdapter())
    inner.register("fake_read", _ReadAdapter())
    guarded = GuardedAdapterRegistry(inner, binding)
    return Gateway(
        _StubCatalog(entries),
        _StubIndex(entries),
        guarded,
        _NullLedger(),
        {"retrieval": {"max_descriptions": 3}},
        binding=binding,
        now=lambda: NOW,
    )


# ---------------------------------------------------------------------------
# T31：两个会话并发检索相同描述，只得到各自可见范围，日志能定位宿主/节点
# ---------------------------------------------------------------------------


def test_t31_two_sessions_only_see_their_scope_and_logs_name_host_and_node():
    entries = _entries()
    review = _binding(
        READ_ONLY,
        ["tool:repo.diff", "tool:file.read", "tool:repo.apply_patch"],
        ["tool:repo.diff", "tool:file.read"],
        agent="review-agent",
    )
    coder = _binding(
        READ_WRITE,
        ["tool:repo.apply_patch", "tool:csv.write"],
        ["tool:repo.apply_patch", "tool:csv.write"],
        agent="coding-agent",
        collections=[],
    )
    gw_review = _gateway(review, entries)
    gw_code = _gateway(coder, entries)
    description = "modify source files and run the repository tests"

    with ThreadPoolExecutor(max_workers=2) as pool:
        future_review = pool.submit(gw_review.search, description, 3)
        future_code = pool.submit(gw_code.search, description, 3)
        review_out = future_review.result()
        code_out = future_code.result()

    assert review_out.failure is None and code_out.failure is None
    review_ids = {item["id"] for item in review_out.data["candidates"]}
    code_ids = {item["id"] for item in code_out.data["candidates"]}

    # 只得到授权范围内的候选；会话之间不串用。
    assert review_ids <= set(review.allowed_ids)
    assert code_ids <= set(coder.allowed_ids)
    assert "tool:csv.write" not in review_ids
    assert "tool:repo.diff" not in code_ids
    # 可见但未获准调用的写工具仍会出现在审查会话的候选里——发现 ≠ 调用。
    assert "tool:repo.apply_patch" in review_ids

    # 审计日志可定位真实宿主与节点。
    search_events = [event for event in gw_review.binding_log if event["event"] == "search"]
    assert search_events, gw_review.binding_log
    event = search_events[0]
    assert event["binding_id"] == review.binding_id
    assert event["session_binding_id"] == "sb-review-agent"
    assert event["agent_id"] == "review-agent"
    assert event["node_id"] == "node-review-agent"
    assert event["caller"] == "superagent"
    assert set(event["candidate_ids"]) <= set(review.allowed_ids)


def test_t31_index_corpus_is_filtered_before_retrieval(tmp_path: Path):
    catalog_path = tmp_path / "catalog.jsonl"
    catalog_path.write_text(
        "\n".join(json.dumps(entry.to_dict(), ensure_ascii=False) for entry in _entries()),
        encoding="utf-8",
    )
    review = _binding(
        READ_ONLY,
        ["tool:repo.diff", "tool:file.read"],
        ["tool:repo.diff", "tool:file.read"],
        agent="review-agent",
        collections=[],
    )
    gw_review = build_gateway(
        catalog_path=catalog_path,
        gaps_path=tmp_path / "gaps-review.db",
        availability_path=None,
        skills_dir=None,
        encoder_mode="hashing",
        binding=review,
    )
    review_ids = {entry.id for entry in gw_review.index.entries}
    assert review_ids <= {"tool:repo.diff", "tool:file.read"}
    assert "tool:csv.write" not in review_ids

    gw_all = build_gateway(
        catalog_path=catalog_path,
        gaps_path=tmp_path / "gaps-all.db",
        availability_path=None,
        skills_dir=None,
        encoder_mode="hashing",
    )
    assert "tool:csv.write" in {entry.id for entry in gw_all.index.entries}


# ---------------------------------------------------------------------------
# T32：只读会话直调写工具，网关拒绝，执行端也拒绝，文件无变化
# ---------------------------------------------------------------------------


def test_t32_readonly_session_cannot_call_a_write_tool_at_either_boundary(tmp_path: Path):
    target = tmp_path / "candidate.py"
    entries = _entries()
    review = _binding(
        READ_ONLY,
        ["tool:repo.diff", "tool:file.read", "tool:repo.apply_patch"],
        ["tool:repo.diff", "tool:file.read", "tool:repo.apply_patch"],
        agent="review-agent",
        collections=[],
    )
    gw = _gateway(review, entries)

    # 第一道：网关在调用前拒绝。
    outcome = gw.call("tool:repo.apply_patch", {"path": str(target)})
    assert not outcome.ok
    assert outcome.failure.code == NOT_AUTHORIZED
    assert outcome.failure.detail["binding"] == BINDING_WRITE_DENIED
    assert not target.exists(), "网关拒绝后文件不应出现"

    # 第二道：绕过网关，直接调执行端，也被拒且不落盘。
    entry = gw.catalog.get("tool:repo.apply_patch")
    with pytest.raises(BindingError) as raised:
        gw.adapters.invoke(entry, {"path": str(target)})
    assert raised.value.code == BINDING_WRITE_DENIED
    assert not target.exists(), "执行端拒绝后文件不应出现"

    # 连可见范围都不在的写工具，连"可调用"都不成立。
    hidden = gw.call("tool:csv.write", {"path": str(tmp_path / "x.csv")})
    assert not hidden.ok and hidden.failure.code == NOT_AUTHORIZED
    assert hidden.failure.detail["binding"] == BINDING_NOT_CALLABLE


def test_t32_call_time_checks_provider_health_budget_and_arguments():
    cloud = _entry("tool:cloud.summarize", provider="cloud", group="research")
    unavailable = _entry("tool:repo.patch", side_effect="write", availability="unavailable")
    expensive = _entry("tool:repo.compile", side_effect="write", cost_micros=5000)
    needs_arg = _entry("tool:repo.write", side_effect="write", sig=(Sig("path", "string", True),))
    entries = _entries() + [cloud, unavailable, expensive, needs_arg]
    binding = _binding(
        READ_WRITE,
        [e.id for e in entries],
        [e.id for e in entries],
        agent="coding-agent",
        extra={"provider_policy": "local-only", "cost_budget_micros": 1000},
    )
    gw = _gateway(binding, entries)

    cloud_out = gw.call("tool:cloud.summarize", {})
    assert not cloud_out.ok and cloud_out.failure.detail["binding"] == BINDING_PROVIDER_DENIED

    health_out = gw.call("tool:repo.patch", {"path": str(Path("/tmp/never"))})
    assert not health_out.ok and health_out.failure.detail["binding"] == BINDING_UNAVAILABLE

    budget_out = gw.call("tool:repo.compile", {"path": str(Path("/tmp/never"))})
    assert not budget_out.ok and budget_out.failure.detail["binding"] == BINDING_BUDGET_EXCEEDED

    args_out = gw.call("tool:repo.write", {})
    assert not args_out.ok and args_out.failure.code == INVALID_ARGS


# ---------------------------------------------------------------------------
# T34：连接重建后旧绑定失效；同一角色名不恢复临时授权
# ---------------------------------------------------------------------------


def test_t34_reconnect_drops_old_binding_and_does_not_restore_temporary_grant(tmp_path: Path):
    entries = _entries() + [_entry("tool:temp.dataset", group="temp-data")]
    old = _binding(
        READ_WRITE,
        ["tool:repo.apply_patch", "tool:csv.write", "tool:temp.dataset"],
        ["tool:repo.apply_patch", "tool:csv.write", "tool:temp.dataset"],
        agent="coding-agent",
        generation=1,
        profile_revision=3,
    )
    gw_old = _gateway(old, entries)
    assert gw_old.call("tool:temp.dataset", {}).ok, "旧会话在有效期内可以调用临时数据源"

    # 重连：新代次、新 profile 修订，角色名相同但临时授权不再出现。
    new = _binding(
        READ_WRITE,
        ["tool:repo.apply_patch", "tool:csv.write"],
        ["tool:repo.apply_patch", "tool:csv.write"],
        agent="coding-agent",
        generation=2,
        profile_revision=4,
    )
    gw_new = _gateway(new, entries)
    out = gw_new.call("tool:temp.dataset", {})
    assert not out.ok
    assert out.failure.code == NOT_AUTHORIZED
    assert out.failure.detail["binding"] == BINDING_NOT_CALLABLE

    # 旧绑定被宿主撤销后，即使拿旧绑定的请求也被拒。
    revoked = replace(old, revoked=True)
    gw_revoked = _gateway(revoked, entries)
    revoked_out = gw_revoked.call("tool:repo.apply_patch", {"path": str(tmp_path / "r.txt")})
    assert not revoked_out.ok
    assert revoked_out.failure.detail["binding"] in {"BINDING_REVOKED", "BINDING_NOT_CALLABLE"}
    assert not (tmp_path / "r.txt").exists()

    # 过期绑定在启动读取时就拒绝，不会带病服务。
    expired = replace(new, expires_at=1.0)
    with pytest.raises(BindingError):
        load_binding(json.dumps(expired.to_dict()))
