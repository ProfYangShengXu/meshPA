"""A10 · MCP 目录质量：差异报告 / availability / gaps / 原子切换。

覆盖工单验收：
* T-A10-1 扫描根失联 → 不批量移除，报错；
* T-A10-2 同名两文件 → 报告冲突，不按先扫到的归属；
* T-A10-3 逐 tool 探活 → ready/unknown/unavailable 分布。

全部用例只碰 tmp_path，不读写真实 catalog / gaps.db。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from core.errors import INVALID_ARGS, NOT_AVAILABLE, exec_failed, invalid_args
from core.models import Entry, ExecutionResult
from ingest import availability as av
from ingest import diff as diff_mod
from ingest import switch as switch_mod
from ingest.check_ids import load_catalog_records
from ingest.discover import DiscoverResult, discover_skills
from ingest.gaps import GapLedger, classify_call_failure
from search.index import HashingEncoder, HybridIndex


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _write_skill(root, dirname: str, name: str, desc: str = "做一件测试事情时用", body: str = "正文") -> None:
    target = root / dirname
    target.mkdir(parents=True, exist_ok=True)
    (target / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {desc}\n---\n{body}\n", encoding="utf-8"
    )


def _record(ident: str, kind: str, *, root=None, directory: str | None = None, **extra):
    record = {
        "id": ident,
        "kind": kind,
        "name": ident.split(":", 1)[1],
        "version": "1.0.0",
        "status": "promoted",
        "use_when": "需要测试时",
        "not_for": [],
        "exec_ref": {},
    }
    if root is not None:
        record["exec_ref"] = {
            "adapter": "skill_dir",
            "root": str(root),
            "dir": directory or ident.split(":", 1)[1],
        }
        record["files"] = []
        record["tools"] = []
    record.update(extra)
    return record


def _write_catalog(path, records) -> None:
    path.write_text(
        "\n".join(json.dumps(record, ensure_ascii=False) for record in records) + "\n",
        encoding="utf-8",
    )


def _tool(name: str, exec_ref: dict, **extra) -> Entry:
    return Entry(
        id=f"tool:{name}",
        kind="tool",
        name=name,
        status="promoted",
        use_when=f"需要执行 {name} 这类操作时",
        exec_ref=exec_ref,
        **extra,
    )


# ---------------------------------------------------------------------------
# T-A10-1 扫描根失联
# ---------------------------------------------------------------------------


def test_diff_root_offline_protects_disappeared_and_errors(tmp_path, capsys):
    missing = tmp_path / "missing-skills"
    catalog = tmp_path / "catalog.jsonl"
    published = [_record("skill:stale", "skill", root=missing, directory="stale")]
    _write_catalog(catalog, published)
    before = catalog.read_bytes()

    scan = discover_skills([missing])
    assert scan.offline_roots == [str(missing)]

    report = diff_mod.build_report(published, [], scan)
    assert report["root_error"] is True
    assert report["disappeared"] == []
    assert [item["id"] for item in report["protected"]] == ["skill:stale"]
    assert report["protected"][0]["reason"] == "scan_root_offline"

    rc = diff_mod.main(["--catalog", str(catalog), "--root", str(missing), "--no-tools"])
    captured = capsys.readouterr()
    assert rc == 2
    assert "扫描根失联" in captured.err
    assert "受保护" in captured.out
    # 差异报告只读：catalog 一个字节都没变。
    assert catalog.read_bytes() == before


# ---------------------------------------------------------------------------
# T-A10-2 同名冲突
# ---------------------------------------------------------------------------


def test_same_name_conflict_reports_both_paths(tmp_path, capsys):
    root = tmp_path / "skills"
    _write_skill(root, "a", "dupe")
    _write_skill(root, "b", "dupe")

    scan = discover_skills([root])
    assert len(scan.conflicts) == 1
    conflict = scan.conflicts[0]
    assert conflict.skill_id == "skill:dupe"
    assert len(conflict.paths) == 2
    # 冲突条目不进候选，不能按先扫到的归属。
    assert scan.entries == []

    report = diff_mod.build_report([], [], scan)
    assert [item["id"] for item in report["conflicts"]] == ["skill:dupe"]
    assert "skill:dupe" not in report["added"]

    catalog = tmp_path / "catalog.jsonl"
    catalog.write_text("", encoding="utf-8")
    rc = diff_mod.main(["--catalog", str(catalog), "--root", str(root), "--no-tools"])
    captured = capsys.readouterr()
    assert rc == 0
    assert "同名冲突" in captured.out


# ---------------------------------------------------------------------------
# 差异报告：新增 / 消失 / 元数据 / 路径迁移
# ---------------------------------------------------------------------------


def test_diff_reports_added_disappeared_and_metadata(tmp_path):
    root = tmp_path / "skills"
    published = [
        _record("skill:keep", "skill", root=root, directory="keep"),
        _record("skill:gone", "skill", root=root, directory="gone"),
    ]
    candidate = [
        Entry(
            id="skill:keep",
            kind="skill",
            name="keep",
            version="2.0.0",
            status="promoted",
            use_when="换成新的用法描述时",
            files=[],
            tools=[],
            exec_ref={"adapter": "skill_dir", "root": str(root), "dir": "keep"},
        )
    ]
    scan = DiscoverResult(entries=candidate, roots={str(root): "online"})
    report = diff_mod.build_report(published, candidate, scan)

    assert report["disappeared"] == ["skill:gone"]
    assert report["added"] == []
    changed = {item["id"]: item["changes"] for item in report["metadata_changed"]}
    assert "version" in changed["skill:keep"]
    assert "use_when" in changed["skill:keep"]
    assert report["path_moved"] == []


def test_diff_reports_path_migration(tmp_path):
    old_root = tmp_path / "old"
    new_root = tmp_path / "new"
    published = [_record("skill:move", "skill", root=old_root, directory="move")]
    candidate = [
        Entry(
            id="skill:move",
            kind="skill",
            name="move",
            status="promoted",
            use_when="需要测试时",
            files=[],
            tools=[],
            exec_ref={"adapter": "skill_dir", "root": str(new_root), "dir": "move"},
        )
    ]
    scan = DiscoverResult(entries=candidate, roots={str(new_root): "online"})
    report = diff_mod.build_report(published, candidate, scan)
    assert [item["id"] for item in report["path_moved"]] == ["skill:move"]
    # 老根没扫到 → 已发布条目不算消失。
    assert report["disappeared"] == []


# ---------------------------------------------------------------------------
# T-A10-3 availability
# ---------------------------------------------------------------------------


def test_probe_unknown_is_explicit_not_ready():
    tool = _tool("x", {"adapter": "mcp_stdio"})
    record = av.probe_entry(tool, no_probe=True)
    assert record["availability"] == av.UNKNOWN
    assert "未验证" in record["reason"]
    assert record["probe"] == "none"


def test_probe_unknown_adapter_is_unknown():
    tool = _tool("mystery", {"adapter": "some_future_adapter"})
    record = av.probe_entry(tool)
    assert record["availability"] == av.UNKNOWN
    assert "没有为 adapter" in record["reason"]


def test_probe_cli_unavailable_and_ready():
    missing = _tool("missing", {"adapter": "cli", "command": "definitely-not-a-real-binary-a10"})
    assert av.probe_entry(missing)["availability"] == av.UNAVAILABLE

    ready = _tool("py", {"adapter": "cli", "command": "{python}"})
    record = av.probe_entry(ready)
    assert record["availability"] == av.READY
    assert record["probe"] == "cli.resolve"


def test_probe_catalog_distribution_and_snapshot_roundtrip(tmp_path):
    tools = [
        _tool("a", {"adapter": "cli", "command": "{python}"}),
        _tool("b", {"adapter": "cli", "command": "definitely-not-a-real-binary-a10"}),
        _tool("c", {"adapter": "mcp_stdio"}),
    ]
    snapshot = av.probe_catalog(tools, no_probe=True)
    assert snapshot["distribution"]["unknown"] == 3
    assert snapshot["distribution"]["ready"] == 0
    assert all(record["reason"] for record in snapshot["entries"].values())

    path = tmp_path / "availability.json"
    path.write_text(json.dumps(snapshot, ensure_ascii=False), encoding="utf-8")
    loaded = av.load_snapshot(path)
    assert set(loaded) == {"tool:a", "tool:b", "tool:c"}

    broken = tmp_path / "broken.json"
    broken.write_text(
        json.dumps({"entries": {"tool:x": {"availability": "unknown"}}}), encoding="utf-8"
    )
    with pytest.raises(ValueError, match="unknown 却没写 reason"):
        av.load_snapshot(broken)


def test_unavailable_excluded_from_default_candidates_and_unknown_labelled():
    ready = _tool("alpha", {"adapter": "cli", "command": "git"}, availability="ready")
    unknown = _tool("beta", {"adapter": "cli", "command": "git"}, availability="unknown")
    unavailable = _tool("gamma", {"adapter": "cli", "command": "git"}, availability="unavailable")
    index = HybridIndex([ready, unknown, unavailable], HashingEncoder(), {})

    names = [entry.name for entry in index.entries]
    assert "gamma" not in names
    assert names == ["alpha", "beta"]

    assert "availability" not in index._candidate(ready).to_dict()
    assert index._candidate(unknown).to_dict()["availability"] == "unknown"


def test_unknown_snapshot_overlay_and_runtime_refusal(tmp_path):
    from app.main import Gateway, JsonlCatalog

    catalog_path = tmp_path / "catalog.jsonl"
    _write_catalog(
        catalog_path,
        [
            {"id": "tool:u", "kind": "tool", "name": "u", "status": "promoted"},
            {"id": "tool:k", "kind": "tool", "name": "k", "status": "promoted"},
        ],
    )
    catalog = JsonlCatalog(
        catalog_path,
        availability={
            "tool:u": {
                "availability": "unavailable",
                "probe": "stdio.handshake",
                "reason": "服务模块不存在",
                "checked_at": "2026-01-01T00:00:00Z",
            }
        },
    )

    class _Index:
        def nearest(self, *_args, **_kwargs):
            return []

    class _Adapters:
        def invoke(self, entry, arguments, file_path=None):
            return ExecutionResult(True, output=f"{entry.id} ok")

    ledger = GapLedger(tmp_path / "gaps.db")
    gateway = Gateway(catalog, _Index(), _Adapters(), ledger, {})

    refused = gateway.call("tool:u")
    assert not refused.ok
    assert refused.failure.code == NOT_AVAILABLE
    assert ledger.count_events("call_failed") == 1
    assert ledger.stats()["by_category"]["service_offline"] == 1

    # unknown 仍然放行（调用是验证它的唯一手段），但 search 回包会标 unknown。
    allowed = gateway.call("tool:k")
    assert allowed.ok


# ---------------------------------------------------------------------------
# gaps：选错 / 调用失败 / 验收失败
# ---------------------------------------------------------------------------


def test_gap_events_record_three_new_categories(tmp_path):
    ledger = GapLedger(tmp_path / "gaps.db")
    ledger.record_event("wrong_selection", "description_mismatch", query_id="q1", entry_id="tool:a")
    ledger.record_event("call_failed", "service_offline", query_id="q1", entry_id="tool:b")
    ledger.record_event("acceptance_failed", "bad_artifact", query_id="q1", entry_id="tool:c")

    stats = ledger.stats()
    assert stats["events_total"] == 3
    assert stats["by_event"] == {
        "acceptance_failed": 1,
        "call_failed": 1,
        "wrong_selection": 1,
    }
    assert stats["by_category"]["bad_artifact"] == 1
    assert stats["by_traffic"]["real"] == 3

    with pytest.raises(ValueError):
        ledger.record_event("not_an_event", "unknown")


def test_classify_call_failure_maps_to_gap_categories():
    assert classify_call_failure(invalid_args("p", "string", "int")) == ("call_failed", "bad_args")
    assert classify_call_failure(exec_failed("connect", "refused")) == ("call_failed", "service_offline")
    assert classify_call_failure(exec_failed("timeout", "slow")) == ("call_failed", "service_offline")
    assert classify_call_failure(exec_failed("call", "tool error")) == ("call_failed", "bad_artifact")


# ---------------------------------------------------------------------------
# 目录切换：快照 + 原子替换 + 回滚
# ---------------------------------------------------------------------------


def test_switch_apply_keeps_previous_snapshot_and_rolls_back(tmp_path):
    catalog = tmp_path / "catalog.jsonl"
    _write_catalog(
        catalog,
        [
            {"id": "tool:a", "kind": "tool", "name": "a", "status": "promoted"},
            {"id": "tool:b", "kind": "tool", "name": "b", "status": "promoted"},
        ],
    )
    before = catalog.read_bytes()
    entries = [Entry(id=f"tool:{name}", kind="tool", name=name, status="promoted") for name in ("a", "b", "c")]

    plan = switch_mod.plan_switch(catalog, entries)
    assert plan["added"] == ["tool:c"]
    assert plan["removed"] == []

    result = switch_mod.apply_switch(plan, entries, snapshot_dir=tmp_path / "snapshots")
    snapshot = Path(result["snapshot"])
    assert snapshot.is_file()
    assert snapshot.read_bytes() == before
    assert switch_mod.sha256_file(snapshot) == plan["before_digest"]
    assert result["after_digest"] == plan["candidate_digest"]
    assert {record["id"] for record in load_catalog_records(catalog)} == {"tool:a", "tool:b", "tool:c"}

    switch_mod.rollback(catalog, snapshot)
    assert catalog.read_bytes() == before


def test_switch_refuses_removal_without_flag(tmp_path):
    catalog = tmp_path / "catalog.jsonl"
    _write_catalog(
        catalog,
        [
            {"id": "tool:a", "kind": "tool", "name": "a", "status": "promoted"},
            {"id": "tool:b", "kind": "tool", "name": "b", "status": "promoted"},
        ],
    )
    before = catalog.read_bytes()
    entries = [Entry(id="tool:a", kind="tool", name="a", status="promoted")]
    plan = switch_mod.plan_switch(catalog, entries)
    assert plan["removed"] == ["tool:b"]

    with pytest.raises(switch_mod.SwitchError, match="禁止静默移除"):
        switch_mod.apply_switch(plan, entries, snapshot_dir=tmp_path / "snapshots")
    assert catalog.read_bytes() == before


def test_switch_refuses_offline_root(tmp_path, capsys):
    catalog = tmp_path / "catalog.jsonl"
    catalog.write_text("", encoding="utf-8")
    missing = tmp_path / "missing"
    rc = switch_mod.main(["--catalog", str(catalog), "--root", str(missing)])
    captured = capsys.readouterr()
    assert rc == 2
    assert "扫描根失联" in captured.err
    assert catalog.read_bytes() == b""
