"""A1：provider ⊆ catalog 的校验器测试。

覆盖工单验收：临时造一个不在 catalog 的 provider → 必须报错退出（非 0），
而不是只打 warning。全部用例只碰临时目录，不读写真实 catalog。
"""

from __future__ import annotations

import json

from ingest.check_ids import main


def _write_catalog(path, ids) -> None:
    lines = []
    for ident in ids:
        kind = ident.split(":", 1)[0]
        lines.append(json.dumps({"id": ident, "kind": kind}, ensure_ascii=False))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _write_capabilities(path, entries) -> None:
    blocks = []
    for cap_id, provider in entries:
        blocks.append(f'[[capability]]\nid = "{cap_id}"\nprovider = "{provider}"\n')
    path.write_text("\n".join(blocks), encoding="utf-8")


def test_all_providers_present_passes(tmp_path, capsys):
    catalog = tmp_path / "catalog.jsonl"
    capabilities = tmp_path / "capabilities.toml"
    _write_catalog(catalog, ["skill:known", "tool:pdf.tables.extract"])
    _write_capabilities(capabilities, [("demo.ok", "skill:known")])

    rc = main(["--catalog", str(catalog), "--capabilities", str(capabilities)])
    out = json.loads(capsys.readouterr().out)

    assert rc == 0
    assert out["missing"] == []
    assert out["catalog"]["count"] == 2
    assert out["catalog"]["by_kind"] == {"skill": 1, "tool": 1}
    assert out["providers"] == [{"capability": "demo.ok", "provider": "skill:known", "present": True}]


def test_provider_not_in_catalog_fails(tmp_path, capsys):
    """临时造一个不在 catalog 的 provider：必须非 0 退出并报出差集。"""

    catalog = tmp_path / "catalog.jsonl"
    capabilities = tmp_path / "capabilities.toml"
    _write_catalog(catalog, ["skill:known"])
    _write_capabilities(capabilities, [("demo.bad", "skill:not-in-catalog")])

    rc = main(["--catalog", str(catalog), "--capabilities", str(capabilities)])
    captured = capsys.readouterr()
    out = json.loads(captured.out)

    assert rc != 0
    assert out["missing"] == ["skill:not-in-catalog"]
    assert out["providers"] == [
        {"capability": "demo.bad", "provider": "skill:not-in-catalog", "present": False}
    ]
    assert "skill:not-in-catalog" in captured.err


def test_duplicate_catalog_id_fails(tmp_path, capsys):
    catalog = tmp_path / "catalog.jsonl"
    capabilities = tmp_path / "capabilities.toml"
    _write_catalog(catalog, ["skill:known", "skill:known"])
    _write_capabilities(capabilities, [("demo.ok", "skill:known")])

    rc = main(["--catalog", str(catalog), "--capabilities", str(capabilities)])
    out = json.loads(capsys.readouterr().out)

    assert rc != 0
    assert out["catalog"]["duplicate_ids"] == ["skill:known"]


def test_missing_capabilities_file_is_input_error(tmp_path, capsys):
    catalog = tmp_path / "catalog.jsonl"
    _write_catalog(catalog, ["skill:known"])

    rc = main(["--catalog", str(catalog), "--capabilities", str(tmp_path / "absent.toml")])
    captured = capsys.readouterr()

    assert rc == 2
    assert "capabilities.toml 不存在" in captured.err


# ---------------------------------------------------------------------------
# §18.2 新字段也只允许引用既有 id（A26 补的守卫）
# ---------------------------------------------------------------------------


def test_extra_provider_must_be_in_catalog(tmp_path, capsys):
    """providers[] 的第二个及以后不能绕过 catalog。"""

    catalog = tmp_path / "catalog.jsonl"
    capabilities = tmp_path / "capabilities.toml"
    _write_catalog(catalog, ["tool:a"])
    capabilities.write_text(
        "[[capability]]\n"
        'id = "cap.a"\n'
        'provider = "tool:a"\n'
        'providers = ["tool:a", "tool:ghost"]\n',
        encoding="utf-8",
    )

    rc = main(["--catalog", str(catalog), "--capabilities", str(capabilities)])
    captured = capsys.readouterr()
    out = json.loads(captured.out)

    assert rc == 1
    assert out["missing"] == []
    assert out["missing_extra_providers"] == ["tool:ghost"]
    assert "多 Provider 差集" in captured.err


def test_dependency_must_be_a_capability_or_a_catalog_id(tmp_path, capsys):
    """deps[] 只能指向能力 id 或 catalog id；未知依赖必须报错。"""

    catalog = tmp_path / "catalog.jsonl"
    capabilities = tmp_path / "capabilities.toml"
    _write_catalog(catalog, ["tool:a", "skill:known"])
    capabilities.write_text(
        "[[capability]]\n"
        'id = "cap.a"\n'
        'provider = "tool:a"\n'
        'deps = ["cap.b", "skill:known", "cap.ghost"]\n'
        "\n"
        "[[capability]]\n"
        'id = "cap.b"\n'
        'provider = "tool:a"\n',
        encoding="utf-8",
    )

    rc = main(["--catalog", str(catalog), "--capabilities", str(capabilities)])
    captured = capsys.readouterr()
    out = json.loads(captured.out)

    assert rc == 1
    # cap.b（能力 id）与 skill:known（catalog id）合法；cap.ghost 越界。
    assert out["missing_deps"] == ["cap.ghost"]
    assert "依赖差集" in captured.err
