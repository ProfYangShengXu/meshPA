"""A24f: wire the three A24 leftovers into the running system.

The three assertions of the ticket live here:

* **T-A24f-1** -- one pass constructs and uses the §17.4 types on the dispatch
  and acceptance paths (``workflow_attempt`` / ``outcome`` / ``caller`` rows),
  so deleting a type makes existing loop tests fail to import/run.
* **T-A24f-2** -- a successful publish can be pinned use-side; a tampered
  digest is refused, both by the reader and by the dispatcher.
* **T-A24f-3** -- the §18.2 card check reuses ``ingest/check_ids.py`` read-only
  and prints an explicit pending-merge list with the guard's exit code.

The absolute MCP path is only used when present; on a machine without that
tree the card test skips instead of inventing a result.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from xys_superagent.adapters.skill_releases import (
    SkillReleaseTampered,
    catalog_digest,
    load_catalog,
    read_release,
    sync_releases,
    verify_release,
)
from xys_superagent.app.build import build_app
from xys_superagent.app.loop import Loop
from xys_superagent.app.capability_cards import DEFAULT_MCP_ROOT, check_cards
from xys_superagent.core.abstractions import ProviderBinding
from xys_superagent.core.graph import graph_for_ticket

from conftest import (
    ROOT,
    FakeExecutor,
    ScriptedSource,
    make_app,
    make_event,
)


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _write_catalog(path: Path, entries: list[dict]) -> dict:
    data = {
        "format": 1,
        "catalog_digest": catalog_digest(entries),
        "entries": entries,
    }
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return data


def _entry(digest: str, *, skill_id: str = "dsh-harness-tuning") -> dict:
    return {
        "skill_id": skill_id,
        "skill_digest": digest,
        "display_version": "rev1",
        "source": "/tmp/published",
        "hosts": ["dsh"],
        "scope": ["read:SKILL.md"],
        "base_digest": "",
        "evidence": [],
    }


def _published(tmp_path: Path, digest: str = "sha256:" + "a" * 64):
    catalog = tmp_path / "catalog.json"
    _write_catalog(catalog, [_entry(digest)])
    registry = tmp_path / "skill_releases.json"
    sync_releases(catalog, registry, now=1.0)
    return catalog, registry


def _config(tmp_path: Path, database: Path, **extra) -> dict:
    config = {
        "app": {"database": str(database), "batch_size": 10, "host": "dsh"},
        "policy": {
            "allowed_people": ["alice"],
            "allowed_bots": [],
            "max_rounds": 3,
            "default_executor": "dsh",
            "can_use": {"dsh": ["repo.edit-tests"]},
        },
        "sources": {
            "local": {
                "kind": "file",
                "path": str(ROOT / "examples" / "events.jsonl"),
                "workspace": "demo",
            }
        },
        "executor": {"kind": "cli", "command": ["sh", "-c", "echo A"]},
        "panel": {"kind": "text"},
    }
    config.update(extra)
    return config


def _skill_event_file(tmp_path: Path) -> Path:
    path = tmp_path / "skill-events.jsonl"
    path.write_text(
        json.dumps(
            {
                "external_id": "skill-1",
                "actor": "alice",
                "actor_kind": "person",
                "text": "run the harness skill",
                "workspace": "demo",
                "scope_paths": ["src"],
                "mentions_agent": True,
                "needs": ["repo.edit-tests"],
                "executor": "dsh",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    return path


# ---------------------------------------------------------------------------
# T-A24f-1: the new types are on the runtime path
# ---------------------------------------------------------------------------


def test_a24f_build_app_constructs_provider_bindings(tmp_path):
    app = build_app(_config(tmp_path, tmp_path / "build.db"))
    try:
        # Every row in capabilities.toml is bound; the original eight must
        # remain among them as the AIO sync appends new capabilities.
        assert {
            "repo.edit-tests",
            "phone.ui.send",
            "repo.read-file",
            "repo.write-csv",
            "repo.run-shell",
            "art.pixel-render",
            "art.ui-mock",
            "web.fetch-page",
        } <= set(app.capability_bindings)
        assert set(app.capability_bindings) == set(app.capabilities.ids)
        binding = app.capability_bindings["repo.edit-tests"]
        assert isinstance(binding, ProviderBinding)
        assert binding.contract.capability_id == "repo.edit-tests"
        assert binding.provider.provider_id == "skill:dsh-harness-tuning"
        assert binding.provider.side_effects == frozenset({"write"})
        assert binding.method.contract_id == "repo.edit-tests"
    finally:
        app.close()


def test_a24f_one_pass_uses_caller_workflow_and_outcome_records(store):
    source = ScriptedSource([make_event(external_id="e1")])
    loop_app = make_app(store, {"s": source}, FakeExecutor())
    loop = Loop(loop_app)

    stats = loop.pass_once()
    assert stats.dispatched == 1
    records = store.since(None)

    # pair 1: the four caller roles were bound on the creation path and the
    # display entrance is not the authorizer.
    pass_rows = [r for r in records if r.kind == "pass"]
    assert pass_rows
    caller = pass_rows[0].payload["triggers"][0]["caller"]
    assert caller["authorizer"] == "alice"
    assert caller["display"] == "file"
    assert caller["host"] == "local"

    # pair 2: dispatch pinned a WorkflowSpec and started a NodeAttempt.
    attempts = [r for r in records if r.kind == "workflow_attempt"]
    assert len(attempts) == 1
    ticket = next(iter(loop.tickets.values()))
    expected = graph_for_ticket(ticket)
    payload = attempts[0].payload
    assert payload["run_id"] == f"{ticket.id}:r1"
    assert payload["node_id"] == "main"
    assert payload["attempt_no"] == 1
    assert payload["spec_digest"] == expected.spec_digest

    # pair 3: only task checkpoints survive a rebuild (the transient item in
    # the pack is dropped).
    from xys_superagent.core.rebuild import Snapshot

    snapshot = Snapshot(pending_dispatch=(ticket.id,))
    assert loop._pending_from_checkpoints(snapshot) == (ticket.id,)


def test_a24f_ready_report_records_observation_effect_acceptance(store):
    source = ScriptedSource([make_event(external_id="e2")])
    from xys_superagent.core.types import Report, REPORT_READY

    executor = FakeExecutor(
        {"A1": [Report(status=REPORT_READY, summary="tests green", at=9.0)]}
    )
    loop = Loop(make_app(store, {"s": source}, executor))
    loop.pass_once()
    loop.pass_once()

    outcomes = [r for r in store.since(None) if r.kind == "outcome"]
    assert outcomes
    payload = outcomes[-1].payload
    assert payload["report_status"] == REPORT_READY
    assert payload["counts"] == {
        "observations": 1,
        "effects": 1,
        "acceptances": 1,
    }


# ---------------------------------------------------------------------------
# T-A24f-2: publish -> use-side pin -> tamper refusal
# ---------------------------------------------------------------------------


def test_a24f_publish_result_is_pinned_and_revision_bumps(tmp_path):
    catalog = tmp_path / "catalog.json"
    registry = tmp_path / "skill_releases.json"
    first = "sha256:" + "a" * 64
    second = "sha256:" + "b" * 64
    _write_catalog(catalog, [_entry(first)])

    releases = sync_releases(catalog, registry, now=1.0)
    assert [(r.skill_id, r.digest, r.revision) for r in releases] == [
        ("dsh-harness-tuning", first, 1)
    ]
    pin = read_release(registry, "dsh-harness-tuning")
    assert pin.digest == first
    assert verify_release(pin, catalog).digest == first

    # A second successful publish of a new body gets the next revision; a
    # retried hook on the same body does not.
    _write_catalog(catalog, [_entry(second)])
    releases = sync_releases(catalog, registry, now=2.0)
    assert releases[0].digest == second
    assert releases[0].revision == 2
    assert sync_releases(catalog, registry, now=3.0)[0].revision == 2


def test_a24f_tampered_digest_is_refused(tmp_path):
    catalog, registry = _published(tmp_path)
    pin = read_release(registry, "dsh-harness-tuning")

    registry_data = json.loads(registry.read_text(encoding="utf-8"))
    registry_data["releases"][0]["digest"] = "sha256:" + "c" * 64
    registry.write_text(json.dumps(registry_data), encoding="utf-8")
    with pytest.raises(SkillReleaseTampered, match="pinned"):
        verify_release(read_release(registry, "dsh-harness-tuning"), catalog)

    # A catalog that no longer matches its own digest is refused before use.
    tampered = json.loads(catalog.read_text(encoding="utf-8"))
    tampered["catalog_digest"] = "sha256:" + "d" * 64
    catalog.write_text(json.dumps(tampered), encoding="utf-8")
    with pytest.raises(SkillReleaseTampered, match="catalog digest"):
        load_catalog(catalog)
    assert pin.digest == "sha256:" + "a" * 64


def test_a24f_missing_release_blocks_dispatch(tmp_path):
    events = _skill_event_file(tmp_path)
    database = tmp_path / "missing.db"
    config = _config(
        tmp_path,
        database,
        sources={"local": {"kind": "file", "path": str(events), "workspace": "demo"}},
    )
    app = build_app(config)
    try:
        loop = Loop(app)
        stats = loop.pass_once()
        assert stats.dispatched == 0
        assert stats.errors == 1
        ticket = next(iter(loop.tickets.values()))
        assert "skill_release_" in (ticket.blocked_reason or "")
        kinds = [r.kind for r in app.store.since(None)]
        assert "capability_refused" in kinds
    finally:
        app.close()


def test_a24f_pinned_skill_dispatches_and_tamper_blocks(tmp_path):
    catalog, registry = _published(tmp_path)
    events = _skill_event_file(tmp_path)
    config = _config(
        tmp_path,
        tmp_path / "skill.db",
        sources={"local": {"kind": "file", "path": str(events), "workspace": "demo"}},
        skills={"releases": str(registry), "catalog": str(catalog)},
    )
    app = build_app(config)
    try:
        loop = Loop(app)
        stats = loop.pass_once()
        assert stats.dispatched == 1
        assert any(r.kind == "workflow_attempt" for r in app.store.since(None))
    finally:
        app.close()

    # Tamper after the successful pass: a fresh runtime must refuse.
    data = json.loads(registry.read_text(encoding="utf-8"))
    data["releases"][0]["digest"] = "sha256:" + "e" * 64
    registry.write_text(json.dumps(data), encoding="utf-8")
    tampered_config = _config(
        tmp_path,
        tmp_path / "tampered.db",
        sources={"local": {"kind": "file", "path": str(events), "workspace": "demo"}},
        skills={"releases": str(registry), "catalog": str(catalog)},
    )
    app2 = build_app(tampered_config)
    try:
        loop2 = Loop(app2)
        stats = loop2.pass_once()
        assert stats.dispatched == 0
        ticket = next(iter(loop2.tickets.values()))
        assert "skill_release_refused" in (ticket.blocked_reason or "")
    finally:
        app2.close()


# ---------------------------------------------------------------------------
# T-A24f-3: read-only card check reusing ingest/check_ids.py
# ---------------------------------------------------------------------------


def test_a24f_capability_cards_use_check_ids_without_writing(tmp_path):
    if not (Path(DEFAULT_MCP_ROOT) / "ingest" / "check_ids.py").is_file():
        pytest.fail(f"All_in_one_mcp tree not present at {DEFAULT_MCP_ROOT}")
    catalog = Path(DEFAULT_MCP_ROOT) / "data" / "catalog.jsonl"
    before = hashlib.sha256(catalog.read_bytes()).hexdigest()

    result = check_cards(
        capabilities_path=ROOT / "capabilities.toml",
        mcp_root=DEFAULT_MCP_ROOT,
    )

    assert catalog.is_file()
    assert hashlib.sha256(catalog.read_bytes()).hexdigest() == before
    assert result["wrote_catalog"] is False
    assert result["check_ids"] is not None
    assert result["check_ids_exit_code"] in (0, 1)
    assert (result["check_ids_exit_code"] == 0) == (result["pending_merge"] == [])
    missing = set(result["check_ids"].get("missing") or ())
    for card in result["pending_merge"]:
        assert set(card["missing_provider_ids"]) <= missing
