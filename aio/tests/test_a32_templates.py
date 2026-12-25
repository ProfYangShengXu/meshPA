from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

from app.main import build_gateway
from core.binding import BINDING_NOT_CALLABLE, BINDING_PROFILE_STALE, BindingError
from core.capability_objects import binding_from_profile
from core.digest import digest_of
from core.models import Entry
from ingest.capability_objects import (
    ObjectTableError,
    build_directory,
    load_identity_templates,
    load_object_table,
)

ROOT = Path(__file__).resolve().parent.parent
CAP_OBJECTS = ROOT / "data" / "capability_objects.toml"
TEMPLATES = ROOT / "data" / "identity_templates.toml"
CATALOG = ROOT / "data" / "catalog.jsonl"
REQUIRED_TEMPLATES = {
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
REQUIRED_NAMES = set(REQUIRED_TEMPLATES)
REQUIRED_PROFILE_IDS = set(REQUIRED_TEMPLATES.values())


@pytest.fixture(scope="module")
def temp_capabilities(tmp_path_factory) -> Path:
    """按本仓库对象表里的 Provider 生成最小能力表，测试不读仓库外的文件。"""

    raw = tomllib.loads(CAP_OBJECTS.read_text(encoding="utf-8"))
    by_capability: dict[str, list[str]] = {}
    for provider in raw.get("provider", []):
        by_capability.setdefault(provider["capability_id"], []).append(provider["provider_id"])
    lines: list[str] = []
    for capability_id, provider_ids in sorted(by_capability.items()):
        side_effect = "write" if capability_id in {
            "repo.write-csv",
            "repo.run-shell",
            "repo.edit-tests",
            "phone.ui.send",
        } else "read"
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


@pytest.fixture(scope="module")
def gateway(tmp_path_factory, temp_capabilities: Path):
    tmp = tmp_path_factory.mktemp("a32")
    return build_gateway(
        catalog_path=CATALOG,
        gaps_path=tmp / "gaps.db",
        availability_path=None,
        skills_dir=None,
        encoder_mode="hashing",
        capability_objects_path=CAP_OBJECTS,
        capabilities_path=temp_capabilities,
        invocations_path=tmp / "invocations.db",
    )


def _spec(profile) -> str:
    return f"{profile.profile_id}@{profile.revision}"


def test_a_every_profile_binds_and_lists_nonempty(directory, gateway):
    profiles = list(directory.profiles())
    assert profiles
    by_id = {profile.profile_id: profile for profile in profiles}
    assert REQUIRED_PROFILE_IDS <= set(by_id)

    for profile in profiles:
        binding = binding_from_profile(directory, _spec(profile))
        assert binding.profile_id == profile.profile_id
        assert binding.profile_revision == profile.revision
        outcome = gateway.list_visible(_spec(profile), limit=1)
        assert outcome.failure is None, (profile.profile_id, outcome.failure)
        assert outcome.data["total"] > 0, profile.profile_id
        assert outcome.data["items"], profile.profile_id


def test_b_any_two_profiles_have_distinct_visible_sets(directory, gateway):
    profiles = list(directory.profiles())
    visible: dict[str, frozenset[str]] = {}
    for profile in profiles:
        outcome = gateway.list_visible(_spec(profile), limit=1000)
        assert outcome.failure is None, (profile.profile_id, outcome.failure)
        visible[profile.profile_id] = frozenset(item["id"] for item in outcome.data["items"])

    ids = sorted(visible)
    for index, left in enumerate(ids):
        for right in ids[index + 1 :]:
            assert visible[left] != visible[right], f"{left} 与 {right} 可见集相同"


def test_c_review_cannot_call_shell_but_coding_can(directory):
    by_id = {profile.profile_id: profile for profile in directory.profiles()}
    shell = Entry(
        id="tool:shell.run",
        kind="tool",
        name="shell.run",
        group="shell",
        exec_ref={"provider": "local"},
        availability="ready",
    )

    review_binding = binding_from_profile(directory, _spec(by_id["review"]))
    with pytest.raises(BindingError) as excinfo:
        review_binding.authorize_call(shell, {}, now=1.0, catalog_digest="")
    assert excinfo.value.code == BINDING_NOT_CALLABLE

    coding_binding = binding_from_profile(directory, _spec(by_id["coding"]))
    coding_binding.authorize_call(shell, {}, now=1.0, catalog_digest="")


def test_d_stale_profile_revision_is_rejected(directory):
    by_id = {profile.profile_id: profile for profile in directory.profiles()}
    stale_checked = 0
    for profile in by_id.values():
        if profile.revision <= 1:
            continue
        stale_checked += 1
        with pytest.raises(BindingError) as excinfo:
            binding_from_profile(directory, f"{profile.profile_id}@{profile.revision - 1}")
        assert excinfo.value.code == BINDING_PROFILE_STALE
    assert stale_checked >= 1
    # 明确覆盖被要求升版的 review（CU-32 重排后 rev5 已过期）和 coding。
    assert by_id["coding"].revision == 6
    assert by_id["review"].revision == 6
    with pytest.raises(BindingError) as excinfo:
        binding_from_profile(directory, "review@5")
    assert excinfo.value.code == BINDING_PROFILE_STALE


def test_e_templates_and_profiles_have_complete_fields():
    table = load_object_table(CAP_OBJECTS)
    profiles = {profile.profile_id: profile for profile in table.profiles}
    assert REQUIRED_PROFILE_IDS <= set(profiles)

    templates = load_identity_templates(TEMPLATES, profiles)
    assert set(templates) == REQUIRED_NAMES
    assert {name: item["profile_id"] for name, item in templates.items()} == REQUIRED_TEMPLATES

    raw = tomllib.loads(CAP_OBJECTS.read_text(encoding="utf-8"))
    raw_profiles = {item["profile_id"]: item for item in raw["profile"]}
    for name in sorted(REQUIRED_NAMES):
        template = templates[name]
        assert set(template) == {"profile_id", "note"}
        assert template["note"]
        # 模板名是角色名，不要求等于 profile_id；只要求 profile_id 在 profiles 里。
        assert template["profile_id"] in profiles
        profile_id = template["profile_id"]
        profile = profiles[profile_id]
        assert profile.revision >= 1
        assert profile.base_capabilities
        assert profile.callable_capabilities
        assert profile.digest
        raw_profile = raw_profiles[profile_id]
        for field in (
            "profile_id",
            "revision",
            "purpose",
            "base_capabilities",
            "callable_capabilities",
            "digest",
        ):
            assert raw_profile.get(field), (profile_id, field)
        assert raw_profile["digest"] == digest_of(profile.payload(include_digest=False))


def test_f_templates_never_pin_revision_and_use_current_revision(tmp_path, directory):
    raw = tomllib.loads(TEMPLATES.read_text(encoding="utf-8"))
    templates = raw["template"]
    assert set(templates) == REQUIRED_NAMES
    for name, template in templates.items():
        assert "revision" not in template, name
        assert set(template) <= {"profile_id", "note"}, name

    # 加载器也拒绝在模板里写 revision（防止有人为了“省事”把版本焊死）。
    bad = tmp_path / "bad_templates.toml"
    bad.write_text(
        '[template.coding]\nprofile_id = "coding"\nnote = "x"\nrevision = 2\n',
        encoding="utf-8",
    )
    with pytest.raises(ObjectTableError):
        load_identity_templates(bad)

    # profile_id 必须在 profiles 里；模板名可以不同于 profile_id。
    by_id = {profile.profile_id: profile for profile in directory.profiles()}
    ghost = tmp_path / "ghost_templates.toml"
    ghost.write_text(
        '[template.ghost_role]\nprofile_id = "ghost-profile"\nnote = "x"\n',
        encoding="utf-8",
    )
    with pytest.raises(ObjectTableError):
        load_identity_templates(ghost, by_id)
    loaded = load_identity_templates(TEMPLATES, by_id)
    assert loaded["coder"]["profile_id"] == "coding"

    for name, template in templates.items():
        profile = by_id[template["profile_id"]]
        binding = binding_from_profile(directory, f"{profile.profile_id}@{profile.revision}")
        assert binding.profile_id == profile.profile_id
        assert binding.profile_revision == profile.revision
