"""A11 三条验收：旧任务拿 v1；不存在的 digest 报版本失效；dsh 加载可追溯。"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from app.main import build_gateway
from core.errors import SNAPSHOT_TAMPERED, VERSION_EXPIRED
from ingest import publish

SKILL_ID = "pilot-skill"
USE_WHEN = "发布试点技能，验证版本锁定与快照回读"


def _write_skill(root, body: str) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "SKILL.md").write_text(body, encoding="utf-8")
    (root / "references").mkdir(exist_ok=True)
    (root / "references" / "dep.md").write_text("dependency body\n", encoding="utf-8")


def _catalog(tmp_path):
    path = tmp_path / "catalog.jsonl"
    entry = {
        "id": f"skill:{SKILL_ID}",
        "kind": "skill",
        "name": SKILL_ID,
        "version": "0.0.1-git",
        "status": "promoted",
        "use_when": USE_WHEN,
        "not_for": [],
        "description": USE_WHEN,
        "files": ["references/dep.md"],
        "tools": [],
        "exec_ref": {"adapter": "skill_dir", "root": "/nonexistent", "dir": SKILL_ID},
    }
    path.write_text(json.dumps(entry, ensure_ascii=False) + "\n", encoding="utf-8")
    return path


def _gateway(tmp_path, skills_dir):
    config = tmp_path / "config.yaml"
    config.write_text(
        "retrieval:\n"
        "  k: 3\n"
        "  dense_threshold_ok: 0.0\n"
        "  dense_threshold_partial: 0.0\n"
        "skills:\n"
        "  roots: []\n",
        encoding="utf-8",
    )
    return build_gateway(
        config_path=config,
        catalog_path=_catalog(tmp_path),
        gaps_path=tmp_path / "gaps.db",
        encoder_mode="hashing",
        availability_path=None,
        skills_dir=skills_dir,
    )


def _publish_v1(tmp_path, skills_dir, body: str = "version one\n") -> dict:
    source = tmp_path / "hermes" / SKILL_ID
    _write_skill(source, body)
    candidate = publish.make_candidate(
        source,
        skills_dir,
        skill_id=SKILL_ID,
        hosts=["dsh"],
        scope=["read:SKILL.md", "read:references/dep.md"],
        evidence=["tests/test_skill_publish.py"],
        display_version="0.0.1-git",
    )
    return publish.publish(candidate["candidate"], skills_dir, apply=True)


def _selected(gateway) -> dict:
    outcome = gateway.search(USE_WHEN, k=3)
    assert outcome.failure is None, outcome.failure
    candidate = next(item for item in outcome.data["candidates"] if item["name"] == SKILL_ID)
    return candidate


def test_old_task_keeps_v1_after_v2_publish(tmp_path):
    skills_dir = tmp_path / "skills"
    v1 = _publish_v1(tmp_path, skills_dir)
    gateway = _gateway(tmp_path, skills_dir)

    picked_v1 = _selected(gateway)
    assert picked_v1["skill_digest"] == v1["skill_digest"]
    assert picked_v1["catalog_digest"] == v1["after_catalog_digest"]
    old_task = gateway.call(
        SKILL_ID,
        skill_digest=picked_v1["skill_digest"],
        catalog_digest=picked_v1["catalog_digest"],
        caller="old-task",
    )
    assert old_task.ok, old_task.failure
    assert "version one" in old_task.output

    # 编辑：从已发布的 v1 快照复制候选，改正文后发布 v2。
    candidate = publish.make_candidate(
        v1["snapshot"],
        skills_dir,
        skill_id=SKILL_ID,
        base_digest=v1["skill_digest"],
        hosts=["dsh"],
        scope=["read:SKILL.md", "read:references/dep.md"],
        display_version="0.0.1-git",
    )
    Path(candidate["candidate"], "SKILL.md").write_text("version two\n", encoding="utf-8")
    v2 = publish.publish(candidate["candidate"], skills_dir, apply=True)
    assert v2["skill_digest"] != v1["skill_digest"]

    # 旧任务带着 v1 的 digest 回来，仍从 v1 快照读，不会静默换成 v2。
    still_v1 = gateway.call(
        SKILL_ID,
        skill_digest=picked_v1["skill_digest"],
        catalog_digest=picked_v1["catalog_digest"],
        caller="old-task",
    )
    assert still_v1.ok, still_v1.failure
    assert "version one" in still_v1.output
    assert "version two" not in still_v1.output

    # 新任务重新 search 才拿到 v2。
    fresh = _gateway(tmp_path, skills_dir)
    picked_v2 = _selected(fresh)
    assert picked_v2["skill_digest"] == v2["skill_digest"]
    new_task = fresh.call(
        SKILL_ID,
        skill_digest=picked_v2["skill_digest"],
        catalog_digest=picked_v2["catalog_digest"],
        caller="new-task",
    )
    assert new_task.ok, new_task.failure
    assert "version two" in new_task.output


def test_unknown_digest_reports_version_expired(tmp_path):
    skills_dir = tmp_path / "skills"
    v1 = _publish_v1(tmp_path, skills_dir)
    gateway = _gateway(tmp_path, skills_dir)
    picked = _selected(gateway)

    missing = gateway.call(
        SKILL_ID,
        skill_digest="sha256:" + "0" * 64,
        catalog_digest=picked["catalog_digest"],
        caller="task",
    )
    assert not missing.ok
    assert missing.failure.code == VERSION_EXPIRED
    assert missing.failure.detail["requested"] == "sha256:" + "0" * 64
    assert v1["skill_digest"] in missing.failure.detail["available"]
    assert missing.output == ""  # 不许回退成 v1 正文
    assert "版本已失效" in missing.failure.message

    # 连 digest 都不带：同样显式报失效，要求重新选择。
    no_digest = gateway.call(SKILL_ID, caller="task")
    assert not no_digest.ok and no_digest.failure.code == VERSION_EXPIRED

    # catalog_digest 不存在：整体发布目录版本失效。
    bad_catalog = gateway.call(
        SKILL_ID,
        skill_digest=picked["skill_digest"],
        catalog_digest="sha256:" + "1" * 64,
        caller="task",
    )
    assert not bad_catalog.ok and bad_catalog.failure.code == VERSION_EXPIRED


def test_dsh_load_traceable_without_hermes(tmp_path):
    skills_dir = tmp_path / "skills"
    v1 = _publish_v1(tmp_path, skills_dir)
    gateway = _gateway(tmp_path, skills_dir)
    picked = _selected(gateway)

    outcome = gateway.call(
        SKILL_ID,
        skill_digest=picked["skill_digest"],
        catalog_digest=picked["catalog_digest"],
        caller="dsh",
        session="dsh-sess-7",
    )
    assert outcome.ok, outcome.failure

    events = publish.read_events(skills_dir, skill_id=SKILL_ID, kind="loading")
    assert len(events) == 1
    event = events[0]
    assert event["caller"] == "dsh"
    assert event["session"] == "dsh-sess-7"
    assert event["skill_id"] == SKILL_ID
    assert event["skill_digest"] == v1["skill_digest"]
    assert event["catalog_digest"] == picked["catalog_digest"]
    assert event["result"] == "ok"
    assert event["event_id"].startswith("evt_")

    # 宿主验收后追加 outcome；加载成功不等于任务成功。
    accepted = publish.record_outcome(skills_dir, event["event_id"], "accepted", detail="dsh 侧验收通过")
    assert accepted["ref_event_id"] == event["event_id"]
    assert any(
        item.get("type") == "outcome" and item.get("ref_event_id") == event["event_id"]
        for item in publish.read_events(skills_dir)
    )

    usage = publish.usage_summary(skills_dir, SKILL_ID)
    assert usage["loads"] == 1
    assert usage["callers"] == {"dsh": 1}
    # Hermes 本地使用账为 0 也不能据此归档：共享加载事件已经证明有人在用。
    guard = publish.archive_guard(skills_dir, SKILL_ID, hermes_usage=0)
    assert guard["archive"] is False
    assert "不得因本地统计盲区被误归档" in guard["reason"]


def test_stale_baseline_and_permission_expansion_rejected(tmp_path):
    skills_dir = tmp_path / "skills"
    v1 = _publish_v1(tmp_path, skills_dir)

    # 基于 v1 发布 v2 后，另一份仍基于 v1 的候选必须重新合并，不能最后写入者赢。
    first = publish.make_candidate(
        v1["snapshot"], skills_dir, skill_id=SKILL_ID, base_digest=v1["skill_digest"],
        hosts=["dsh"], scope=["read:SKILL.md", "read:references/dep.md"],
    )
    Path(first["candidate"], "SKILL.md").write_text("version two\n", encoding="utf-8")
    v2 = publish.publish(first["candidate"], skills_dir, apply=True)

    stale = publish.make_candidate(
        v1["snapshot"], skills_dir, skill_id=SKILL_ID, base_digest=v1["skill_digest"],
        hosts=["dsh"], scope=["read:SKILL.md", "read:references/dep.md"],
    )
    Path(stale["candidate"], "SKILL.md").write_text("another version\n", encoding="utf-8")
    with pytest.raises(publish.PublishError, match="过期基线"):
        publish.publish(stale["candidate"], skills_dir, apply=True)

    # 同一基线上扩大 host / scope → 拒绝并报告差异。
    expanding = publish.make_candidate(
        v1["snapshot"],
        skills_dir,
        skill_id=SKILL_ID,
        base_digest=v2["skill_digest"],
        hosts=["dsh", "new-host"],
        scope=["read:SKILL.md", "write:everything"],
    )
    with pytest.raises(publish.PublishError, match="扩大了权限"):
        publish.publish(expanding["candidate"], skills_dir, apply=True)


def test_tampered_snapshot_is_rejected(tmp_path):
    skills_dir = tmp_path / "skills"
    v1 = _publish_v1(tmp_path, skills_dir)
    gateway = _gateway(tmp_path, skills_dir)
    picked = _selected(gateway)

    snapshot = Path(v1["snapshot"]) / "SKILL.md"
    os.chmod(snapshot, 0o644)
    snapshot.write_text("tampered body\n", encoding="utf-8")

    outcome = gateway.call(
        SKILL_ID,
        skill_digest=picked["skill_digest"],
        catalog_digest=picked["catalog_digest"],
        caller="task",
    )
    assert not outcome.ok
    assert outcome.failure.code == SNAPSHOT_TAMPERED
    assert outcome.output == ""
    assert outcome.failure.detail["problems"][0]["path"] == "SKILL.md"
