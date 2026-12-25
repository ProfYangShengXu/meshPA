"""CU-31 判据 a–f：拉正文、星标转正、撞名报告、按星重挑与真调用。

a) 拉到的 skill 目录数 = fetch_state 里 ok 的数；每个目录有 SKILL.md；catalog 新条目 root 指向 skills-reserve
b) catalog 里 skill 条目全部有 stars（本地 297 promoted → 100/local；拉来的 → 真星/registry）；0 缺失
c) 撞名跳过的情况在报告里（不加后缀、不覆盖原 300 条）
d) 每身份 15–25 条；无负向词命中（抽查 reviewer 不含 course/poster，designer 不含 experiment）
e) 一个 skill 至多出现在 2 个身份
f) 真调用：从拉来的某条（skills-reserve）call 回正文；从 reviewer 列表外挑一条用 reviewer 调 → 被拒
"""

from __future__ import annotations

import json
import re
import time
import tomllib
from pathlib import Path

import pytest

from app.main import build_gateway
from core.binding import BINDING_NOT_CALLABLE
from core.errors import NOT_AUTHORIZED
from ingest.publish import catalog_digest, load_catalog_snapshot, load_index
from tools.select_role_skills_cu31 import _count, select_role_skills

ROOT = Path(__file__).resolve().parent.parent
CATALOG = ROOT / "data" / "catalog.jsonl"
RESERVE_INDEX = ROOT / "data" / "reserve" / "index.jsonl"
FETCH_STATE = ROOT / "data" / "reserve" / "fetch_state_cu31.json"
REPORT = ROOT / "data" / "reserve" / "promote_report_cu31.json"
CAP_OBJECTS = ROOT / "data" / "capability_objects.toml"
ROLE_SKILLS = ROOT / "tools" / "role_skills_cu31.json"
KEYWORDS = ROOT / "tools" / "role_skill_keywords_cu31.json"
SKILLS_RESERVE_ROOT = r"C:\Users\45140\AppData\Local\hermes\skills-reserve"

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


def _catalog_rows() -> list[dict]:
    return [
        json.loads(line)
        for line in CATALOG.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _skills(rows: list[dict] | None = None) -> list[dict]:
    rows = rows if rows is not None else _catalog_rows()
    return [row for row in rows if row.get("kind") == "skill"]


def _fs_path(win_root: str) -> Path:
    direct = Path(win_root)
    if direct.exists():
        return direct
    match = re.match(r"^([A-Za-z]):[/\\](.*)$", win_root)
    if match:
        alt = Path("/mnt") / match.group(1).lower() / match.group(2)
        if alt.exists():
            return alt
    return direct


def _reserve_index_by_slug() -> dict[str, dict]:
    out: dict[str, dict] = {}
    for line in RESERVE_INDEX.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        ident = str(row.get("id", ""))
        if ident.startswith("skill."):
            out[ident[len("skill.") :]] = row
    return out


@pytest.fixture(scope="module")
def catalog_rows() -> list[dict]:
    return _catalog_rows()


@pytest.fixture(scope="module")
def selection() -> dict[str, list[dict]]:
    return json.loads(ROLE_SKILLS.read_text(encoding="utf-8"))


# a) 拉到的 skill 目录数 = fetch_state ok 数；每个目录有 SKILL.md；新条目 root 指到 skills-reserve
def test_a_fetched_dirs_match_state_and_catalog_points_to_reserve_root(catalog_rows):
    state = json.loads(FETCH_STATE.read_text(encoding="utf-8"))
    items = state["items"]
    ok_items = {slug: item for slug, item in items.items() if item.get("status") == "ok"}
    assert state["total"] == len(items) == 225
    assert state["ok"] == len(ok_items) > 0
    assert state["failed"] == sum(1 for item in items.values() if item.get("status") != "ok")
    assert ok_items

    root = _fs_path(SKILLS_RESERVE_ROOT)
    assert root.is_dir(), root
    skill_dirs = [path for path in root.iterdir() if path.is_dir()]
    assert len(skill_dirs) == len(ok_items)
    for slug in ok_items:
        skill_md = root / slug / "SKILL.md"
        assert skill_md.is_file(), skill_md
        assert skill_md.stat().st_size > 0, skill_md

    registry_rows = [
        row for row in _skills(catalog_rows) if row.get("stars_source") == "registry"
    ]
    assert registry_rows
    for row in registry_rows:
        ref = row["exec_ref"]
        assert ref["adapter"] == "skill_dir"
        assert ref["root"] == SKILLS_RESERVE_ROOT
        assert ref["dir"] in ok_items
        assert (root / ref["dir"] / "SKILL.md").is_file()

    # 失败项必须写清 reason（404 / 网络 / 非 blob 链接），不猜、不落空目录。
    for item in items.values():
        if item.get("status") != "ok":
            assert item.get("reason"), item


# b) catalog 里 skill 条目全部有 stars；本地 297 promoted → 100/local；拉来的 → 真星/registry；0 缺失
def test_b_all_skills_have_stars_and_sources(catalog_rows):
    skills = _skills(catalog_rows)
    assert all(isinstance(row.get("stars"), int) and row["stars"] >= 0 for row in skills)
    assert all(row.get("stars_source") in {"local", "registry"} for row in skills)

    local_promoted = [
        row for row in skills
        if row.get("stars_source") == "local" and row.get("status") == "promoted"
    ]
    assert len(local_promoted) == 297
    assert all(row["stars"] == 100 for row in local_promoted)
    # 本地原有 300 条（含 3 条 dropped）也都是 100/local。
    local_all = [row for row in skills if row.get("stars_source") == "local"]
    assert len(local_all) == 300
    assert all(row["stars"] == 100 for row in local_all)

    registry = [row for row in skills if row.get("stars_source") == "registry"]
    assert len(registry) == 70
    reserve = _reserve_index_by_slug()
    for row in registry:
        assert row["status"] == "promoted"
        slug = row["exec_ref"]["dir"]
        assert row["stars"] == reserve[slug]["stars"]
    assert all(row["stars"] != 100 for row in registry)


# c) 撞名跳过在报告里（不加后缀、不覆盖原 300 条）
def test_c_name_conflicts_are_reported_and_originals_not_overwritten(catalog_rows):
    report = json.loads(REPORT.read_text(encoding="utf-8"))
    conflict_names = {item["name"] for item in report["skipped_conflicts"]}
    assert {"docx", "pdf", "hypothesis-generation"}.issubset(conflict_names)
    assert "tmux" in conflict_names  # 本批内两条都叫 tmux，后到的跳过
    assert report["promoted_count"] == 70
    assert len(report["promoted_ids"]) == 70

    skills = _skills(catalog_rows)
    names = [row["name"] for row in skills]
    assert len(names) == len(set(names)), "catalog 出现重复 skill name"
    # 原 300 条都在，且同名的三条保持本地条目（没被 registry 覆盖，也没加后缀）。
    local_all = [row for row in skills if row.get("stars_source") == "local"]
    assert len(local_all) == 300
    for name in ("docx", "pdf", "hypothesis-generation"):
        matches = [row for row in skills if row["name"] == name]
        assert len(matches) == 1, (name, matches)
        assert matches[0]["id"] == f"skill:{name}"
        assert matches[0]["stars_source"] == "local"
        assert matches[0]["exec_ref"]["root"] != SKILLS_RESERVE_ROOT
        assert not any(row["name"] == f"{name}-2" for row in skills)
    assert report["catalog_skill_total"] == len(skills) == 370
    assert report["catalog_skill_promoted"] == 367


# d) 每身份 15–25 条；无负向词命中（抽查 reviewer / designer）
def test_d_each_role_has_15_to_25_and_no_negative_hits(catalog_rows, selection):
    by_id = {row["id"]: row for row in catalog_rows}
    keywords = json.loads(KEYWORDS.read_text(encoding="utf-8"))
    negatives = keywords["negative_keywords"]
    assert set(selection) == set(ROLE_TO_PROFILE)
    assert "hermes" not in selection
    for role in ROLE_TO_PROFILE:
        items = selection[role]
        assert 15 <= len(items) <= 25, (role, len(items))
        assert len(items) == len({item["id"] for item in items})
        for item in items:
            row = by_id[item["id"]]
            text = " ".join(
                [
                    str(row.get("name", "")),
                    str(row.get("use_when", "")),
                    str(row.get("description", "")),
                ]
            ).lower()
            hits = [word for word in negatives[role] if _count(text, word)]
            assert hits == [], (role, item["id"], hits)

    reviewer_text = " ".join(
        " ".join(
            [
                str(by_id[item["id"]].get("name", "")),
                str(by_id[item["id"]].get("use_when", "")),
                str(by_id[item["id"]].get("description", "")),
            ]
        ).lower()
        for item in selection["reviewer"]
    )
    assert "course" not in reviewer_text and "poster" not in reviewer_text
    designer_text = " ".join(
        " ".join(
            [
                str(by_id[item["id"]].get("name", "")),
                str(by_id[item["id"]].get("use_when", "")),
                str(by_id[item["id"]].get("description", "")),
            ]
        ).lower()
        for item in selection["designer"]
    )
    assert "experiment" not in designer_text

    # 结果可由关键词 + stars 确定性复算。
    skills = [
        row
        for row in _skills(catalog_rows)
        if row.get("status") == "promoted"
    ]
    assert select_role_skills(keywords, skills) == selection


# e) 一个 skill 至多出现在 2 个身份
def test_e_skill_used_by_at_most_two_roles(selection):
    counts: dict[str, int] = {}
    for items in selection.values():
        for item in items:
            counts[item["id"]] = counts.get(item["id"], 0) + 1
    assert counts
    assert max(counts.values()) <= 2, [pair for pair in counts.items() if pair[1] > 2]


# f) 真调用：catalog 拉来的 skill 能 call 回正文；reviewer 调列表外一条被拒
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
    target = tmp_path_factory.mktemp("caps_cu31") / "capabilities.toml"
    target.write_text("\n".join(lines), encoding="utf-8")
    return target


def _gateway(tmp_path_factory, temp_capabilities: Path, *, default_profile: str):
    tmp = tmp_path_factory.mktemp("cu31_" + default_profile.replace("@", "_"))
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


def test_f_call_pulled_skill_and_reviewer_denies_out_of_list(
    catalog_rows, selection, temp_capabilities, tmp_path_factory
):
    by_id = {row["id"]: row for row in catalog_rows}
    reviewer_ids = {item["id"] for item in selection["reviewer"]}
    target = next(
        item["id"]
        for item in selection["coder"]
        if item["id"] not in reviewer_ids
        and by_id[item["id"]].get("stars_source") == "registry"
    )
    assert target not in reviewer_ids
    row = by_id[target]
    assert row["exec_ref"]["root"] == SKILLS_RESERVE_ROOT
    skill_md = _fs_path(SKILLS_RESERVE_ROOT) / row["exec_ref"]["dir"] / "SKILL.md"
    disk_text = skill_md.read_text(encoding="utf-8")

    directory = tomllib.loads(CAP_OBJECTS.read_text(encoding="utf-8"))
    revisions = {
        profile["profile_id"]: profile["revision"]
        for profile in directory["profile"]
    }
    coder_gateway = _gateway(
        tmp_path_factory,
        temp_capabilities,
        default_profile=f"coding@{revisions['coding']}",
    )
    called = coder_gateway.call(target, {"file_path": ""})
    assert called.ok, called.failure.to_dict() if called.failure else "skill call failed"
    assert called.output[:200] == disk_text[:200]

    review_gateway = _gateway(
        tmp_path_factory,
        temp_capabilities,
        default_profile=f"review@{revisions['review']}",
    )
    denied = review_gateway.call(target)
    assert not denied.ok
    assert denied.failure is not None
    assert denied.failure.code == NOT_AUTHORIZED
    assert denied.failure.detail["binding"] == BINDING_NOT_CALLABLE


# 额外护栏：fetch_state 每 50 条有 checkpoint；data/skills/index 快照/digest 一致。
def test_fetch_state_has_checkpoints_and_publish_index_is_consistent():
    state = json.loads(FETCH_STATE.read_text(encoding="utf-8"))
    assert state["rate_limit_rps"] == 5.0
    checkpoints = state["checkpoints"]
    non_final = [item for item in checkpoints if not item.get("final")]
    assert {50, 100, 150, 200}.issubset({item["processed"] for item in non_final})
    assert checkpoints[-1].get("final") is True
    assert checkpoints[-1]["processed"] == 225

    index = load_index(ROOT / "data" / "skills")
    assert index is not None
    assert index["catalog_digest"] == catalog_digest(index["entries"])
    snapshot = load_catalog_snapshot(ROOT / "data" / "skills", index["catalog_digest"])
    assert snapshot is not None
    assert snapshot["catalog_digest"] == index["catalog_digest"]

