"""CU-30：按角色给 8 个身份补 skill 能力，hermes 保持通配不变。

判据 a–f：
a) 每个非 hermes 身份 10–25 条 skill，全部写进 base / callable；
b) 任意两个身份的 skill 集合不完全相同；
c) 每条 skill id 都在 catalog 里且为 promoted，0 悬空；
d) 真调用：coder 调自己的 skill 成功，reviewer 调同一条被拒；
e) 每个身份原有的 tool 能力一条没少（MCP 挂载由 CU-32 按分数重排，不在本测试冻结）；
f) 所有 profile 的 digest 与 revision 一致；hermes 的 skill:* 通配保留。
"""

from __future__ import annotations

import json
import time
import tomllib
from pathlib import Path

import pytest

from app.main import build_gateway
from core.binding import BINDING_NOT_CALLABLE
from core.digest import digest_of
from core.errors import NOT_AUTHORIZED
from ingest.capability_objects import (
    build_directory,
    load_object_table,
)
from core.capability_objects import binding_from_profile
from tools.select_role_skills_cu31 import select_role_skills

ROOT = Path(__file__).resolve().parent.parent
CAP_OBJECTS = ROOT / "data" / "capability_objects.toml"
CATALOG = ROOT / "data" / "catalog.jsonl"
ROLE_SKILLS = ROOT / "tools" / "role_skills_cu31.json"
KEYWORDS = ROOT / "tools" / "role_skill_keywords_cu31.json"

ROLE_TO_PROFILE = {
    "coder": "coding",
    "reviewer": "review",
    "designer": "designer",
    "writer": "writer",
    "researcher": "research",
    "crawler": "crawler",
    "analyst": "analyst",
    "ops": "ops",
}

# 改前（main a22c17e）每个 profile 的 tool / mcp / art 能力快照。
BASELINE_CAPS = {
    "coding": (
        [
            "repo.read-file",
            "repo.write-csv",
            "repo.run-shell",
            "mcp.context7",
            "mcp.chrome-devtools",
            "mcp.codebase-memory",
            "mcp.ruflo",
        ],
        [
            "repo.read-file",
            "repo.write-csv",
            "repo.run-shell",
            "mcp.context7",
            "mcp.chrome-devtools",
            "mcp.codebase-memory",
            "mcp.ruflo",
        ],
    ),
    "review": (
        [
            "repo.read-file",
            "repo.write-csv",
            "repo.run-shell",
            "web.fetch-page",
            "mcp.context7",
            "mcp.chrome-devtools",
            "mcp.codebase-memory",
            "mcp.oscal",
        ],
        [
            "repo.read-file",
            "web.fetch-page",
            "mcp.context7",
            "mcp.chrome-devtools",
            "mcp.codebase-memory",
            "mcp.oscal",
        ],
    ),
    "designer": (
        ["art.pixel-render", "art.ui-mock", "mcp.context7", "mcp.chrome-devtools", "mcp.autoclip"],
        ["art.pixel-render", "art.ui-mock", "mcp.context7", "mcp.chrome-devtools", "mcp.autoclip"],
    ),
    "research": (
        ["web.fetch-page", "repo.read-file", "mcp.context7", "mcp.chrome-devtools", "mcp.codebase-memory"],
        ["web.fetch-page", "repo.read-file", "mcp.context7", "mcp.chrome-devtools", "mcp.codebase-memory"],
    ),
    "crawler": (
        ["web.fetch-page", "repo.write-csv", "mcp.context7", "mcp.chrome-devtools", "mcp.ruflo"],
        ["web.fetch-page", "repo.write-csv", "mcp.context7", "mcp.chrome-devtools", "mcp.ruflo"],
    ),
    "writer": (
        ["repo.read-file", "mcp.context7", "mcp.autoclip"],
        ["repo.read-file", "mcp.context7", "mcp.autoclip"],
    ),
    "analyst": (
        [
            "repo.read-file",
            "repo.write-csv",
            "web.fetch-page",
            "doc.xlsx-read",
            "doc.pdf-text",
            "doc.pdf-tables",
            "doc.pdf-split",
            "doc.image-ocr",
            "mcp.context7",
            "mcp.codebase-memory",
            "mcp.oscal",
        ],
        [
            "repo.read-file",
            "repo.write-csv",
            "web.fetch-page",
            "doc.xlsx-read",
            "doc.pdf-text",
            "doc.pdf-tables",
            "doc.pdf-split",
            "doc.image-ocr",
            "mcp.context7",
            "mcp.codebase-memory",
            "mcp.oscal",
        ],
    ),
    "ops": (
        [
            "repo.read-file",
            "repo.write-csv",
            "repo.run-shell",
            "repo.git-diff",
            "mcp.chrome-devtools",
            "mcp.codebase-memory",
            "mcp.oscal",
            "mcp.ruflo",
        ],
        [
            "repo.read-file",
            "repo.write-csv",
            "repo.run-shell",
            "repo.git-diff",
            "mcp.chrome-devtools",
            "mcp.codebase-memory",
            "mcp.oscal",
            "mcp.ruflo",
        ],
    ),
    "hermes": (
        ["skill:*", "mcp.context7", "mcp.ruflo"],
        ["skill:*", "repo.read-file", "mcp.context7", "mcp.ruflo"],
    ),
}


@pytest.fixture(scope="module")
def catalog_rows() -> dict[str, dict]:
    rows = [
        json.loads(line)
        for line in CATALOG.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    return {row["id"]: row for row in rows}


@pytest.fixture(scope="module")
def selection() -> dict[str, list[dict]]:
    return json.loads(ROLE_SKILLS.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def profiles():
    table = load_object_table(CAP_OBJECTS)
    return {profile.profile_id: profile for profile in table.profiles}


def _selected_ids(selection: dict[str, list[dict]], role: str) -> list[str]:
    return [item["id"] for item in selection[role]]


@pytest.fixture(scope="module")
def temp_capabilities(tmp_path_factory) -> Path:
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
    target = tmp_path_factory.mktemp("caps_cu30") / "capabilities.toml"
    target.write_text("\n".join(lines), encoding="utf-8")
    return target


def _gateway(tmp_path_factory, temp_capabilities: Path, *, default_profile: str):
    tmp = tmp_path_factory.mktemp("cu30_" + default_profile.replace("@", "_"))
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


# a) 每个非 hermes 身份 10–25 条 skill，且全部进入 base / callable
def test_a_each_identity_gets_10_to_25_skills_in_base_and_callable(selection, profiles):
    assert set(selection) == set(ROLE_TO_PROFILE)
    assert "hermes" not in selection
    for role, profile_id in ROLE_TO_PROFILE.items():
        ids = _selected_ids(selection, role)
        assert 10 <= len(ids) <= 25, (role, len(ids))
        assert len(ids) == len(set(ids)), f"{role} 列表有重复 id"
        profile = profiles[profile_id]
        skill_base = {cap for cap in profile.base_capabilities if cap.startswith("skill:")}
        skill_callable = {cap for cap in profile.callable_capabilities if cap.startswith("skill:")}
        assert skill_base == set(ids), (role, skill_base ^ set(ids))
        assert skill_callable == set(ids), (role, skill_callable ^ set(ids))
        assert len(profile.base_capabilities) == len(set(profile.base_capabilities)), profile_id
        assert len(profile.callable_capabilities) == len(set(profile.callable_capabilities)), profile_id

    hermes = profiles["hermes"]
    assert "skill:*" in hermes.base_capabilities
    assert "skill:*" in hermes.callable_capabilities
    assert not any(
        cap.startswith("skill:") and cap != "skill:*"
        for cap in (*hermes.base_capabilities, *hermes.callable_capabilities)
    )


# b) 任意两个身份的 skill 集合不完全相同
def test_b_pairwise_skill_sets_are_distinct(selection, profiles):
    role_sets = {
        role: frozenset(_selected_ids(selection, role)) for role in ROLE_TO_PROFILE
    }
    role_sets["hermes"] = frozenset(
        cap for cap in profiles["hermes"].base_capabilities if cap.startswith("skill:")
    )
    roles = sorted(role_sets)
    for index, left in enumerate(roles):
        for right in roles[index + 1 :]:
            assert role_sets[left] != role_sets[right], (
                f"{left} 与 {right} 的 skill 集合相同: {sorted(role_sets[left])}"
            )
    assert len(set(role_sets.values())) == len(roles) == 9


# c) 每条 skill id 都在 catalog 里且为 promoted；0 悬空
def test_c_every_selected_skill_is_promoted_in_catalog(selection, catalog_rows):
    assert len(selection) == 8
    for role in ROLE_TO_PROFILE:
        for item in selection[role]:
            ident = item["id"]
            row = catalog_rows.get(ident)
            assert row is not None, f"{role}: 悬空 skill {ident}"
            assert row["kind"] == "skill", (ident, row["kind"])
            assert row["status"] == "promoted", (ident, row["status"])
            assert isinstance(item["score"], (int, float)) and not isinstance(item["score"], bool) and item["score"] > 0, (ident, item)


# d) 真调用：coder 调自己的 skill 成功；reviewer 调同一条被拒
def test_d_coder_can_call_own_skill_and_reviewer_is_rejected(
    selection, profiles, tmp_path_factory, temp_capabilities
):
    target = next(
        ident for ident in _selected_ids(selection, "coder")
        if ident not in set(_selected_ids(selection, "reviewer"))
    )
    assert target in _selected_ids(selection, "coder")
    assert target not in _selected_ids(selection, "reviewer")
    coder = profiles["coding"]
    reviewer = profiles["review"]
    gateway = _gateway(
        tmp_path_factory,
        temp_capabilities,
        default_profile=f"coding@{coder.revision}",
    )
    called = gateway.call(target)
    assert called.ok, called.failure.to_dict() if called.failure else "skill call failed"
    assert called.output

    review_gateway = _gateway(
        tmp_path_factory,
        temp_capabilities,
        default_profile=f"review@{reviewer.revision}",
    )
    denied = review_gateway.call(target)
    assert not denied.ok
    assert denied.failure is not None
    assert denied.failure.code == NOT_AUTHORIZED
    assert denied.failure.detail["binding"] == BINDING_NOT_CALLABLE


# e) 每个身份原有的 tool 能力一条没少（MCP 挂载由 CU-32 按分数重排）
def test_e_existing_tool_and_mcp_capabilities_are_preserved(profiles):
    assert set(profiles) == set(BASELINE_CAPS)
    for profile_id, (base, callable_) in BASELINE_CAPS.items():
        profile = profiles[profile_id]
        expected_base = {
            cap for cap in base if not cap.startswith(("mcp.", "skill:"))
        }
        expected_callable = {
            cap for cap in callable_ if not cap.startswith(("mcp.", "skill:"))
        }
        actual_base_non_skill_non_mcp = {
            cap
            for cap in profile.base_capabilities
            if not cap.startswith("skill:") and not cap.startswith("mcp.")
        }
        actual_callable_non_skill_non_mcp = {
            cap
            for cap in profile.callable_capabilities
            if not cap.startswith("skill:") and not cap.startswith("mcp.")
        }
        assert actual_base_non_skill_non_mcp == expected_base, profile_id
        assert actual_callable_non_skill_non_mcp == expected_callable, profile_id


# f) digest 与 revision 一致，validate_binding 全过；hermes 保持原样
def test_f_digest_and_revision_are_consistent_and_validate_binding(
    profiles, tmp_path_factory, temp_capabilities
):
    expected_revisions = {
        "coding": 6,
        "review": 6,
        "designer": 5,
        "research": 5,
        "crawler": 5,
        "writer": 5,
        "analyst": 5,
        "ops": 5,
        "hermes": 3,
    }
    directory = build_directory(temp_capabilities, CAP_OBJECTS)
    assert set(profiles) == set(expected_revisions)
    for profile_id, profile in profiles.items():
        assert profile.revision == expected_revisions[profile_id], profile_id
        assert profile.digest == digest_of(profile.payload(include_digest=False)), profile_id
        binding = binding_from_profile(
            directory,
            f"{profile.profile_id}@{profile.revision}",
            catalog_digest="",
        )
        directory.validate_binding(binding, now=time.time())

    hermes = profiles["hermes"]
    assert "skill:*" in hermes.base_capabilities
    assert "skill:*" in hermes.callable_capabilities
    assert hermes.digest == digest_of(hermes.payload(include_digest=False))


# 附录：角色选表可由关键词映射确定性复算，输出与已提交 JSON 一致。
def test_selection_is_deterministic_and_recomputable():
    keywords = json.loads(KEYWORDS.read_text(encoding="utf-8"))
    rows = [
        json.loads(line)
        for line in CATALOG.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    skills = [
        row
        for row in rows
        if row.get("kind") == "skill" and row.get("status") == "promoted"
    ]
    recomputed = select_role_skills(keywords, skills)
    expected = json.loads(ROLE_SKILLS.read_text(encoding="utf-8"))
    assert recomputed == expected
