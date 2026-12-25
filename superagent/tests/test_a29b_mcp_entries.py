"""A29b: one ``aio-*`` entry per session, and its lease.

The point of these tests is the *file on disk*: the executor reads ``mcp.json``,
not our return values.  Anything that is only correct in memory is wrong here.
"""

from __future__ import annotations

import json
import types
from pathlib import Path

import pytest

from xys_superagent.adapters.mcp_entry_file import EntryError, McpEntryRegistry
from xys_superagent.app.loop import Loop


def _registry(tmp_path: Path, **kw) -> McpEntryRegistry:
    config = tmp_path / "mcp.json"
    if not config.exists():
        config.write_text(json.dumps({"mcpServers": {"keepme": {"command": "bash", "args": ["-c", "true"]}}}), encoding="utf-8")
    params = dict(repo="/repo", python="/py", objects_path="/repo/data/capability_objects.toml", ttl=600)
    params.update(kw)
    return McpEntryRegistry(config, **params)


def _servers(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8")).get("mcpServers") or {}


def test_ensure_writes_one_entry_with_frozen_identity(tmp_path):
    reg = _registry(tmp_path)
    lease = reg.ensure(session="t1", profile="coding", revision=2, ticket_id="tk1")
    servers = _servers(reg.config)
    assert set(servers) == {"keepme", "aio-t1"}
    inner = servers["aio-t1"]["args"][1]
    assert "--profile coding@2" in inner
    # env would be dropped by the WSL->Windows interop; argv cannot be.
    assert "AIMCP_PROFILE" not in inner
    assert lease.expires_at > lease.created_at


def test_ensure_is_idempotent_per_session(tmp_path):
    reg = _registry(tmp_path)
    reg.ensure(session="t1", profile="coding", revision=2)
    reg.ensure(session="t1", profile="coding", revision=3)
    assert list(_servers(reg.config)).count("aio-t1") == 1
    assert len(reg.leases()) == 1
    assert "--profile coding@3" in _servers(reg.config)["aio-t1"]["args"][1]


def test_two_sessions_do_not_share_one_entry(tmp_path):
    """The whole reason for per-session entries: no silent overwrite."""

    reg = _registry(tmp_path)
    reg.ensure(session="a", profile="coding", revision=2)
    reg.ensure(session="b", profile="review", revision=1)
    servers = _servers(reg.config)
    assert "--profile coding@2" in servers["aio-a"]["args"][1]
    assert "--profile review@1" in servers["aio-b"]["args"][1]


def test_bad_session_name_is_refused_before_writing(tmp_path):
    reg = _registry(tmp_path)
    before = reg.config.read_bytes()
    with pytest.raises(EntryError) as exc:
        reg.ensure(session="bad name!", profile="coding", revision=2)
    assert exc.value.code == "BAD_SESSION"
    assert reg.config.read_bytes() == before


def test_gc_removes_expired_and_orphans_keeps_live(tmp_path):
    reg = _registry(tmp_path)
    dead = reg.ensure(session="dead", profile="coding", revision=2, ttl=60)
    reg.ensure(session="live", profile="coding", revision=2, ttl=86400)
    servers = _servers(reg.config)
    servers["aio-ghost"] = {"command": "bash", "args": ["-c", "true"]}
    reg.config.write_text(json.dumps({"mcpServers": servers}), encoding="utf-8")

    later = McpEntryRegistry(reg.config, repo="/repo", python="/py", objects_path="/o", now=lambda: dead.expires_at + 1)
    report = later.gc(apply=True)
    assert report["expired_removed"] == ["aio-dead"]
    assert report["orphan_entry_removed"] == ["aio-ghost"]
    assert set(_servers(reg.config)) == {"keepme", "aio-live"}


def test_gc_never_touches_foreign_servers(tmp_path):
    reg = _registry(tmp_path)
    reg.ensure(session="live", profile="coding", revision=2, ttl=86400)
    reg.gc(apply=True)
    assert "keepme" in _servers(reg.config)


def test_drop_is_idempotent(tmp_path):
    reg = _registry(tmp_path)
    reg.ensure(session="t1", profile="coding", revision=2)
    assert reg.drop("t1") == {"session": "t1", "entry_removed": True, "lease_removed": True}
    assert reg.drop("t1") == {"session": "t1", "entry_removed": False, "lease_removed": False}


def test_lease_without_entry_is_collected(tmp_path):
    reg = _registry(tmp_path)
    reg.ensure(session="t1", profile="coding", revision=2)
    reg.config.write_text(json.dumps({"mcpServers": {"keepme": {"command": "bash"}}}), encoding="utf-8")
    report = reg.gc(apply=True)
    assert report["lease_dropped"] == ["t1"]
    assert reg.leases() == []


# ---------------------------------------------------------------------------
# Loop wiring: issuance happens at handoff, cleanup at settlement
# ---------------------------------------------------------------------------


class _LoopStub:
    """Just enough Loop to call the two helpers without a full pass."""

    def __init__(self, app: types.SimpleNamespace) -> None:
        self.app = app
        self.events: list[tuple[str, dict]] = []

    def _record(self, kind: str, key: str, payload: dict) -> None:
        self.events.append((kind, payload))


def _ticket(ticket_id: str = "tk1") -> types.SimpleNamespace:
    return types.SimpleNamespace(id=ticket_id)


def _lease(profile: str = "coding", revision: int = 2) -> types.SimpleNamespace:
    return types.SimpleNamespace(profile=types.SimpleNamespace(profile_id=profile, revision=revision))


def test_handoff_issues_entry_and_settlement_drops_it(tmp_path):
    reg = _registry(tmp_path)
    stub = _LoopStub(types.SimpleNamespace(mcp_entries=reg))
    ensure = Loop._ensure_identity_entry.__get__(stub)
    drop = Loop._drop_identity_entry.__get__(stub)

    ensure(_ticket(), "sess-1", _lease(), 100.0)
    assert "aio-sess-1" in _servers(reg.config)
    assert stub.events[-1][0] == "identity_entry_issued"

    drop("sess-1")
    assert "aio-sess-1" not in _servers(reg.config)
    assert reg.leases() == []


def test_handoff_survives_an_unwritable_entry(tmp_path):
    """A broken config file must not abort the dispatch: the ticket is valid."""

    class _Boom:
        def gc(self, **_kw):
            return {}

        def ensure(self, **_kw):
            raise EntryError("BAD_CONFIG", "disk on fire")

    stub = _LoopStub(types.SimpleNamespace(mcp_entries=_Boom()))
    ensure = Loop._ensure_identity_entry.__get__(stub)
    ensure(_ticket(), "sess-1", _lease(), 100.0)
    assert stub.events[-1][0] == "identity_entry_failed"

# ---------------------------------------------------------------------------
# Config wiring: [mcp_entries] is opt-in and refuses half a configuration
# ---------------------------------------------------------------------------


def test_config_section_builds_a_registry():
    from xys_superagent.app.build import _build_mcp_entries

    reg = _build_mcp_entries(
        {"config": "/root/.pi/agent/mcp.json", "repo": "/repo", "python": "/py", "objects": "/o", "ttl": 600}
    )
    assert isinstance(reg, McpEntryRegistry)
    assert reg.ttl == 600
    assert reg.config.name == "mcp.json" and "agent" in reg.config.parts


def test_absent_section_means_no_entries_written():
    from xys_superagent.app.build import _build_mcp_entries

    assert _build_mcp_entries(None) is None


def test_incomplete_section_is_a_config_error():
    from xys_superagent.app.build import ConfigError, _build_mcp_entries

    with pytest.raises(ConfigError) as exc:
        _build_mcp_entries({"config": "/root/.pi/agent/mcp.json", "repo": "/repo"})
    assert "python" in str(exc.value) and "objects" in str(exc.value)


def test_pi_example_config_declares_the_section():
    """The example must stay runnable: paths that only exist in WSL are fine,
    but the section itself has to be there or pi silently has no identity."""

    import tomllib

    example = Path(__file__).resolve().parents[1] / "examples" / "config.pi.toml"
    data = tomllib.loads(example.read_text(encoding="utf-8"))
    assert data["executor"]["kind"] == "pi"
    assert data["executor"]["mode"] == "json"
    assert data["mcp_entries"]["ttl"] >= 60
    assert "pi" in " ".join(data["executor"]["command"])

def test_restart_cleanup_finds_the_entry_by_ticket_id(tmp_path):
    """After a restart ``_leases`` is empty but the ledger still owes a cleanup.

    The sidecar lease carries ``ticket_id`` for exactly this: the ticket settles
    on a *new* process and must still remove the entry the old one wrote.
    """

    reg = _registry(tmp_path)
    reg.ensure(session="s-a", profile="coding", revision=2, ticket_id="tk-a")
    reg.ensure(session="s-b", profile="coding", revision=2, ticket_id="tk-b")

    stub = _LoopStub(types.SimpleNamespace(mcp_entries=reg))
    drop = Loop._drop_identity_entry_for_ticket.__get__(stub)
    drop("tk-a")

    servers = _servers(reg.config)
    assert "aio-s-a" not in servers
    assert "aio-s-b" in servers, "another ticket's entry must not be touched"
    assert {x.session for x in reg.leases()} == {"s-b"}
