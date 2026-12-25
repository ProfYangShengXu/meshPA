from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_core_has_no_transport_vocabulary():
    forbidden = ("mcp", "stdio", "http", "subprocess")
    for path in sorted((ROOT / "core").glob("*.py")):
        text = path.read_text(encoding="utf-8").lower()
        for word in forbidden:
            assert word not in text, f"{path.name} 出现技术词汇 {word!r}"


def test_core_does_not_import_outer_layers():
    forbidden = {"app", "search", "adapters", "ingest", "server"}
    for path in sorted((ROOT / "core").glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name.split(".")[0] not in forbidden, (path.name, alias.name)
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert node.module.split(".")[0] not in forbidden, (path.name, node.module)


def test_two_tool_contract_files_exist():
    assert (ROOT / "app" / "main.py").is_file()
    assert (ROOT / "server" / "mcp_server.py").is_file()
    assert (ROOT / "data" / "catalog.jsonl").is_file()
    assert (ROOT / "tests" / "eval" / "50.jsonl").is_file()
