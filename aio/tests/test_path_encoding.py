"""CU-17：发布目录路径组件编码与旧快照读取兼容。"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

from core import digest as digests
from ingest import publish


def test_encode_component_idempotent_and_windows_safe(tmp_path):
    raw = "sha256:" + "ab" * 32
    encoded = publish.encode_component(raw)

    assert encoded == "sha256-" + "ab" * 32
    assert ":" not in encoded
    assert publish.encode_component(encoded) == encoded

    target = tmp_path / encoded
    target.mkdir()
    assert target.is_dir()


def test_legacy_colon_name_resolves_to_same_digest(tmp_path):
    canonical = "sha256:" + "cd" * 32
    encoded = publish.encode_component(canonical)

    # 读取侧把新名与旧名归一到同一个规范摘要。
    assert publish.digest_from_component(canonical) == canonical
    assert publish.digest_from_component(encoded) == canonical

    skill_id = "legacy-skill"
    # Windows NTFS 不能建含 ':' 的名字；WSL 创建的旧目录在 Windows 侧显示为 U+F03A。
    legacy_component = canonical if os.name != "nt" else canonical.replace(":", "\uf03a")
    snapshots = publish.published_dir(tmp_path) / skill_id
    snapshots.mkdir(parents=True)
    legacy_snapshot = snapshots / legacy_component
    legacy_snapshot.mkdir()
    (legacy_snapshot / "SKILL.md").write_text("legacy body\n", encoding="utf-8")

    manifests = publish.manifests_dir(tmp_path) / skill_id
    manifests.mkdir(parents=True)
    manifest = digests.manifest_of(legacy_snapshot)
    (manifests / f"{legacy_component}.json").write_text(
        json.dumps(manifest, ensure_ascii=False), encoding="utf-8"
    )

    resolved = publish.resolve(tmp_path, skill_id, canonical)
    assert resolved["skill_digest"] == canonical
    assert Path(resolved["path"]).name == legacy_component
    assert canonical in publish._available(tmp_path, skill_id)

    # 先试新再试旧：两种目录/清单同时存在时优先解析到新名字。
    new_snapshot = snapshots / encoded
    shutil.copytree(legacy_snapshot, new_snapshot)
    shutil.copyfile(manifests / f"{legacy_component}.json", manifests / f"{encoded}.json")

    preferred = publish.resolve(tmp_path, skill_id, canonical)
    assert preferred["skill_digest"] == canonical
    assert Path(preferred["path"]).name == encoded
    assert Path(preferred["manifest"]).name == f"{encoded}.json"
    assert publish.resolve(tmp_path, skill_id, encoded)["skill_digest"] == canonical
