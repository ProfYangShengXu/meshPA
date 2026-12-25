"""CU-12 储备区回归：四条判据、幂等、以及「reserve 不进 catalog/search」的红线。

判据（对应仓库根目录外的东西，测试全部用 tmp 目录造假数据，不碰网络、
不碰 ``data/catalog.jsonl``）：

* a) skill 侧缺 license → reject（skill 判据未变）；
* b) 正文/描述里有 token 字样 → reject，且落盘时打码；
* c) 同一 id 再抓一次不新增行（幂等）；
* d) reserve 不出现在 catalog / search，且 ingest 不写 catalog.jsonl；
* e) MCP 侧（CU-12b）：先探针 → 新鲜度 → 许可（unknown 不拦，落
  ``reserve_unverified_license``）→ 形态，明确 GPL-3.0 才硬拒。
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

from tools import reserve_ingest
from tools.reserve_ingest import (
    FIELDS,
    PROBE_OK,
    REJECT,
    RESERVE,
    load_index,
    probe_server,
    probe_stdio,
    run,
)

RESERVE_UNVERIFIED = reserve_ingest.RESERVE_UNVERIFIED

ROOT = Path(__file__).resolve().parent.parent
CATALOG = ROOT / "data" / "catalog.jsonl"
RESERVE_DIR = ROOT / "data" / "reserve"


def _shard(root: Path, skills: list[dict]) -> Path:
    """造一个最小 skill-registry 快照：只有 registry-shards/00.json。"""

    shards = root / "registry-shards"
    shards.mkdir(parents=True, exist_ok=True)
    path = shards / "00.json"
    path.write_text(
        json.dumps({"schema_version": 1, "shard": "00", "skills": skills}, ensure_ascii=False),
        encoding="utf-8",
    )
    return path


def _skill(name: str, description: str, license: str | None = "MIT") -> dict:
    record = {
        "name": name,
        "description": description,
        "repo": f"acme/{name}",
        "path": f"skills/{name}/SKILL.md",
        "branch": "main",
        "category": "testing",
        "tags": [],
        "stars": 12,
        "source": "unit-test",
        "source_url": f"https://github.com/acme/{name}/blob/main/skills/{name}/SKILL.md",
    }
    if license is not None:
        record["license"] = license
    return record


def _ingest(root: Path, reserve: Path, limit: int = 10) -> dict:
    return run(
        source="skill-registry",
        limit=limit,
        reserve_dir=reserve,
        skill_registry=root,
        dry_run=False,
    )


def _rows(reserve: Path) -> list[dict]:
    path = reserve / "index.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


# ---------------------------------------------------------------------------
# a) 缺 license → reject
# ---------------------------------------------------------------------------


def test_missing_license_is_rejected(tmp_path: Path) -> None:
    root, reserve = tmp_path / "registry", tmp_path / "reserve"
    _shard(root, [_skill("no-license-skill", "Need when 整理会议纪要并归档到知识库", license=None)])

    summary = _ingest(root, reserve)

    assert summary["reserve"] == 0 and summary["reject"] == 1
    row = _rows(reserve)[0]
    assert row["verdict"] == REJECT
    assert row["license_ok"] is False
    assert "L:来源无 license 字段" in row["reason"]


def test_non_allowlisted_license_is_rejected(tmp_path: Path) -> None:
    root, reserve = tmp_path / "registry", tmp_path / "reserve"
    _shard(root, [_skill("gpl-skill", "Need when 把长视频切成短片并配上字幕", license="NOASSERTION")])

    _ingest(root, reserve)

    row = _rows(reserve)[0]
    assert row["verdict"] == REJECT
    assert "不在白名单" in row["reason"]


# ---------------------------------------------------------------------------
# b) 有 token 字样 → reject，且不把 token 落盘
# ---------------------------------------------------------------------------


def test_token_in_body_is_rejected_and_redacted(tmp_path: Path) -> None:
    root, reserve = tmp_path / "registry", tmp_path / "reserve"
    leaked = "sk-abcdefghijklmnopqrstuvwxyz012345"
    _shard(root, [_skill("leaky-skill", f"Need when 调接口，token={leaked}，用完请归还")])

    _ingest(root, reserve)

    row = _rows(reserve)[0]
    assert row["verdict"] == REJECT
    assert "命中硬编码 token 字样" in row["reason"]
    stored = (reserve / row["id"] / "meta.json").read_text(encoding="utf-8")
    assert leaked not in stored
    assert "[REDACTED]" in stored


# ---------------------------------------------------------------------------
# c) 幂等：同一 id 再抓一次不新增行
# ---------------------------------------------------------------------------


def test_second_run_does_not_add_rows(tmp_path: Path) -> None:
    root, reserve = tmp_path / "registry", tmp_path / "reserve"
    _shard(
        root,
        [
            _skill("clean-skill", "Need when 把长视频切成短片并生成封面"),
            _skill("no-license-skill", "Need when 整理会议纪要并归档到知识库", license=None),
        ],
    )

    first = _ingest(root, reserve)
    lines_first = len(_rows(reserve))
    second = _ingest(root, reserve)
    lines_second = len(_rows(reserve))

    assert first["written"] == 2 and first["skipped"] == 0
    assert second["written"] == 0 and second["skipped"] == 2
    assert lines_first == lines_second == 2
    # 每条 index 行键齐全（四判据挂在 license_ok / license_state / probe / verdict / reason 上）
    for row in _rows(reserve):
        assert set(row) == set(FIELDS)
        assert row["verdict"] in (RESERVE, REJECT)
        assert row["probe"] in ("ok", "failed", "n/a")
        assert row["license_state"] in ("ok", "unknown", "blocked")
        assert row["license_source"] in ("registry", "repo", "none")
        assert row["reason"].count(";") >= 2
        # skill 侧不因为 license 缺失就掉进中间档
        assert row["verdict"] != RESERVE_UNVERIFIED


def test_dry_run_writes_nothing(tmp_path: Path) -> None:
    root, reserve = tmp_path / "registry", tmp_path / "reserve"
    _shard(root, [_skill("clean-skill", "Need when 把长视频切成短片并生成封面")])

    summary = run(
        source="skill-registry",
        limit=5,
        reserve_dir=reserve,
        skill_registry=root,
        dry_run=True,
    )

    assert summary["reserve"] == 1 and summary["written"] == 0
    assert not (reserve / "index.jsonl").exists()
    assert not (reserve / "skill.clean-skill").exists()


# ---------------------------------------------------------------------------
# d) reserve 不进 catalog / search，也不写 catalog.jsonl
# ---------------------------------------------------------------------------


def test_ingest_never_touches_catalog(tmp_path: Path) -> None:
    root, reserve = tmp_path / "registry", tmp_path / "reserve"
    _shard(root, [_skill("clean-skill", "Need when 把长视频切成短片并生成封面")])
    before = hashlib.sha256(CATALOG.read_bytes()).hexdigest()

    _ingest(root, reserve)

    assert hashlib.sha256(CATALOG.read_bytes()).hexdigest() == before
    # 落盘目录只在 reserve 下，catalog 里没有 reserve 的 id
    row = _rows(reserve)[0]
    assert (reserve / row["id"] / "meta.json").is_file()
    ids = {json.loads(line)["id"] for line in CATALOG.read_text(encoding="utf-8").splitlines() if line.strip()}
    assert row["id"] not in ids


def test_reserve_absent_from_catalog_and_search(gateway) -> None:
    reserve_ids = set(load_index(RESERVE_DIR))
    assert not (reserve_ids & {entry.id for entry in gateway.catalog.entries()})

    for entry in gateway.catalog.entries():
        ref = entry.exec_ref or {}
        root = str(ref.get("root") or "").replace("\\", "/").rstrip("/")
        # CU-31：skills-reserve 是转正后的新 skill 根；这里只保证 data/reserve 未进 catalog。
        assert "data/reserve" not in root and not root.endswith("/data/reserve")

    outcome = gateway.search("需要自动化操作手机界面上的控件", k=5)
    payload = json.dumps(outcome.data, ensure_ascii=False)
    assert "reserve" not in payload
    for candidate in (outcome.data or {}).get("candidates") or []:
        assert candidate.get("id") not in reserve_ids


# ---------------------------------------------------------------------------
# P 判据：真的起一次 MCP server
# ---------------------------------------------------------------------------


def test_probe_starts_stdio_server() -> None:
    probe, note = probe_stdio([sys.executable, str(ROOT / "tests" / "fixtures" / "echo_mcp_server.py")], 90)

    assert probe == PROBE_OK, note
    assert "2 个 tool" in note


def test_probe_without_entrypoint_fails() -> None:
    entry = {"server": {"name": "no-entry", "packages": [], "remotes": []}}

    probe, note = probe_server(entry, timeout=5)

    assert probe == "failed"
    assert "没有可启动入口" in note


# ---------------------------------------------------------------------------
# 来源 ②：MCP registry 元数据（本地 fixture，不联网）
# ---------------------------------------------------------------------------


def _mcp_fixture(tmp_path: Path, servers: list[dict]) -> Path:
    """写一份本地 MCP registry 快照（不联网）。"""

    fixture = tmp_path / "mcp.json"
    fixture.write_text(json.dumps({"servers": servers}, ensure_ascii=False), encoding="utf-8")
    return fixture


def _mcp_server(name: str, *, license: str | None = None, published: str = "2026-12-01T00:00:00.000000Z") -> dict:
    server: dict = {
        "name": name,
        "description": "Weather forecasts and historical climate data for cities.",
        "version": "1.0.0",
        "repository": {"url": f"https://github.com/acme/{name.split('/')[-1]}-mcp"},
        "remotes": [{"type": "streamable-http", "url": "https://example.invalid/mcp"}],
    }
    if license is not None:
        server["license"] = license
    return {
        "server": server,
        "_meta": {
            "io.modelcontextprotocol.registry/official": {
                "status": "active",
                "publishedAt": published,
            }
        },
    }


def _fake_probe(monkeypatch) -> None:
    """把探针换成「起得来」，测试不花时间、不联网。"""

    monkeypatch.setattr(
        reserve_ingest, "probe_server", lambda entry, timeout=45.0: (PROBE_OK, "fake initialize+tools/list（2 个 tool）")
    )


def test_mcp_registry_probe_runs_before_license(tmp_path: Path, monkeypatch) -> None:
    """MCP 源没 license 字段：不再被 L 拦死，而是真的去探针。"""

    reserve = tmp_path / "reserve"
    fixture = _mcp_fixture(tmp_path, [_mcp_server("acme/weather")])
    seen: list[str] = []

    def _probe(entry: dict, timeout: float = 45.0) -> tuple[str, str]:
        seen.append(str((entry.get("server") or {}).get("name") or ""))
        return "failed", "initialize 超时（1s）"

    monkeypatch.setattr(reserve_ingest, "probe_server", _probe)

    summary = run(source="mcp-registry", limit=5, reserve_dir=reserve, mcp_url=str(fixture))

    row = _rows(reserve)[0]
    assert seen == ["acme/weather"]  # 探针真的跑了
    assert row["probe"] == "failed"  # 不是 n/a
    assert row["license_state"] == "unknown" and row["license_source"] == "none"
    assert row["verdict"] == REJECT
    assert "P:启动探针失败" in row["reason"]  # 挡在 P，不是 L
    assert summary["reject"] == 1


# ---------------------------------------------------------------------------
# D2 · license 语义：unknown 不拦（中间档）、明确 GPL-3.0 硬拒、skill 侧不变
# ---------------------------------------------------------------------------


def test_mcp_unknown_license_lands_in_unverified_tier(tmp_path: Path, monkeypatch) -> None:
    reserve = tmp_path / "reserve"
    fixture = _mcp_fixture(tmp_path, [_mcp_server("acme/weather")])
    _fake_probe(monkeypatch)

    summary = run(source="mcp-registry", limit=5, reserve_dir=reserve, mcp_url=str(fixture))

    row = _rows(reserve)[0]
    assert row["id"].startswith("mcp.")
    assert row["verdict"] == RESERVE_UNVERIFIED
    assert row["license"] == ""
    assert row["license_state"] == "unknown"
    assert row["license_source"] == "none"
    assert row["license_ok"] is False
    assert row["probe"] == PROBE_OK
    assert "L:license=unknown" in row["reason"]
    assert "verdict=reserve_unverified_license" in row["reason"]
    assert summary["reserve_unverified_license"] == 1 and summary["reject"] == 0
    assert row["url"] == "https://github.com/acme/weather-mcp"


def test_mcp_gpl3_license_is_rejected(tmp_path: Path, monkeypatch) -> None:
    reserve = tmp_path / "reserve"
    fixture = _mcp_fixture(tmp_path, [_mcp_server("acme/gpl-weather", license="GPL-3.0")])
    _fake_probe(monkeypatch)

    run(source="mcp-registry", limit=5, reserve_dir=reserve, mcp_url=str(fixture))

    row = _rows(reserve)[0]
    assert row["license_state"] == "blocked"
    assert row["license_source"] == "registry"
    assert row["license_ok"] is False
    assert row["verdict"] == REJECT
    assert "明确不可用" in row["reason"]
    assert "verdict=reject（挡在 L）" in row["reason"]


def test_mcp_allowlisted_license_is_reserve(tmp_path: Path, monkeypatch) -> None:
    reserve = tmp_path / "reserve"
    fixture = _mcp_fixture(tmp_path, [_mcp_server("acme/mit-weather", license="MIT")])
    _fake_probe(monkeypatch)

    run(source="mcp-registry", limit=5, reserve_dir=reserve, mcp_url=str(fixture))

    row = _rows(reserve)[0]
    assert row["verdict"] == RESERVE
    assert row["license_state"] == "ok" and row["license_source"] == "registry"
    assert "verdict=reserve（P/A/L 全过）" in row["reason"]


def test_skill_side_verdicts_unchanged(tmp_path: Path) -> None:
    """skill 侧判据不变：许可必须在快照里写清楚，P 永远 n/a，不会进中间档。"""

    root, reserve = tmp_path / "registry", tmp_path / "reserve"
    _shard(
        root,
        [
            _skill("clean-skill", "Need when 把长视频切成短片并生成封面"),
            _skill("no-license-skill", "Need when 整理会议纪要并归档到知识库", license=None),
        ],
    )

    summary = _ingest(root, reserve)

    rows = {row["id"]: row for row in _rows(reserve)}
    assert summary["reserve"] == 1 and summary["reject"] == 1
    assert summary["reserve_unverified_license"] == 0
    assert rows["skill.clean-skill"]["verdict"] == RESERVE
    assert rows["skill.clean-skill"]["license_state"] == "ok"
    assert rows["skill.no-license-skill"]["verdict"] == REJECT
    assert rows["skill.no-license-skill"]["license_state"] == "unknown"
    for row in rows.values():
        assert row["probe"] == "n/a"
        assert "P:n/a" in row["reason"]


def test_refresh_replaces_stale_rows(tmp_path: Path, monkeypatch) -> None:
    """--refresh：判据改了，旧的行要就地换掉，而不是因为「id 已在 index 里」被跳过。"""

    reserve = tmp_path / "reserve"
    fixture = _mcp_fixture(tmp_path, [_mcp_server("acme/weather")])

    monkeypatch.setattr(reserve_ingest, "probe_server", lambda e, timeout=45.0: ("failed", "旧结论"))
    run(source="mcp-registry", limit=5, reserve_dir=reserve, mcp_url=str(fixture))
    assert _rows(reserve)[0]["probe"] == "failed"

    _fake_probe(monkeypatch)
    summary = run(source="mcp-registry", limit=5, reserve_dir=reserve, mcp_url=str(fixture), refresh=True)

    rows = _rows(reserve)
    assert len(rows) == 1  # 没多出行
    assert summary["refreshed"] == 1 and summary["written"] == 0
    assert rows[0]["probe"] == PROBE_OK
    assert rows[0]["verdict"] == RESERVE_UNVERIFIED
    assert set(rows[0]) == set(FIELDS)


def test_refresh_backfills_legacy_rows(tmp_path: Path, monkeypatch) -> None:
    """旧 index 行（CU-12 写的）缺两个新键：refresh 时补上，但不动 verdict / reason。"""

    reserve = tmp_path / "reserve"
    reserve.mkdir(parents=True)
    legacy = {
        "id": "skill.legacy",
        "source": "skill-registry",
        "url": "https://github.com/acme/legacy",
        "license": "MIT",
        "stars": 3,
        "last_commit": "2026-12-01T00:00:00Z",
        "license_ok": True,
        "probe": "n/a",
        "verdict": RESERVE,
        "reason": "L:license=MIT; A:mtime=…; P:n/a（skill 无 MCP 启动点）; S:name+description 齐",
        "fetched_at": "2026-12-10T00:00:00Z",
    }
    (reserve / "index.jsonl").write_text(json.dumps(legacy, ensure_ascii=False) + "\n", encoding="utf-8")
    fixture = _mcp_fixture(tmp_path, [_mcp_server("acme/weather")])
    _fake_probe(monkeypatch)

    run(source="mcp-registry", limit=5, reserve_dir=reserve, mcp_url=str(fixture), refresh=True)

    rows = _rows(reserve)
    assert [row["id"] for row in rows] == ["skill.legacy", "mcp.acme-weather"]  # 原行序不变
    assert set(rows[0]) == set(FIELDS)
    assert rows[0]["verdict"] == RESERVE and rows[0]["reason"] == legacy["reason"]
    assert rows[0]["license_state"] == "ok" and rows[0]["license_source"] == "registry"
