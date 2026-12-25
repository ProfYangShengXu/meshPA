"""CU-29：把储备里的高星 MCP 转正进 catalog，并按角色挂到 9 个身份上。

判据 a–f：
a) 每个转正 server 都有 capability id；provider 都在 catalog 里（0 悬空）；
b) 9 个身份的 MCP 可调数都 ≥1，coder/reviewer/researcher/analyst/crawler ≥2；
c) 两两身份的 MCP 集合不完全相同；
d) 一条真调用：MCP tool 走 mcp_http / mcp_stdio 拿回真实结果；
e) 探针失败的 server 不产生任何条目（不许留半条）；
f) 原有 15 个 tool 的条目与 capability 未变。
"""

from __future__ import annotations

import hashlib
import json
import tomllib
from pathlib import Path

import pytest

from app.main import build_gateway
from core.capability_objects import binding_from_profile
from ingest.capability_objects import (
    build_directory,
    load_identity_templates,
    load_object_table,
)

ROOT = Path(__file__).resolve().parent.parent
CAP_OBJECTS = ROOT / "data" / "capability_objects.toml"
TEMPLATES = ROOT / "data" / "identity_templates.toml"
CATALOG = ROOT / "data" / "catalog.jsonl"
PROBE = ROOT / "data" / "mcp_probe_cu29.json"
PROBE_CU32 = ROOT / "data" / "mcp_probe_cu32.json"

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
REQUIRED_MULTI_MCP = {"coder", "reviewer", "researcher", "analyst", "crawler"}
BASELINE_TOOL_COUNT = 15
BASELINE_TOOL_ROWS_SHA256 = "5ffbb98183c87c0697546248f7fca1396d680f34106bfb84d123105832be0dd0"
BASELINE_PROVIDER_ROWS_SHA256 = "6438f9afce7aaabb1693327a10673bb5d307018547e28311d4950e84925b1c66"
BASELINE_PROFILE_CAPS = {
    "coding": (["repo.read-file", "repo.write-csv", "repo.run-shell"], ["repo.read-file", "repo.write-csv", "repo.run-shell"]),
    "review": (
        ["repo.read-file", "repo.write-csv", "repo.run-shell", "web.fetch-page"],
        ["repo.read-file", "web.fetch-page"],
    ),
    "designer": (["art.pixel-render", "art.ui-mock"], ["art.pixel-render", "art.ui-mock"]),
    "research": (["web.fetch-page", "repo.read-file"], ["web.fetch-page", "repo.read-file"]),
    "hermes": (["skill:*"], ["skill:*", "repo.read-file"]),
    "crawler": (["web.fetch-page", "repo.write-csv"], ["web.fetch-page", "repo.write-csv"]),
    "writer": (["repo.read-file"], ["repo.read-file"]),
    "analyst": (
        ["repo.read-file", "repo.write-csv", "web.fetch-page", "doc.xlsx-read", "doc.pdf-text", "doc.pdf-tables", "doc.pdf-split", "doc.image-ocr"],
        ["repo.read-file", "repo.write-csv", "web.fetch-page", "doc.xlsx-read", "doc.pdf-text", "doc.pdf-tables", "doc.pdf-split", "doc.image-ocr"],
    ),
    "ops": (
        ["repo.read-file", "repo.write-csv", "repo.run-shell", "repo.git-diff"],
        ["repo.read-file", "repo.write-csv", "repo.run-shell", "repo.git-diff"],
    ),
}


def _load_catalog_rows() -> list[dict]:
    return [
        json.loads(line)
        for line in CATALOG.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


@pytest.fixture(scope="module")
def probe() -> dict:
    return json.loads(PROBE.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def ok_servers(probe: dict) -> list[dict]:
    return [server for server in probe["servers"] if server["probe"] == "ok"]


@pytest.fixture(scope="module")
def failed_servers(probe: dict) -> list[dict]:
    return [server for server in probe["servers"] if server["probe"] != "ok"]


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
    target = tmp_path_factory.mktemp("caps_a33") / "capabilities.toml"
    target.write_text("\n".join(lines), encoding="utf-8")
    return target


@pytest.fixture(scope="module")
def directory(temp_capabilities: Path):
    return build_directory(temp_capabilities, CAP_OBJECTS)


def _mcp_caps_by_identity(directory) -> dict[str, set[str]]:
    table = load_object_table(CAP_OBJECTS)
    templates = load_identity_templates(TEMPLATES, table.profiles)
    profiles = {profile.profile_id: profile for profile in table.profiles}
    result: dict[str, set[str]] = {}
    for name, template in templates.items():
        profile = profiles[template["profile_id"]]
        # 同时验证这 9 个模板在真实目录上都能按自己的 revision 绑定。
        binding_from_profile(
            directory,
            f"{profile.profile_id}@{profile.revision}",
            catalog_digest="",
        )
        result[name] = {
            cap
            for cap in profile.callable_capabilities
            if str(cap).startswith("mcp.")
        }
    return result


# a) 每个 server 都有 capability id；provider 都在 catalog 里（0 悬空）
def test_a_every_promoted_server_has_capability_with_all_providers_in_catalog(ok_servers):
    rows = _load_catalog_rows()
    catalog_ids = {row["id"] for row in rows}
    table = load_object_table(CAP_OBJECTS)
    by_capability: dict[str, set[str]] = {}
    for provider in table.providers:
        by_capability.setdefault(provider.capability_id, set()).add(provider.provider_id)

    assert len(ok_servers) >= 6
    mcp_capabilities = {
        cap for cap in by_capability if cap.startswith("mcp.")
    }
    cu29_caps = {f"mcp.{server['slug']}" for server in ok_servers}
    assert cu29_caps <= mcp_capabilities
    # CU-32 之后允许 CU-32 探针通过的新 MCP capability；不再有其它额外 capability。
    cu32_probe = json.loads(PROBE_CU32.read_text(encoding="utf-8"))
    cu32_caps = {
        f"mcp.{server['slug']}"
        for server in cu32_probe["servers"]
        if server.get("probe") == "ok"
    }
    assert mcp_capabilities <= cu29_caps | cu32_caps

    for server in ok_servers:
        slug = server["slug"]
        cap_id = f"mcp.{slug}"
        assert cap_id in by_capability, f"{slug} 缺少 capability id"
        providers = by_capability[cap_id]
        assert providers, f"{cap_id} 没有 provider"

        expected_ids = {
            f"tool:mcp.{slug}.{tool['name']}" for tool in server["tools"]
        }
        assert providers == expected_ids, (slug, providers, expected_ids)
        assert providers <= catalog_ids, f"{slug} 的 provider 悬空: {providers - catalog_ids}"
        assert len(expected_ids) == 1 or len(expected_ids) <= 5

        rows_by_id = {row["id"]: row for row in rows if row["id"] in expected_ids}
        assert set(rows_by_id) == expected_ids
        for tool in server["tools"]:
            tool_id = f"tool:mcp.{slug}.{tool['name']}"
            row = rows_by_id[tool_id]
            assert row["kind"] == "tool"
            assert row["name"] == f"mcp.{slug}.{tool['name']}"
            assert row["status"] == "promoted"
            assert row["availability"] == "available"
            assert row["exec_ref"]["tool"] == tool["name"]
            spec = server["transport_spec"]
            if spec["adapter"] == "mcp_http":
                assert row["exec_ref"]["adapter"] == "mcp_http"
                assert row["exec_ref"]["url"] == spec["url"]
            else:
                assert row["exec_ref"]["adapter"] == "mcp_stdio"
                assert row["exec_ref"]["command"] == spec["command"]
                assert row["exec_ref"]["args"] == spec["args"]

    # 整个 catalog 里所有 MCP provider 都有 capability 对象，0 悬空。
    assert all(provider_id in catalog_ids for cap in mcp_capabilities for provider_id in by_capability[cap])


# b) 9 个身份的 MCP 可调数都 ≥1，且 coder/reviewer/researcher/analyst/crawler ≥2
def test_b_all_identities_have_callable_mcp_and_required_five_have_at_least_two(directory):
    mcp_by_identity = _mcp_caps_by_identity(directory)
    assert set(mcp_by_identity) == set(TEMPLATE_TO_PROFILE)

    table = load_object_table(CAP_OBJECTS)
    providers_by_cap: dict[str, set[str]] = {}
    for provider in table.providers:
        providers_by_cap.setdefault(provider.capability_id, set()).add(provider.provider_id)

    for name in sorted(TEMPLATE_TO_PROFILE):
        caps = mcp_by_identity[name]
        assert len(caps) >= 1, f"{name} 没有可调用的 MCP 能力"
        if name in REQUIRED_MULTI_MCP:
            assert len(caps) >= 2, f"{name} 的 MCP 能力不足 2 个: {sorted(caps)}"
        callable_tools = {
            provider_id
            for cap in caps
            for provider_id in providers_by_cap.get(cap, set())
        }
        assert len(callable_tools) >= len(caps) >= 1


# c) 两两身份的 MCP 集合不完全相同
def test_c_pairwise_mcp_sets_are_distinct(directory):
    mcp_by_identity = _mcp_caps_by_identity(directory)
    names = sorted(mcp_by_identity)
    sets = {name: frozenset(mcp_by_identity[name]) for name in names}
    for index, left in enumerate(names):
        for right in names[index + 1 :]:
            assert sets[left] != sets[right], (
                f"{left} 与 {right} 的 MCP 集合相同: {sorted(sets[left])}"
            )
    assert len(set(sets.values())) == len(names) == 9


# d) 一条真调用：MCP tool 走 mcp_http 拿回真实结果（探针通了的那条）
def test_d_real_mcp_call_returns_real_result(tmp_path, temp_capabilities, directory):
    rows = _load_catalog_rows()
    by_id = {row["id"]: row for row in rows}
    entry_id = "tool:mcp.context7.resolve-library-id"
    assert entry_id in by_id
    assert by_id[entry_id]["exec_ref"]["adapter"] == "mcp_http"

    table = load_object_table(CAP_OBJECTS)
    # CU-32 重排后 context7 挂在 review（仍在 callable 中），用 review 身份做真调用。
    profile = next(profile for profile in table.profiles if profile.profile_id == "review")
    gateway = build_gateway(
        catalog_path=CATALOG,
        gaps_path=tmp_path / "gaps.db",
        availability_path=None,
        skills_dir=None,
        encoder_mode="hashing",
        capability_objects_path=CAP_OBJECTS,
        capabilities_path=temp_capabilities,
        invocations_path=tmp_path / "invocations.db",
        default_profile=f"review@{profile.revision}",
    )
    outcome = gateway.call(
        entry_id,
        {"query": "react hooks useState", "libraryName": "React"},
    )
    assert outcome.ok, outcome.failure.to_dict() if outcome.failure else "call failed"
    assert outcome.output
    assert "react" in outcome.output.lower()
    assert "library id" in outcome.output.lower()


# e) 探针失败的 server 不产生任何条目（不许留半条）
def test_e_failed_servers_produce_no_catalog_or_capability_entries(probe, ok_servers, failed_servers):
    rows = _load_catalog_rows()
    catalog_ids = {row["id"] for row in rows}
    table = load_object_table(CAP_OBJECTS)
    provider_caps = {provider.capability_id for provider in table.providers}
    profile_caps = {
        cap
        for profile in table.profiles
        for cap in (*profile.base_capabilities, *profile.callable_capabilities)
    }

    assert len(probe["servers"]) == 20
    assert len(ok_servers) + len(failed_servers) == 20
    ok_slugs = {server["slug"] for server in ok_servers}
    assert len(failed_servers) >= 1
    for server in failed_servers:
        slug = server["slug"]
        assert slug not in ok_slugs
        assert server["reason"], f"{slug} 失败但没有记录原因"
        assert server["expanded_count"] == 0
        assert server["tools_count"] == 0
        assert server["tools"] == []
        assert not any(row_id.startswith(f"tool:mcp.{slug}.") for row_id in catalog_ids)
        assert f"mcp.{slug}" not in provider_caps
        assert f"mcp.{slug}" not in profile_caps

    # 除 CU-29 / CU-32 探针通过的 slug 外，不许出现别的 MCP 条目。
    cu32_probe = json.loads(PROBE_CU32.read_text(encoding="utf-8"))
    cu32_ok_slugs = {
        server["slug"]
        for server in cu32_probe["servers"]
        if server.get("probe") == "ok"
    }
    for row in rows:
        if row["id"].startswith("tool:mcp."):
            rest = row["id"][len("tool:mcp."):]
            slug = rest.rsplit(".", 1)[0]
            assert slug in ok_slugs | cu32_ok_slugs, row["id"]


# f) 原有 15 个 tool 的条目与 capability 未变
def test_f_original_tools_and_capabilities_unchanged():
    rows = _load_catalog_rows()
    original_rows = [row for row in rows if row["id"] not in {r["id"] for r in rows if r["id"].startswith("tool:mcp.")} and row.get("kind") == "tool"]
    # 原有 15 个 tool 仍按 JSONL 原顺序存在，内容逐字节等价。
    assert len(original_rows) == BASELINE_TOOL_COUNT
    canonical = "\n".join(
        json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        for row in original_rows
    )
    assert hashlib.sha256(canonical.encode("utf-8")).hexdigest() == BASELINE_TOOL_ROWS_SHA256

    table = load_object_table(CAP_OBJECTS)
    original_providers = [
        provider
        for provider in table.providers
        if not provider.capability_id.startswith("mcp.")
    ]
    assert len(original_providers) == 19
    provider_payload = sorted(
        (
            provider.provider_id,
            provider.capability_id,
            provider.adapter,
            provider.host,
            provider.contract_version,
            provider.data_scope,
            provider.health,
            provider.valid_until,
        )
        for provider in original_providers
    )
    digest = hashlib.sha256(
        json.dumps(provider_payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    assert digest == BASELINE_PROVIDER_ROWS_SHA256

    profiles = {profile.profile_id: profile for profile in table.profiles}
    assert set(profiles) == set(BASELINE_PROFILE_CAPS)
    for profile_id, (base, callable_) in BASELINE_PROFILE_CAPS.items():
        profile = profiles[profile_id]
        assert set(base) <= set(profile.base_capabilities), profile_id
        assert set(callable_) <= set(profile.callable_capabilities), profile_id
        # 新增的 MCP / skill 能力只追加，不替换既有能力。
        assert set(profile.base_capabilities) - set(base) <= {
            cap
            for cap in profile.base_capabilities
            if cap.startswith(("mcp.", "skill:"))
        }
        assert set(profile.callable_capabilities) - set(callable_) <= {
            cap
            for cap in profile.callable_capabilities
            if cap.startswith(("mcp.", "skill:"))
        }
