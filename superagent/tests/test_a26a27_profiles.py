"""A26+A27 closing: profile -> binding -> session path.

These are the host-side unit checks.  The end-to-end evidence (real gateway,
one long-lived session host, T-F-1..5) lives in ``scripts/tf_profiles.py`` and
``scripts/tf_loop_evidence.py``; the gateway-side refusal is covered by
All_in_one_mcp/tests/test_binding_a27.py.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from xys_superagent.adapters.capabilities_toml import load_capabilities
from xys_superagent.app.profile_runtime import ProfileRuntime, load_runtime
from xys_superagent.core.capability_binding import BINDING_STALE_GENERATION
from xys_superagent.core.profiles import ProfileError, ProfileTable

MCP = Path("/mnt/c/Users/45140/OneDrive/Desktop/code/All_in_one_mcp")
OBJECTS = MCP / "data" / "capability_objects.toml"
CATALOG = MCP / "data" / "skills" / "index" / "catalog.json"
CAPS = Path(__file__).resolve().parents[1] / "capabilities.toml"

pytestmark = pytest.mark.skipif(not OBJECTS.is_file(), reason="object table not on this machine")


def _runtime(objects: Path = OBJECTS) -> ProfileRuntime:
    return load_runtime(
        capabilities=load_capabilities(CAPS),
        objects_path=objects,
        catalog_path=CATALOG,
    )


def test_four_profiles_are_one_table():
    table = _runtime().table
    profile_ids = {profile.profile_id for profile in table.profiles}
    # The external object table may add profiles; the core four must remain.
    assert {
        "coding",
        "review",
        "designer",
        "research",
    } <= profile_ids
    assert {agent.agent_id for agent in table.agents} == {
        "coding-agent",
        "review-agent",
        "designer-agent",
        "research-agent",
    }


def test_review_discovers_more_than_it_may_call():
    lease = _runtime().lease_for(session_binding_id="s1", profile_id="review", caller="superagent")
    assert lease.binding.workspace_mode == "read-only"
    assert "tool:csv.write" in lease.binding.allowed_ids
    assert "tool:csv.write" not in lease.binding.callable_ids
    assert "tool:file.read" in lease.binding.callable_ids


def test_coding_binding_carries_profile_revision_and_digest():
    lease = _runtime().lease_for(session_binding_id="s2", profile_id="coding", caller="superagent")
    payload = json.loads(lease.binding.to_json())
    assert payload["profile_id"] == "coding"
    assert payload["profile_revision"] == lease.profile.revision
    assert payload["profile_revision"] >= 2
    assert payload["profile_digest"] == lease.profile.digest
    assert payload["workspace_mode"] == "read-write"


def test_designer_resolves_minimax_and_has_no_code_tools():
    lease = _runtime().lease_for(session_binding_id="s3", profile_id="designer", caller="superagent")
    assert lease.model == "minimax/MiniMax-M4"
    assert lease.model_policy == "minimax-design"
    assert "tool:csv.write" not in lease.binding.allowed_ids
    assert "tool:shell.run" not in lease.binding.allowed_ids
    assert {"skill:pixel-art", "skill:ui-mock-delivery-loop"} <= set(
        lease.binding.allowed_ids
    )


def test_profile_revision_change_rejects_the_old_binding(tmp_path: Path):
    old = _runtime().lease_for(session_binding_id="s4", profile_id="coding", caller="superagent")
    current = old.profile.revision
    bumped = tmp_path / "objects.toml"
    shutil.copyfile(OBJECTS, bumped)
    parts = bumped.read_text(encoding="utf-8").split("[[profile]]")
    for index, part in enumerate(parts):
        if 'profile_id = "coding"' in part:
            assert f"revision = {current}" in part
            parts[index] = part.replace(
                f"revision = {current}", f"revision = {current + 1}", 1
            )
            break
    else:  # pragma: no cover - external table contract
        raise AssertionError("coding profile not found")
    bumped.write_text("[[profile]]".join(parts), encoding="utf-8")
    fresh = _runtime(bumped)
    with pytest.raises(ProfileError) as raised:
        fresh.validate_lease(old)
    assert raised.value.code == "PROFILE_STALE"
    assert raised.value.detail["binding_revision"] == current
    assert raised.value.detail["current_revision"] == current + 1


def test_agent_default_profile_is_used_only_when_no_explicit_profile():
    table = ProfileTable.from_mapping(
        {
            "profile": [
                {"profile_id": "coding", "revision": 1, "base_capabilities": ["repo.read-file"], "provider_policy": "any"},
                {"profile_id": "review", "revision": 1, "base_capabilities": ["repo.read-file"], "provider_policy": "any"},
            ],
            "agent": [
                {
                    "agent_id": "review-agent",
                    "runtime": "dsh",
                    "model_policy": "review-default",
                    "instructions_ref": "review.md",
                    "default_profile": "review",
                    "memory_scope": "project-readonly",
                }
            ],
        }
    )
    _, via_agent = table.select(agent_id="review-agent")
    _, explicit = table.select(agent_id="review-agent", profile_id="coding")
    assert via_agent.profile_id == "review"
    assert explicit.profile_id == "coding"


def test_generation_still_rejects_old_connection(  ):
    runtime = _runtime()
    old = runtime.lease_for(session_binding_id="s5", profile_id="review", caller="superagent")
    new = runtime.registry.reconnect(
        "s5",
        profile_revision=1,
        allowed_ids=old.allowed_ids,
        callable_ids=old.callable_ids,
    )
    assert new.generation == old.binding.generation + 1
    with pytest.raises(Exception) as raised:
        runtime.registry.validate(old.binding)
    assert getattr(raised.value, "code", "") == BINDING_STALE_GENERATION
