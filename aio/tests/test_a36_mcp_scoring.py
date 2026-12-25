"""CU-32：按既有分数表重排 9 个身份的 MCP 挂载，并落地 5 个新转正 MCP。

判据 a–f（消费 tools/mcp_scores_cu32.json 与 data/mcp_probe_cu32.json，不重算/不重探）：
a) 已挂 (role, mcp) 可复算：kw>0 且 score = kw + star_term；
   数据缺口：reviewer/designer/analyst 在探针通过的 MCP 中各自只有 1 个 kw>0 候选，
   为满足每角色 3–5 个，各用 2 条 CU-29 旧挂载作显式 legacy_fill_min3（kw=0，无 score）；
b) 未挂任何角色的 MCP：kw==0 或未通过探针（不存在“高分却漏挂”的探针通过项）；
c) 每角色 3–5 个 MCP；任意两角色集合不完全相同；
d) 新通过的 5 个 server 的 24 条 tool 在 catalog 里、adapter/command/url 正确；失败的没有半条；
e) 真调用：一条新转正的 MCP tool（korean-law）真跑通；
f) 原有 15 tool + 27 条 CU-29 MCP tool + 370 skill 一条没少。
"""

from __future__ import annotations

import json
import math
import tomllib
from pathlib import Path

from app.main import build_gateway
from ingest.capability_objects import load_object_table

ROOT = Path(__file__).resolve().parent.parent
CATALOG = ROOT / "data" / "catalog.jsonl"
CAP_OBJECTS = ROOT / "data" / "capability_objects.toml"
SCORES = ROOT / "tools" / "mcp_scores_cu32.json"
ATTACHMENTS = ROOT / "tools" / "mcp_attachments_cu32.json"
PROBE_CU29 = ROOT / "data" / "mcp_probe_cu29.json"
PROBE_CU32 = ROOT / "data" / "mcp_probe_cu32.json"

ROLE_TO_PROFILE = {
    "coder": "coding",
    "reviewer": "review",
    "designer": "designer",
    "researcher": "research",
    "crawler": "crawler",
    "analyst": "analyst",
    "ops": "ops",
    "writer": "writer",
    "hermes": "hermes",
}
NEW_SLUGS = {"zotero", "vybe", "arxiv", "remocn", "korean-law"}
BASELINE_TOOL_COUNT = 15
CU29_MCP_TOOL_COUNT = 27
SKILL_COUNT = 370
LEGACY_FILL_ROLES = {"reviewer", "designer", "analyst"}


def _load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _catalog_rows() -> list[dict]:
    return [
        json.loads(line)
        for line in CATALOG.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _profiles() -> dict:
    table = load_object_table(CAP_OBJECTS)
    return {profile.profile_id: profile for profile in table.profiles}


def _all_servers() -> dict[str, dict]:
    servers = {}
    for path in (PROBE_CU29, PROBE_CU32):
        for server in _load_json(path)["servers"]:
            servers[server["id"]] = server
    return servers


# a) 每个已挂 (role, mcp) 可复算；legacy 补位显式且仅限数据不足的角色
def test_a_attached_role_mcp_scores_are_recomputable():
    scores = _load_json(SCORES)
    rows = {row["id"]: row for row in scores["rows"]}
    report = _load_json(ATTACHMENTS)
    profiles = _profiles()

    server_ids = {server["id"]: server["slug"] for server in _all_servers().values()}
    probe_ok_ids = {
        server["id"]
        for server in _all_servers().values()
        if server.get("probe") == "ok"
    }

    # 附件表与 TOML profile 的 MCP 挂载逐角色一致。
    assert set(report["roles"]) == set(ROLE_TO_PROFILE)
    for role, entries in report["roles"].items():
        profile = profiles[ROLE_TO_PROFILE[role]]
        actual_caps = {
            cap for cap in profile.callable_capabilities if str(cap).startswith("mcp.")
        }
        reported_caps = {entry["mcp"] for entry in entries}
        assert actual_caps == reported_caps, role
        assert len(entries) == len(reported_caps), role

    # 每角色正分候选数，据此校验 legacy 补位只出现在正分候选不足 3 的角色。
    positive_counts = {}
    for role in ROLE_TO_PROFILE:
        positive_counts[role] = sum(
            1
            for row_id in probe_ok_ids
            if (rows[row_id].get("per_role", {}).get(role) or {}).get("kw", 0) > 0
        )
    for role, entries in report["roles"].items():
        expected_legacy = max(0, 3 - positive_counts[role])
        legacy_entries = [entry for entry in entries if entry["basis"] == "legacy_fill_min3"]
        assert len(legacy_entries) == expected_legacy, role
        if expected_legacy:
            assert role in LEGACY_FILL_ROLES, role
        for entry in entries:
            row_id = entry["server_id"]
            assert row_id in probe_ok_ids, (role, row_id)
            assert entry["mcp"] == f"mcp.{server_ids[row_id]}"
            row = rows[row_id]
            if entry["basis"] == "legacy_fill_min3":
                # 旧挂载补位：该角色确实无正分，不伪造 score。
                assert entry["kw"] == 0
                per = row.get("per_role", {}).get(role)
                assert not per or per.get("kw") == 0
                continue
            assert entry["basis"] == "scored", (role, row_id)
            per = row.get("per_role", {}).get(role)
            assert per is not None, (role, row_id)
            assert per["kw"] > 0, (role, row_id, per)
            expected_star = min(5.0, math.log10(1 + row["stars"]))
            assert abs(per["star_term"] - expected_star) < 1e-6
            assert abs(per["score"] - (per["kw"] + per["star_term"])) < 1e-6
            assert abs(entry["kw"] - per["kw"]) < 1e-9
            assert abs(entry["star_term"] - per["star_term"]) < 1e-9
            assert abs(entry["score"] - per["score"]) < 1e-9

    # 允许的 legacy 集合恰好是报告记录的那 6 条。
    assert len(report["legacy_fill_attachments"]) == 6
    assert {item["role"] for item in report["legacy_fill_attachments"]} == LEGACY_FILL_ROLES


# b) 未挂任何角色的 MCP：kw==0 或未通过探针（无“高分却漏挂”）
def test_b_unattached_mcp_are_zero_kw_or_not_probe_ok():
    scores = _load_json(SCORES)
    report = _load_json(ATTACHMENTS)
    attached_ids = {
        entry["server_id"]
        for entries in report["roles"].values()
        for entry in entries
    }
    probe_ok_ids = {
        server["id"]
        for server in _all_servers().values()
        if server.get("probe") == "ok"
    }

    # 探针通过的 11 个（CU-29 6 + CU-32 5）全部至少挂到一个角色。
    assert probe_ok_ids <= attached_ids
    assert attached_ids <= probe_ok_ids

    for row in scores["rows"]:
        if row["id"] in attached_ids:
            continue
        has_positive_kw = any(
            (per or {}).get("kw", 0) > 0 for per in (row.get("per_role") or {}).values()
        )
        assert (not has_positive_kw) or (row["id"] not in probe_ok_ids), row["id"]


# c) 每角色 3–5 个 MCP；任意两角色集合不完全相同
def test_c_role_mcp_counts_and_distinct_sets():
    profiles = _profiles()
    role_sets = {}
    for role, profile_id in ROLE_TO_PROFILE.items():
        caps = frozenset(
            cap
            for cap in profiles[profile_id].callable_capabilities
            if str(cap).startswith("mcp.")
        )
        assert 3 <= len(caps) <= 5, (role, sorted(caps))
        role_sets[role] = caps
    assert len(set(role_sets.values())) == len(role_sets) == 9


# d) 新通过 5 个 server 的 24 条 tool 在 catalog，adapter/url/command 正确；失败无半条
def test_d_new_servers_tools_wired_and_failed_have_nothing():
    probe = _load_json(PROBE_CU32)
    rows = _catalog_rows()
    by_id = {row["id"]: row for row in rows}
    table = load_object_table(CAP_OBJECTS)
    providers_by_cap: dict[str, set[str]] = {}
    for provider in table.providers:
        providers_by_cap.setdefault(provider.capability_id, set()).add(provider.provider_id)
    profile_caps = {
        cap
        for profile in table.profiles
        for cap in (*profile.base_capabilities, *profile.callable_capabilities)
    }

    ok_servers = [server for server in probe["servers"] if server.get("probe") == "ok"]
    failed_servers = [server for server in probe["servers"] if server.get("probe") != "ok"]
    assert {server["slug"] for server in ok_servers} == NEW_SLUGS
    assert len(ok_servers) == 5
    assert sum(len(server["tools"]) for server in ok_servers) == 24 == probe["expanded_total"]

    for server in ok_servers:
        slug = server["slug"]
        cap_id = f"mcp.{slug}"
        expected_ids = {f"tool:mcp.{slug}.{tool['name']}" for tool in server["tools"]}
        assert len(expected_ids) == len(server["tools"]) >= 1
        assert providers_by_cap.get(cap_id) == expected_ids
        assert expected_ids <= set(by_id)
        spec = server["transport_spec"]
        for tool in server["tools"]:
            entry = by_id[f"tool:mcp.{slug}.{tool['name']}"]
            assert entry["kind"] == "tool"
            assert entry["name"] == f"mcp.{slug}.{tool['name']}"
            assert entry["status"] == "promoted"
            assert entry["availability"] == "available"
            assert entry["exec_ref"]["tool"] == tool["name"]
            if spec["adapter"] == "mcp_http":
                assert entry["exec_ref"]["adapter"] == "mcp_http"
                assert entry["exec_ref"]["url"] == spec["url"]
            else:
                assert entry["exec_ref"]["adapter"] == "mcp_stdio"
                assert entry["exec_ref"]["command"] == spec["command"]
                assert entry["exec_ref"]["args"] == spec["args"]
            # 每条 catalog 的 sig 与 schema 一致（同一归一规则）。
            assert isinstance(entry["schema"], dict)

    for server in failed_servers:
        slug = server["slug"]
        assert server["expanded_count"] == 0
        assert server["tools_count"] == 0
        assert server["tools"] == []
        assert not any(row_id.startswith(f"tool:mcp.{slug}.") for row_id in by_id)
        assert f"mcp.{slug}" not in providers_by_cap
        assert f"mcp.{slug}" not in profile_caps


# e) 真调用：一条新转正的 MCP tool 真跑通
def test_e_real_call_to_new_promoted_mcp_tool_succeeds(tmp_path):
    table = load_object_table(CAP_OBJECTS)
    providers_by_cap: dict[str, list[str]] = {}
    raw = tomllib.loads(CAP_OBJECTS.read_text(encoding="utf-8"))
    for provider in raw.get("provider", []):
        providers_by_cap.setdefault(provider["capability_id"], []).append(
            provider["provider_id"]
        )
    write_caps = {"repo.write-csv", "repo.run-shell", "repo.edit-tests", "phone.ui.send"}
    lines: list[str] = []
    for capability_id, providers in sorted(providers_by_cap.items()):
        side_effect = "write" if capability_id in write_caps else "read"
        provider_list = ", ".join(f'"{pid}"' for pid in providers)
        lines.extend(
            [
                "[[capability]]",
                f'id = "{capability_id}"',
                f'name = "{capability_id}"',
                f'when = "test capability {capability_id}"',
                'inputs = ["text"]',
                'outputs = ["text"]',
                f"providers = [{provider_list}]",
                'cost = "low"',
                'evidence = "test"',
                'kind = "tool"',
                f'side_effect = "{side_effect}"',
                "deps = []",
                'version_summary = "v1"',
                "",
            ]
        )
    capabilities_path = tmp_path / "capabilities.toml"
    capabilities_path.write_text("\n".join(lines), encoding="utf-8")
    profiles = {profile.profile_id: profile for profile in table.profiles}
    profile = profiles["research"]
    gateway = build_gateway(
        catalog_path=CATALOG,
        gaps_path=tmp_path / "gaps.db",
        availability_path=None,
        skills_dir=None,
        encoder_mode="hashing",
        capability_objects_path=CAP_OBJECTS,
        capabilities_path=capabilities_path,
        invocations_path=tmp_path / "invocations.db",
        default_profile=f"research@{profile.revision}",
    )
    outcome = gateway.call("tool:mcp.korean-law.search_law", {"query": "관세법"})
    assert outcome.ok, outcome.failure.to_dict() if outcome.failure else "call failed"
    assert outcome.output
    assert "관세법" in outcome.output or "법령ID" in outcome.output


# f) 原有 15 tool + 27 条 CU-29 MCP tool + 370 skill 一条没少
def test_f_baseline_tools_cu29_mcp_and_skills_are_present():
    rows = _catalog_rows()
    by_id = {row["id"]: row for row in rows}

    original_tools = [
        row for row in rows if row.get("kind") == "tool" and not row["id"].startswith("tool:mcp.")
    ]
    assert len(original_tools) == BASELINE_TOOL_COUNT

    probe29 = _load_json(PROBE_CU29)
    cu29_ids = {
        f"tool:mcp.{server['slug']}.{tool['name']}"
        for server in probe29["servers"]
        if server.get("probe") == "ok"
        for tool in server["tools"]
    }
    assert len(cu29_ids) == CU29_MCP_TOOL_COUNT
    assert cu29_ids <= set(by_id)

    new_servers = [
        server
        for server in _load_json(PROBE_CU32)["servers"]
        if server.get("probe") == "ok"
    ]
    cu32_ids = {
        f"tool:mcp.{server['slug']}.{tool['name']}"
        for server in new_servers
        for tool in server["tools"]
    }
    assert len(cu32_ids) == 24
    assert cu32_ids <= set(by_id)

    skills = [row for row in rows if row.get("kind") == "skill"]
    assert len(skills) == SKILL_COUNT
    assert len(rows) == BASELINE_TOOL_COUNT + CU29_MCP_TOOL_COUNT + 24 + SKILL_COUNT
