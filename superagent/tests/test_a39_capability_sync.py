"""A39: superagent↔AIO capability-table sync.

``scripts/sync_capabilities.py`` reads All_in_one_mcp's
``data/capability_objects.toml`` (read-only) and appends missing
``[[capability]]`` rows to superagent's ``capabilities.toml`` without touching
the original eight rows.

Covered here:
  a) after sync, AIO capability_id ⊆ superagent capability ids (0 missing)
  b) reverse: no superagent id unknown to AIO (only an explicit empty whitelist)
  c) sync only reads AIO, and --write is idempotent
  d) build/doctor with AIO objects + synced table have no
     PROFILE_UNKNOWN_CAPABILITY
  e) the original eight entries keep their exact baseline fields
"""

from __future__ import annotations

import os
import sys
import tomllib
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
CAPS = ROOT / "capabilities.toml"

from scripts import sync_capabilities as sync_script  # noqa: E402
from xys_superagent.adapters.capabilities_toml import load_capabilities  # noqa: E402
from xys_superagent.app.build import build_app  # noqa: E402
from xys_superagent.app.cli import main as cli_main  # noqa: E402

#: Superagent ids that may intentionally be absent from AIO; empty means none.
EXTRA_WHITELIST: dict[str, str] = {}

#: Snapshot of the eight existing entries before CU-35 (parsed TOML values).
BASELINE_EIGHT: list[dict[str, Any]] = [
    {
        "id": "repo.edit-tests",
        "name": "仓库内改码并跑测试",
        "when": "需要在一个仓库里改代码，且必须证明改完测试是绿的",
        "inputs": ["repo_path", "goal"],
        "outputs": ["diff", "test_report"],
        "provider": "skill:dsh-harness-tuning",
        "cost": "medium",
        "evidence": "测试全绿的输出 + 改动的文件清单",
        "kind": "skill",
        "side_effect": "write",
        "deps": ["skill:agent-harness-and-memory"],
        "version_summary": "rev1",
    },
    {
        "id": "phone.ui.send",
        "name": "手机界面操作",
        "when": "需要在手机上点/输入/滑动，并验证结果",
        "inputs": ["chat", "text"],
        "outputs": ["msg_id", "evidence"],
        "provider": "mcp:pocketnode-semantic",
        "cost": "medium",
        "evidence": "dump 里出现该文本的节点",
        "kind": "mcp",
        "side_effect": "write",
        "deps": [],
        "version_summary": "rev1",
    },
    {
        "id": "repo.read-file",
        "name": "读取仓库文件",
        "when": "需要读取工作区里的一个文本文件内容时",
        "inputs": ["path"],
        "outputs": ["text"],
        "provider": "tool:file.read",
        "cost": "low",
        "evidence": "返回文本与 path 对应；空正文也算一条可核对的读数",
        "kind": "tool",
        "side_effect": "read",
        "deps": [],
        "version_summary": "rev1",
    },
    {
        "id": "repo.write-csv",
        "name": "写出一个表格文件",
        "when": "需要把二维数据写到工作区的一个 CSV 文件时",
        "inputs": ["path", "rows"],
        "outputs": ["path"],
        "provider": "tool:csv.write",
        "cost": "low",
        "evidence": "文件存在且行数/列顺序与输入一致",
        "kind": "tool",
        "side_effect": "write",
        "deps": [],
        "version_summary": "rev1",
    },
    {
        "id": "repo.run-shell",
        "name": "在工作区跑一条命令",
        "when": "需要在工作区执行命令并取回 stdout 时",
        "inputs": ["cmd"],
        "outputs": ["stdout"],
        "provider": "tool:shell.run",
        "cost": "medium",
        "evidence": "退出码与 stdout 原样记录",
        "kind": "tool",
        "side_effect": "write",
        "deps": [],
        "version_summary": "rev1",
    },
    {
        "id": "art.pixel-render",
        "name": "像素精灵生成",
        "when": "需要按像素网格生成一个小尺寸精灵或图标时",
        "inputs": ["brief", "size"],
        "outputs": ["png", "script"],
        "provider": "skill:pixel-art",
        "cost": "medium",
        "evidence": "PNG 尺寸与脚本可重跑；像素网格无插值",
        "kind": "skill",
        "side_effect": "read",
        "deps": [],
        "version_summary": "rev1",
    },
    {
        "id": "art.ui-mock",
        "name": "UI 面板样稿",
        "when": "需要交付一张可截图评审的单文件 HTML UI 样稿时",
        "inputs": ["brief"],
        "outputs": ["html"],
        "provider": "skill:ui-mock-delivery-loop",
        "cost": "medium",
        "evidence": "HTML 可打开，含静态区与动态留白槽",
        "kind": "skill",
        "side_effect": "read",
        "deps": [],
        "version_summary": "rev1",
    },
    {
        "id": "web.fetch-page",
        "name": "抓取一个网页正文",
        "when": "需要读取一个公开网页的正文并保留来源 URL 时",
        "inputs": ["url"],
        "outputs": ["text"],
        "provider": "tool:web.fetch",
        "cost": "low",
        "evidence": "返回正文与 url 对应，保留抓取时间",
        "kind": "tool",
        "side_effect": "read",
        "deps": [],
        "version_summary": "rev1",
    },
]


def _aio_objects() -> Path:
    candidates = [
        os.environ.get("AIO_CAPABILITY_OBJECTS", ""),
        os.environ.get("CAPABILITY_OBJECTS", ""),
        "C:/Users/45140/OneDrive/Desktop/code/All_in_one_mcp/data/capability_objects.toml",
        "/mnt/c/Users/45140/OneDrive/Desktop/code/All_in_one_mcp/data/capability_objects.toml",
        "D:/aio_a32/data/capability_objects.toml",
        "/mnt/d/aio_a32/data/capability_objects.toml",
    ]
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return Path(candidate)
    pytest.fail("AIO capability_objects.toml not found (set AIO_CAPABILITY_OBJECTS)")


def _aio_catalog(objects: Path) -> Path | None:
    sibling = objects.parent / "skills" / "index" / "catalog.json"
    if sibling.is_file():
        return sibling
    fallback = objects.parent / "catalog.jsonl"
    return fallback if fallback.is_file() else None


def _posix(path: Path | str) -> str:
    return str(path).replace("\\", "/")


def _toml_string(value: str) -> str:
    return sync_script._toml_value(value)


def _read_caps(path: Path) -> list[dict[str, Any]]:
    with path.open("rb") as handle:
        return tomllib.load(handle)["capability"]


# ---------------------------------------------------------------------------
# a) AIO capability_id ⊆ superagent ids
# ---------------------------------------------------------------------------


def test_a39_after_sync_aio_capability_ids_are_all_in_superagent():
    objects = _aio_objects()
    aio_ids = [item.capability_id for item in sync_script.load_aio_capabilities(objects)]
    table = load_capabilities(CAPS)
    missing = sorted(set(aio_ids) - table.ids)
    assert missing == [], f"AIO capability ids missing from capabilities.toml: {missing}"
    assert len(aio_ids) == 30, f"expected 30 AIO capability ids, got {len(aio_ids)}"


# ---------------------------------------------------------------------------
# b) reverse: no superagent id unknown to AIO (except explicit whitelist)
# ---------------------------------------------------------------------------


def test_a39_superagent_has_no_unknown_extra_capability_ids():
    objects = _aio_objects()
    aio_ids = {item.capability_id for item in sync_script.load_aio_capabilities(objects)}
    table = load_capabilities(CAPS)
    extras = sorted(capability_id for capability_id in table.ids if capability_id not in aio_ids)
    unexplained = [capability_id for capability_id in extras if capability_id not in EXTRA_WHITELIST]
    assert unexplained == [], (
        "superagent capabilities unknown to AIO and not in EXTRA_WHITELIST "
        f"(each entry needs a written reason): {unexplained}"
    )
    for capability_id in EXTRA_WHITELIST:
        assert EXTRA_WHITELIST[capability_id].strip(), capability_id


# ---------------------------------------------------------------------------
# c) sync only reads AIO, --write is idempotent
# ---------------------------------------------------------------------------


def test_a39_sync_only_reads_aio_and_write_is_idempotent(tmp_path, capsys):
    objects = _aio_objects()
    target = tmp_path / "capabilities.toml"
    # A valid table with one row; syncing must append the other 29 AIO ids.
    target.write_text(
        "\n".join(
            [
                "[[capability]]",
                'id = "repo.read-file"',
                'name = "读取仓库文件"',
                'when = "需要读取工作区里的一个文本文件内容时"',
                'inputs = ["path"]',
                'outputs = ["text"]',
                'provider = "tool:file.read"',
                'cost = "low"',
                'evidence = "返回文本与 path 对应；空正文也算一条可核对的读数"',
                'kind = "tool"',
                'side_effect = "read"',
                "deps = []",
                'version_summary = "rev1"',
                "",
            ]
        ),
        encoding="utf-8",
    )
    before_aio_bytes = objects.read_bytes()
    before_aio_stat = objects.stat()
    before_target = target.read_bytes()

    # Dry run: reports missing, writes neither file.
    assert sync_script.main(["--objects", str(objects), "--target", str(target)]) == 0
    assert target.read_bytes() == before_target
    assert objects.read_bytes() == before_aio_bytes
    assert "missing: 29" in capsys.readouterr().out

    # First write: appends missing rows.
    assert (
        sync_script.main(["--objects", str(objects), "--target", str(target), "--write"]) == 0
    )
    after_first = target.read_bytes()
    assert after_first != before_target
    assert "written: 29 entries appended" in capsys.readouterr().out
    assert objects.read_bytes() == before_aio_bytes
    after_aio_stat = objects.stat()
    assert after_aio_stat.st_size == before_aio_stat.st_size
    assert after_aio_stat.st_mtime_ns == before_aio_stat.st_mtime_ns
    assert not objects.with_name(objects.name + ".tmp").exists()

    # Second write: nothing missing, file byte-identical.
    assert (
        sync_script.main(["--objects", str(objects), "--target", str(target), "--write"]) == 0
    )
    assert target.read_bytes() == after_first
    assert "missing: 0" in capsys.readouterr().out
    assert len(_read_caps(target)) == 30


# ---------------------------------------------------------------------------
# d) build/doctor with AIO objects + synced table stay free of unknown profiles
# ---------------------------------------------------------------------------


def _doctor_config(tmp_path: Path, objects: Path) -> Path:
    catalog = _aio_catalog(objects)
    lines = [
        "[app]",
        f"database = {_toml_string(_posix(tmp_path / 'doctor.db'))}",
        "batch_size = 10",
        "",
        "[policy]",
        'allowed_people = ["alice"]',
        'allowed_actions = ["read", "write", "test"]',
        "max_rounds = 3",
        "",
        "[sources.local]",
        'kind = "file"',
        f"path = {_toml_string(_posix(ROOT / 'examples' / 'events.jsonl'))}",
        f"workspace = {_toml_string(_posix(tmp_path))}",
        "",
        "[executor]",
        'kind = "cli"',
        f"command = [{_toml_string(_posix(sys.executable))}, \"-c\", \"print('accepted')\"]",
        "",
        "[profiles]",
        f"objects = {_toml_string(_posix(objects))}",
        'default = "coding"',
    ]
    if catalog is not None:
        lines.append(f"catalog = {_toml_string(_posix(catalog))}")
    path = tmp_path / "doctor.toml"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def test_a39_build_and_lease_all_aio_profiles_without_unknown_capability(tmp_path):
    objects = _aio_objects()
    catalog = _aio_catalog(objects)
    cfg: dict[str, Any] = {
        "app": {"database": _posix(tmp_path / "build.db"), "batch_size": 10},
        "policy": {
            "allowed_people": ["alice"],
            "allowed_actions": ["read", "write", "test"],
            "allowed_scope_roots": [_posix(ROOT)],
            "default_scope_paths": ["."],
            "max_rounds": 2,
        },
        "sources": {
            "local": {
                "kind": "file",
                "path": _posix(ROOT / "examples" / "events.jsonl"),
                "workspace": _posix(tmp_path),
            }
        },
        "executor": {
            "kind": "cli",
            "command": [sys.executable, "-c", "print('accepted')"],
        },
        "profiles": {
            "objects": _posix(objects),
            "default": "coding",
            **({"catalog": _posix(catalog)} if catalog is not None else {}),
        },
    }
    app = build_app(cfg)
    try:
        runtime = app.profile_runtime
        assert runtime is not None
        assert len(runtime.table.profiles) >= 9
        for profile in runtime.table.profiles:
            try:
                allowed, callable_ids = runtime.expanded_ids(profile)
            except Exception as exc:  # noqa: BLE001 - surface the profile id in assertion
                raise AssertionError(
                    f"profile {profile.profile_id!r} expansion failed: {exc}"
                ) from exc
            assert allowed, f"profile {profile.profile_id!r} expanded to no provider ids"
            assert callable_ids, f"profile {profile.profile_id!r} callable set is empty"
            lease = runtime.lease_for(
                session_binding_id=f"a39-{profile.profile_id}",
                profile_id=profile.profile_id,
                caller="a39-test",
            )
            assert lease.profile.profile_id == profile.profile_id
    finally:
        app.close()


def test_a39_doctor_passes_with_aio_objects_and_synced_capabilities(tmp_path, capsys):
    objects = _aio_objects()
    config = _doctor_config(tmp_path, objects)
    code = cli_main(["doctor", "--config", str(config)])
    output = capsys.readouterr().out
    assert "PROFILE_UNKNOWN_CAPABILITY" not in output, output
    assert code == 0, output
    assert "OK    assembly" in output, output


# ---------------------------------------------------------------------------
# e) the original eight entries are unchanged against the pre-CU-35 snapshot
# ---------------------------------------------------------------------------


def test_a39_existing_eight_capabilities_are_byte_value_unchanged():
    entries = _read_caps(CAPS)
    assert [entry["id"] for entry in entries[:8]] == [entry["id"] for entry in BASELINE_EIGHT]
    assert entries[:8] == BASELINE_EIGHT
    table = load_capabilities(CAPS)
    for baseline in BASELINE_EIGHT:
        capability = table.get(baseline["id"])
        assert capability is not None
        assert {
            "id": capability.id,
            "name": capability.name,
            "when": capability.when,
            "inputs": list(capability.inputs),
            "outputs": list(capability.outputs),
            "provider": capability.provider,
            "cost": capability.cost,
            "evidence": capability.evidence,
            "kind": capability.kind,
            "side_effect": capability.side_effect,
            "deps": list(capability.deps),
            "version_summary": capability.version_summary,
        } == baseline
