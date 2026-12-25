"""CU-28：能力对象补齐 + 9 套角色模板（analyst / ops 落地，designer 模板加回）。

判据 a–f：
a) 每个 catalog tool 都能找到 capability 对象（0 个 tool 没有对象）；
b) 9 套模板都能 bind，total > 0，且两两可见集不同；
c) analyst 调 tool:shell.run 必须 BINDING_NOT_CALLABLE；
d) ops 调 tool:shell.run 不被授权拒（真执行，只断言不是 NOT_AUTHORIZED）；
e) 9 套模板里没有 revision / agent / executor / target 任一字段；
f) 悬空 provider 恰好 2 条（repo.edit-tests、phone.ui.send），且不被任何 profile 的 callable 引用。
"""

from __future__ import annotations

import json
import tomllib
from pathlib import Path

import pytest

from app.main import build_gateway
from core.binding import BINDING_NOT_CALLABLE
from core.errors import NOT_AUTHORIZED
from ingest.capability_objects import build_directory, load_identity_templates, load_object_table

ROOT = Path(__file__).resolve().parent.parent
CAP_OBJECTS = ROOT / "data" / "capability_objects.toml"
TEMPLATES = ROOT / "data" / "identity_templates.toml"
CATALOG = ROOT / "data" / "catalog.jsonl"

TEMPLATE_TO_PROFILE = {
    "coder": "coding",
    "reviewer": "review",
    "researcher": "research",
    "designer": "designer",
    "writer": "writer",
    "crawler": "crawler",
    "hermes": "hermes",
    "analyst": "analyst",
    "ops": "ops",
}
FORBIDDEN_TEMPLATE_FIELDS = {"revision", "agent", "executor", "target"}
DANGLING_CAPABILITIES = {"repo.edit-tests", "phone.ui.send"}


@pytest.fixture(scope="module")
def temp_capabilities(tmp_path_factory) -> Path:
    """按对象表里的 Provider 生成最小能力表，测试不读仓库外的文件。"""

    raw = tomllib.loads(CAP_OBJECTS.read_text(encoding="utf-8"))
    by_capability: dict[str, list[str]] = {}
    for provider in raw.get("provider", []):
        by_capability.setdefault(provider["capability_id"], []).append(provider["provider_id"])
    write_caps = {"repo.write-csv", "repo.run-shell", "repo.edit-tests", "phone.ui.send"}
    lines: list[str] = []
    for capability_id, provider_ids in sorted(by_capability.items()):
        side_effect = "write" if capability_id in write_caps else "read"
        providers = ", ".join(f'"{item}"' for item in provider_ids)
        lines.extend(
            [
                "[[capability]]",
                f'id = "{capability_id}"',
                f'name = "{capability_id}"',
                f'when = "test capability {capability_id}"',
                'inputs = ["text"]',
                'outputs = ["text"]',
                f"providers = [{providers}]",
                'cost = "low"',
                'evidence = "test"',
                'kind = "tool"',
                f'side_effect = "{side_effect}"',
                "deps = []",
                'version_summary = "v1"',
                "",
            ]
        )
    target = tmp_path_factory.mktemp("caps") / "capabilities.toml"
    target.write_text("\n".join(lines), encoding="utf-8")
    return target


@pytest.fixture(scope="module")
def directory(temp_capabilities: Path):
    return build_directory(temp_capabilities, CAP_OBJECTS)


def _gateway(tmp_path_factory, temp_capabilities: Path, *, default_profile: str = ""):
    tag = default_profile.replace("@", "_") or "plain"
    tmp = tmp_path_factory.mktemp(f"a32_roles_{tag}")
    return build_gateway(
        catalog_path=CATALOG,
        gaps_path=tmp / "gaps.db",
        availability_path=None,
        skills_dir=None,
        encoder_mode="hashing",
        capability_objects_path=CAP_OBJECTS,
        capabilities_path=temp_capabilities,
        invocations_path=tmp / "invocations.db",
        default_profile=default_profile,
    )


def _catalog_tool_ids() -> list[str]:
    rows = [
        json.loads(line)
        for line in CATALOG.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    return [row["id"] for row in rows if row.get("kind") == "tool" and row.get("status") == "promoted"]


# a) 每个 catalog tool 都能找到 capability 对象（0 个 tool 没有对象）
def test_a_every_tool_has_a_capability_object(directory):
    tool_ids = _catalog_tool_ids()
    assert len(tool_ids) == 66, tool_ids  # 15 原有 tool + CU-29 的 27 + CU-32 的 24 个 MCP tool

    table = load_object_table(CAP_OBJECTS)
    providers_by_id = {provider.provider_id: provider for provider in table.providers}
    missing: list[str] = []
    for tool_id in tool_ids:
        provider = providers_by_id.get(tool_id)
        if provider is None:
            missing.append(tool_id)
            continue
        card = directory.card(provider.capability_id)
        if card is None or tool_id not in card.provider_ids:
            missing.append(tool_id)
    assert missing == [], f"没有 capability 对象的 tool: {missing}"


# b) 9 套模板都能 bind，total > 0；两两可见集不同
def test_b_nine_templates_bind_nonempty_and_have_distinct_visible_sets(directory, tmp_path_factory, temp_capabilities):
    table = load_object_table(CAP_OBJECTS)
    templates = load_identity_templates(TEMPLATES, table.profiles)
    assert len(templates) == 9
    assert {name: item["profile_id"] for name, item in templates.items()} == TEMPLATE_TO_PROFILE

    gateway = _gateway(tmp_path_factory, temp_capabilities)
    profiles = {profile.profile_id: profile for profile in table.profiles}
    visible: dict[str, frozenset[str]] = {}
    for name, template in templates.items():
        profile = profiles[template["profile_id"]]
        spec = f"{profile.profile_id}@{profile.revision}"
        outcome = gateway.list_visible(spec, limit=1000)
        assert outcome.failure is None, (name, outcome.failure)
        assert outcome.data is not None
        assert outcome.data["total"] > 0, name
        assert outcome.data["items"], name
        visible[name] = frozenset(item["id"] for item in outcome.data["items"])

    names = sorted(visible)
    for index, left in enumerate(names):
        for right in names[index + 1 :]:
            assert visible[left] != visible[right], f"{left} 与 {right} 可见集相同"


def _current_revision(profile_id: str) -> int:
    profiles = {profile.profile_id: profile for profile in load_object_table(CAP_OBJECTS).profiles}
    return profiles[profile_id].revision


# c) analyst 调 tool:shell.run -> NOT_AUTHORIZED / BINDING_NOT_CALLABLE
def test_c_analyst_cannot_call_shell(tmp_path_factory, temp_capabilities):
    gateway = _gateway(
        tmp_path_factory,
        temp_capabilities,
        default_profile=f"analyst@{_current_revision('analyst')}",
    )
    outcome = gateway.call("tool:shell.run", {"cmd": "echo hi"})
    assert not outcome.ok
    assert outcome.failure is not None
    assert outcome.failure.code == NOT_AUTHORIZED
    assert outcome.failure.detail["binding"] == BINDING_NOT_CALLABLE


# d) ops 调 tool:shell.run -> 不被授权拒（会真执行；断言不是 NOT_AUTHORIZED 即可）
def test_d_ops_can_call_shell(tmp_path_factory, temp_capabilities, tmp_path):
    gateway = _gateway(
        tmp_path_factory,
        temp_capabilities,
        default_profile=f"ops@{_current_revision('ops')}",
    )
    outcome = gateway.call(
        "tool:shell.run",
        {"cmd": "echo hi", "cwd": str(tmp_path), "timeout": 10},
    )
    if outcome.failure is not None:
        assert outcome.failure.code != NOT_AUTHORIZED, outcome.failure.to_dict()
    else:
        assert outcome.ok
        assert "hi" in (outcome.output or "")


# e) 9 套模板里没有 revision / agent / executor / target 任一字段
def test_e_templates_have_only_profile_id_and_note():
    raw = tomllib.loads(TEMPLATES.read_text(encoding="utf-8"))
    templates = raw.get("template") or {}
    assert len(templates) == 9
    assert set(templates) == set(TEMPLATE_TO_PROFILE)
    for name, template in templates.items():
        assert set(template) == {"profile_id", "note"}, name
        assert FORBIDDEN_TEMPLATE_FIELDS.isdisjoint(template), name
        assert template["profile_id"] in set(TEMPLATE_TO_PROFILE.values())
        assert template["note"].strip()


# f) 悬空 provider 恰好 2 条（repo.edit-tests、phone.ui.send），且不被任何 profile 的 callable 引用
def test_f_exactly_two_dangling_providers_are_not_callable_anywhere():
    catalog_ids = set()
    for line in CATALOG.read_text(encoding="utf-8").splitlines():
        if line.strip():
            row = json.loads(line)
            catalog_ids.add(row["id"])

    table = load_object_table(CAP_OBJECTS)
    dangling = [
        provider for provider in table.providers if provider.provider_id not in catalog_ids
    ]
    assert {provider.capability_id for provider in dangling} == DANGLING_CAPABILITIES
    assert len(dangling) == 2
    assert {provider.provider_id for provider in dangling} == {
        "skill:dsh-harness-tuning",
        "mcp:pocketnode-semantic",
    }

    for profile in table.profiles:
        referenced = set(profile.callable_capabilities) & DANGLING_CAPABILITIES
        assert referenced == set(), (profile.profile_id, referenced)
