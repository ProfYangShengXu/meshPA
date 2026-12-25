"""A26：能力下放与控制器边界（评审 §18.2）的五条验收。

全部用假目录 + 假适配器，不启动真实付费作业、不读真实 catalog。
覆盖：

* T-A26-1 同一能力两个 Provider，一健康一离线 → 默认选健康者，诊断视图看得到两个；
* T-A26-2 profile 改字段必须升 revision；旧 revision 的绑定不许静默生效；
* T-A26-3 未绑定请求只能拿最小默认集，且集合可列出；
* T-A26-4 允许发现但未获准调用 → 检索能返回、调用被拒；
* T-A26-5 关掉能力管理 → 普通 search / call 仍能跑。

另附 ``check_ids`` 对新对象 id 的守卫用例，证明没有第二套 id 空间。
"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from adapters.registry import AdapterRegistry
from app.main import Gateway, build_gateway
from core.binding import (
    BINDING_NOT_CALLABLE,
    BINDING_PROFILE_STALE,
    BINDING_UNBOUND_DEFAULT,
    READ_WRITE,
    CapabilityBinding,
    GuardedAdapterRegistry,
)
from core.capability_objects import (
    AgentDefinition,
    CapabilityCard,
    CapabilityDirectory,
    CapabilityProfile,
    ProfileRevisionError,
    Provider,
)
from core.errors import NOT_AUTHORIZED
from core.models import Candidate, Entry, ExecutionResult, SearchResult
from ingest.capability_objects import check_object_ids, load_capability_cards
from ingest.check_ids import main as check_ids_main
from ingest.invocations import InvocationLedger

NOW = 1_800_000_000.0
CATALOG_DIGEST = "sha256:cat1"
DESC = "modify source files and run the repository tests"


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
    """返回全部候选，让网关的可见范围/最小默认集过滤成为唯一闸口。"""

    def __init__(self, entries: list[Entry]) -> None:
        self.entries = list(entries)

    def search(self, descriptions, k: int = 3, query_id: str = "") -> SearchResult:
        candidates = [
            Candidate(id=e.id, kind=e.kind, name=e.name, use_when=e.use_when or DESC, group=e.group)
            for e in self.entries
        ]
        return SearchResult("ok", candidates, "", query_id=query_id)

    def nearest(self, text: str, k: int = 3) -> list[Entry]:
        return self.entries[:k]


class _IdAdapter:
    """执行结果里带上条目 id，测试就能断言实际选中了哪个 Provider。"""

    def invoke(self, entry: Entry, arguments: dict, file_path: str | None = None) -> ExecutionResult:
        return ExecutionResult(True, output=f"ran {entry.id}")


def _entry(ident: str) -> Entry:
    return Entry(
        id=ident,
        kind="tool",
        name=ident.split(":", 1)[1],
        group="code-review",
        use_when=DESC,
        availability="ready",
        exec_ref={"adapter": "id_adapter", "side_effect": "read", "provider": "local", "cost_micros": 7},
    )


def _card(capability_id: str, provider_ids: list[str], *, side_effect: str = "read") -> CapabilityCard:
    return CapabilityCard(
        capability_id=capability_id,
        kind="tool",
        purpose=DESC,
        inputs=("path",),
        outputs=("text",),
        side_effect=side_effect,
        deps=(),
        provider_ids=tuple(provider_ids),
        version_summary="v1",
    )


def _provider(provider_id: str, capability_id: str, health: str) -> Provider:
    return Provider(
        provider_id=provider_id,
        capability_id=capability_id,
        adapter="id_adapter",
        host="local",
        contract_version="1.0",
        data_scope="local-only",
        health=health,
    )


def _profile(
    *,
    profile_id: str = "code-review",
    revision: int = 1,
    base: tuple[str, ...] = ("cap.a",),
    budget: int | None = 1000,
) -> CapabilityProfile:
    return CapabilityProfile(
        profile_id=profile_id,
        revision=revision,
        base_capabilities=base,
        discovery_collections=("code-review",),
        provider_policy="local-only",
        default_budget_micros=budget,
    )


def _binding(*, allowed: list[str], callable_ids: list[str], profile: CapabilityProfile | None = None) -> CapabilityBinding:
    payload = {
        "binding_id": "b-a26",
        "session_binding_id": "sb-a26",
        "profile_revision": profile.revision if profile else 1,
        "profile_id": profile.profile_id if profile else "",
        "profile_digest": profile.digest if profile else "",
        "catalog_digest": CATALOG_DIGEST,
        "issued_at": NOW - 10,
        "expires_at": NOW + 3600,
        "caller": "superagent",
        "agent_id": "review-agent",
        "node_id": "node-a26",
        "native_session_id": "acp-a26",
        "generation": 1,
        "workspace_mode": READ_WRITE,
        "allowed_ids": allowed,
        "callable_ids": callable_ids,
        "discovery_collections": [],
        "provider_policy": "any",
        "cost_budget_micros": 1000,
    }
    return CapabilityBinding.from_dict(payload)


def _gateway(
    entries: list[Entry],
    *,
    directory: CapabilityDirectory | None = None,
    binding: CapabilityBinding | None = None,
    invocations: InvocationLedger | None = None,
) -> Gateway:
    inner = AdapterRegistry()
    inner.register("id_adapter", _IdAdapter())
    adapters = GuardedAdapterRegistry(inner, binding) if binding is not None else inner
    return Gateway(
        _StubCatalog(entries),
        _StubIndex(entries),
        adapters,
        _NullLedger(),
        {"retrieval": {"max_descriptions": 3}},
        catalog_digest=CATALOG_DIGEST,
        binding=binding,
        directory=directory,
        invocations=invocations,
        now=lambda: NOW,
    )


# ---------------------------------------------------------------------------
# T-A26-1
# ---------------------------------------------------------------------------


def test_t_a26_1_healthy_provider_is_the_default_and_diagnostics_keep_both():
    entries = [_entry("tool:a"), _entry("tool:b")]
    directory = CapabilityDirectory(
        cards=[_card("cap.x", ["tool:a", "tool:b"])],
        # 故意把离线的放在前面：默认选择不能等于"取第一个"。
        providers=[_provider("tool:b", "cap.x", "down"), _provider("tool:a", "cap.x", "up")],
        minimal_default=("cap.x",),
    )
    gw = _gateway(entries, directory=directory)

    out = gw.call("cap.x")
    assert out.ok and out.output == "ran tool:a"

    diagnostics = gw.provider_diagnostics("cap.x")
    assert {item["provider_id"] for item in diagnostics} == {"tool:a", "tool:b"}
    assert {item["provider_id"]: item["health"] for item in diagnostics} == {
        "tool:a": "up",
        "tool:b": "down",
    }
    assert [item["provider_id"] for item in diagnostics if item["selected"]] == ["tool:a"]


# ---------------------------------------------------------------------------
# T-A26-2
# ---------------------------------------------------------------------------


def test_t_a26_2_profile_change_needs_a_new_revision_and_stale_binding_is_rejected():
    entries = [_entry("tool:a")]
    directory = CapabilityDirectory(
        cards=[_card("cap.a", ["tool:a"])],
        providers=[_provider("tool:a", "cap.a", "up")],
        profiles=[_profile()],
        minimal_default=("cap.a",),
    )
    current = directory.profile("code-review")
    assert current is not None
    binding_v1 = _binding(allowed=["tool:a"], callable_ids=["tool:a"], profile=current)
    gw_v1 = _gateway(entries, directory=directory, binding=binding_v1)
    assert gw_v1.call("tool:a").ok

    # 改一个字段但 revision 不变：表本身必须拒绝。
    changed = _profile(base=("cap.a", "cap.b"))
    with pytest.raises(ProfileRevisionError):
        directory.add_profile(changed)

    # 升到 rev2 后，旧 rev1 的绑定不能再静默生效。
    rev2 = changed.with_revision(2)
    directory.add_profile(rev2)
    stale = gw_v1.call("tool:a")
    assert not stale.ok
    assert stale.failure.code == NOT_AUTHORIZED
    assert stale.failure.detail["binding"] == BINDING_PROFILE_STALE

    # 宿主按新 revision 重新签发后可以调用。
    binding_v2 = replace(
        binding_v1,
        binding_id="b-a26-v2",
        profile_revision=2,
        profile_digest=rev2.digest,
    )
    assert _gateway(entries, directory=directory, binding=binding_v2).call("tool:a").ok


# ---------------------------------------------------------------------------
# T-A26-3
# ---------------------------------------------------------------------------


def test_t_a26_3_unbound_requests_only_get_the_listable_minimal_default():
    entries = [_entry("tool:a"), _entry("tool:b")]
    directory = CapabilityDirectory(
        cards=[_card("cap.a", ["tool:a"]), _card("cap.b", ["tool:b"])],
        providers=[_provider("tool:a", "cap.a", "up"), _provider("tool:b", "cap.b", "up")],
        minimal_default=("cap.a",),
    )
    gw = _gateway(entries, directory=directory)

    # 集合本身可列出。
    assert gw.minimal_default_ids() == ("cap.a",)

    result = gw.search(DESC, k=3)
    assert result.failure is None
    assert {item["id"] for item in result.data["candidates"]} == {"tool:a"}

    denied = gw.call("cap.b")
    assert not denied.ok
    assert denied.failure.code == NOT_AUTHORIZED
    assert denied.failure.detail["binding"] == BINDING_UNBOUND_DEFAULT
    assert denied.failure.detail["minimal_default"] == ["cap.a"]

    # 最小默认集内的能力照常可用。
    assert gw.call("cap.a").ok


# ---------------------------------------------------------------------------
# T-A26-4
# ---------------------------------------------------------------------------


def test_t_a26_4_discoverable_but_not_callable():
    entries = [_entry("tool:a"), _entry("tool:b")]
    binding = _binding(allowed=["tool:a", "tool:b"], callable_ids=["tool:a"])
    gw = _gateway(entries, binding=binding)

    result = gw.search(DESC, k=3)
    ids = {item["id"] for item in result.data["candidates"]}
    assert "tool:b" in ids, "允许发现的条目必须能检索到"

    denied = gw.call("tool:b")
    assert not denied.ok
    assert denied.failure.code == NOT_AUTHORIZED
    assert denied.failure.detail["binding"] == BINDING_NOT_CALLABLE
    assert gw.call("tool:a").ok


# ---------------------------------------------------------------------------
# T-A26-5
# ---------------------------------------------------------------------------


def test_t_a26_5_capability_management_can_be_turned_off(tmp_path: Path):
    entries = [_entry("tool:a"), _entry("tool:b")]

    # 不装配目录：普通 call 完全照旧。
    gw = _gateway(entries)
    assert gw.directory is None
    assert gw.minimal_default_ids() == ()
    assert gw.call("tool:a").ok
    assert gw.call("tool:b").ok

    # 走 build_gateway 且不给对象表：不启用能力管理，普通检索仍能跑。
    catalog = tmp_path / "catalog.jsonl"
    catalog.write_text(
        "\n".join(json.dumps(entry.to_dict(), ensure_ascii=False) for entry in entries),
        encoding="utf-8",
    )
    built = build_gateway(
        catalog_path=catalog,
        gaps_path=tmp_path / "gaps.db",
        availability_path=None,
        skills_dir=None,
        encoder_mode="hashing",
    )
    assert built.directory is None
    assert built.invocations is None
    assert built.search(DESC, k=3).failure is None


# ---------------------------------------------------------------------------
# Invocation（§18.2 第 6 个对象）
# ---------------------------------------------------------------------------


def test_invocation_is_recorded_with_binding_capability_provider_and_cost(tmp_path: Path):
    ledger = InvocationLedger(tmp_path / "gaps.db")
    entries = [_entry("tool:a")]
    directory = CapabilityDirectory(
        cards=[_card("cap.a", ["tool:a"])],
        providers=[_provider("tool:a", "cap.a", "up")],
        profiles=[_profile()],
        minimal_default=("cap.a",),
    )
    profile = directory.profile("code-review")
    binding = _binding(allowed=["cap.a", "tool:a"], callable_ids=["cap.a", "tool:a"], profile=profile)
    gw = _gateway(entries, directory=directory, binding=binding, invocations=ledger)

    assert gw.call("cap.a").ok

    rows = ledger.list()
    assert len(rows) == 1
    row = rows[0]
    assert row["binding_id"] == binding.binding_id
    assert row["capability_id"] == "cap.a"
    assert row["capability_version"] == "v1"
    assert row["provider_id"] == "tool:a"
    assert row["result"] == "ok"
    assert row["cost_micros"] == 7


# ---------------------------------------------------------------------------
# check_ids 复用：新对象必须落在既有 id 空间里
# ---------------------------------------------------------------------------


def _write_catalog(path: Path, ids: list[str]) -> None:
    lines = [
        json.dumps({"id": ident, "kind": ident.split(":", 1)[0]}, ensure_ascii=False)
        for ident in ids
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _write_capabilities(path: Path, provider: str) -> None:
    path.write_text(
        "[[capability]]\n"
        'id = "cap.a"\n'
        'name = "do the thing"\n'
        'when = "a thing must be done"\n'
        'inputs = ["path"]\n'
        'outputs = ["text"]\n'
        f'provider = "{provider}"\n'
        'cost = "low"\n'
        'evidence = "text returned"\n'
        'kind = "tool"\n'
        'side_effect = "read"\n'
        'deps = []\n'
        'version_summary = "v1"\n',
        encoding="utf-8",
    )


def test_check_ids_guards_provider_profile_agent_and_minimal_default(tmp_path: Path, capsys):
    catalog = tmp_path / "catalog.jsonl"
    capabilities = tmp_path / "capabilities.toml"
    objects = tmp_path / "capability_objects.toml"
    _write_catalog(catalog, ["tool:a"])
    _write_capabilities(capabilities, "tool:a")
    objects.write_text(
        "[[provider]]\n"
        'provider_id = "tool:ghost"\n'
        'capability_id = "cap.ghost"\n'
        'adapter = "x"\n'
        'host = "local"\n'
        'contract_version = "1"\n'
        'data_scope = "local-only"\n'
        'health = "unknown"\n'
        "[[profile]]\n"
        'profile_id = "p1"\n'
        "revision = 1\n"
        'base_capabilities = ["cap.ghost"]\n'
        'discovery_collections = []\n'
        'provider_policy = "any"\n'
        "[[agent]]\n"
        'agent_id = "a1"\n'
        'runtime = "dsh"\n'
        'model_policy = "m"\n'
        'instructions_ref = "i.md"\n'
        'default_profile = "ghost-profile"\n'
        'memory_scope = "project"\n'
        "[policy]\n"
        'minimal_default = ["cap.ghost"]\n',
        encoding="utf-8",
    )

    rc = check_ids_main(
        [
            "--catalog",
            str(catalog),
            "--capabilities",
            str(capabilities),
            "--objects",
            str(objects),
        ]
    )
    report = json.loads(capsys.readouterr().out)

    assert rc != 0
    assert report["objects"]["missing_providers"] == ["tool:ghost"]
    assert report["objects"]["missing_provider_capabilities"] == ["cap.ghost"]
    assert report["objects"]["missing_base_capabilities"] == ["cap.ghost"]
    assert report["objects"]["missing_profiles"] == ["ghost-profile"]
    assert report["objects"]["missing_minimal_default"] == ["cap.ghost"]


def test_check_ids_accepts_objects_that_stay_inside_the_existing_id_space(tmp_path: Path, capsys):
    catalog = tmp_path / "catalog.jsonl"
    capabilities = tmp_path / "capabilities.toml"
    objects = tmp_path / "capability_objects.toml"
    _write_catalog(catalog, ["tool:a"])
    _write_capabilities(capabilities, "tool:a")
    objects.write_text(
        "[[provider]]\n"
        'provider_id = "tool:a"\n'
        'capability_id = "cap.a"\n'
        'adapter = "x"\n'
        'host = "local"\n'
        'contract_version = "1"\n'
        'data_scope = "local-only"\n'
        'health = "up"\n'
        "[[profile]]\n"
        'profile_id = "p1"\n'
        "revision = 1\n"
        'base_capabilities = ["cap.a"]\n'
        'discovery_collections = []\n'
        'provider_policy = "any"\n'
        "[[agent]]\n"
        'agent_id = "a1"\n'
        'runtime = "dsh"\n'
        'model_policy = "m"\n'
        'instructions_ref = "i.md"\n'
        'default_profile = "p1"\n'
        'memory_scope = "project"\n'
        "[policy]\n"
        'minimal_default = ["cap.a"]\n',
        encoding="utf-8",
    )

    rc = check_ids_main(
        [
            "--catalog",
            str(catalog),
            "--capabilities",
            str(capabilities),
            "--objects",
            str(objects),
        ]
    )
    report = json.loads(capsys.readouterr().out)
    assert rc == 0, report
    assert set(report["objects"]) >= {"missing_providers", "missing_profiles"}


def test_capability_card_reads_new_fields_from_the_same_table(tmp_path: Path):
    capabilities = tmp_path / "capabilities.toml"
    capabilities.write_text(
        "[[capability]]\n"
        'id = "cap.a"\n'
        'name = "do"\n'
        'when = "needed"\n'
        'inputs = ["path"]\n'
        'outputs = ["text"]\n'
        'provider = "tool:a"\n'
        'providers = ["tool:a", "tool:b"]\n'
        'cost = "low"\n'
        'evidence = "text"\n'
        'kind = "tool"\n'
        'side_effect = "write"\n'
        'deps = ["cap.b"]\n'
        'version_summary = "v9"\n',
        encoding="utf-8",
    )
    cards = load_capability_cards(capabilities)
    assert len(cards) == 1
    card = cards[0]
    assert card.capability_id == "cap.a"
    assert card.kind == "tool"
    assert card.side_effect == "write"
    assert card.deps == ("cap.b",)
    assert card.provider_ids == ("tool:a", "tool:b")
    assert card.version_summary == "v9"


def test_object_check_is_plain_data_and_reports_every_gap_class():
    from ingest.capability_objects import ObjectTable

    table = ObjectTable(
        providers=[_provider("tool:in-catalog", "cap.a", "up"), _provider("tool:ghost", "cap.a", "up")],
        profiles=[_profile(profile_id="p1", base=("cap.a",))],
        agents=[
            AgentDefinition(
                agent_id="a1",
                runtime="dsh",
                model_policy="m",
                instructions_ref="i.md",
                default_profile="missing-profile",
                memory_scope="project",
            )
        ],
        minimal_default=("cap.ghost",),
    )
    report = check_object_ids(
        catalog_ids={"tool:in-catalog"},
        capability_ids={"cap.a"},
        table=table,
    )
    assert report["missing_providers"] == ["tool:ghost"]
    assert report["missing_base_capabilities"] == []
    assert report["missing_profiles"] == ["missing-profile"]
    assert report["missing_minimal_default"] == ["cap.ghost"]
    assert report["duplicate_providers"] == []
