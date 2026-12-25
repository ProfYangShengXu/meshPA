"""CU-01 D1：servers 包能连、tool 名齐全、schema 与 catalog 对齐。

这 8 个模块就是 catalog exec_ref 里 -m servers.<x>_server 指向的真实服务；
这里的断言覆盖两层：
* tool 名：catalog 里的全名（pdf.text.extract 等）与 exec_ref.tool 短名（text.extract 等）都能列出；
* 参数 schema：properties / required 与 catalog 的 sig 一一对应。

缺依赖的语义（isError=true + dependency_missing: <包名>）不依赖具体机器装了哪些包，
所以用 servers._common.load_first 直接断言；服务能 initialize 已经由上一条覆盖。
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

from ingest.skills import TOOL_SEEDS
from servers._common import dependency_missing, load_first

ROOT = Path(__file__).resolve().parent.parent

# 模块 -> 必须列出的 tool 名（catalog 名 + exec_ref 里的短名）
SERVERS: dict[str, tuple[str, ...]] = {
    "servers.fs_server": ("file.read",),
    "servers.shell_server": ("shell.run",),
    "servers.data_server": ("csv.write", "xlsx.read"),
    "servers.pdf_server": ("pdf.text.extract", "pdf.tables.extract", "pdf.pages.split", "text.extract", "tables.extract", "pages.split"),
    "servers.media_server": ("asr.transcribe",),
    "servers.nlp_server": ("task.extract",),
    "servers.vision_server": ("image.ocr",),
    # CU-02：web.fetch 从 mcp_http(8765) 改成 stdio，服务由 servers.web_server 承接
    "servers.web_server": ("web.fetch", "fetch"),
}

# catalog 里真正由 servers 包承接的 tool（CU-02 后 11 个：多了 web.fetch）
STDIO_SEEDS = [
    entry
    for entry in TOOL_SEEDS
    if entry.exec_ref.get("adapter") == "mcp_stdio"
    and str((entry.exec_ref.get("args") or ["", ""])[-1]).startswith("servers.")
]


def _server_for(entry) -> str:
    return str((entry.exec_ref.get("args") or ["", ""])[-1])


def _run(module: str, calls: list[tuple[str, dict]]) -> tuple[list[str], list[tuple[bool, str]]]:
    """起一次 stdio 会话：initialize -> tools/list -> 逐个调用。"""

    async def _inner():
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        params = StdioServerParameters(command=sys.executable, args=["-m", module], cwd=str(ROOT))
        async with stdio_client(params) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                names = [tool.name for tool in (await session.list_tools()).tools]
                results: list[tuple[bool, str]] = []
                for name, arguments in calls:
                    result = await session.call_tool(name, arguments)
                    text = "\n".join(
                        item.text for item in (result.content or []) if getattr(item, "text", None) is not None
                    )
                    results.append((bool(result.isError), text))
                return names, results

    return asyncio.run(_inner())


@pytest.mark.parametrize("module,names", sorted(SERVERS.items()))
def test_server_lists_catalog_tools(module: str, names: tuple[str, ...]) -> None:
    listed, _ = _run(module, [])
    for name in names:
        assert name in listed, f"{module} 缺 tool {name}，实际列出 {listed}"


def test_all_catalog_stdio_tools_are_listed() -> None:
    assert len(STDIO_SEEDS) == 11, [entry.name for entry in STDIO_SEEDS]
    listed: set[str] = set()
    for module in SERVERS:
        names, _ = _run(module, [])
        listed.update(names)
    for entry in STDIO_SEEDS:
        assert entry.name in listed, f"catalog 名缺失: {entry.name}"
        short = str(entry.exec_ref.get("tool") or "")
        if short and short != entry.name:
            assert short in listed, f"exec_ref.tool 短名缺失: {short}（{entry.name}）"


@pytest.mark.parametrize("entry", STDIO_SEEDS, ids=[entry.name for entry in STDIO_SEEDS])
def test_server_schema_matches_catalog_sig(entry) -> None:
    async def _inner():
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        params = StdioServerParameters(command=sys.executable, args=["-m", _server_for(entry)], cwd=str(ROOT))
        async with stdio_client(params) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                return {tool.name: tool for tool in (await session.list_tools()).tools}

    tools = asyncio.run(_inner())
    schema = tools[entry.name].inputSchema
    assert set(schema.get("properties") or {}) == {sig.p for sig in entry.sig}
    assert set(schema.get("required") or []) == {sig.p for sig in entry.sig if sig.req}


def test_fs_read_roundtrip(tmp_path: Path) -> None:
    target = tmp_path / "note.txt"
    target.write_text("cu01 文件读取\n", encoding="utf-8")
    _, results = _run("servers.fs_server", [("file.read", {"path": str(target)})])
    is_error, text = results[0]
    assert not is_error
    payload = json.loads(text)
    assert payload["ok"] is True and "cu01" in payload["text"]


def test_shell_run_roundtrip(tmp_path: Path) -> None:
    _, results = _run("servers.shell_server", [("shell.run", {"cmd": "echo hi", "cwd": str(tmp_path), "timeout": 10})])
    is_error, text = results[0]
    assert not is_error
    payload = json.loads(text)
    assert payload["exit_code"] == 0 and "hi" in payload["stdout"]


def test_data_csv_write_and_missing_xlsx(tmp_path: Path) -> None:
    out = tmp_path / "out.csv"
    _, results = _run(
        "servers.data_server",
        [
            ("csv.write", {"path": str(out), "rows": [["a", "b"], ["1", "2"]], "columns": ["x", "y"]}),
            ("xlsx.read", {"path": str(tmp_path / "nope.xlsx")}),
        ],
    )
    is_error, text = results[0]
    assert not is_error
    assert json.loads(text)["rows"] == 2
    assert "x,y" in out.read_text(encoding="utf-8").splitlines()[0]
    # 业务失败不是依赖缺失：不伪装成 isError，但也绝不报 ok
    is_error, text = results[1]
    assert not is_error
    assert json.loads(text)["error"] == "file_not_found"


@pytest.mark.parametrize("tool", ["text.extract", "pdf.text.extract"])
def test_pdf_text_extract(tmp_path: Path, tool: str) -> None:
    import pymupdf as fitz
    target = tmp_path / "sample.pdf"
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 72), "cu01 pdf text")
    doc.save(str(target))
    doc.close()
    _, results = _run(
        "servers.pdf_server",
        [(tool, {"path": str(target), "pages": "1"}), ("pages.split", {"path": str(target), "ranges": "1-1", "out_dir": str(tmp_path / "parts")})],
    )
    is_error, text = results[0]
    assert not is_error
    payload = json.loads(text)
    assert payload["ok"] is True and "cu01 pdf text" in payload["text"]
    is_error, text = results[1]
    assert not is_error
    assert json.loads(text)["parts"] == 1


def test_media_and_vision_report_missing_file(tmp_path: Path) -> None:
    _, results = _run(
        "servers.media_server",
        [("asr.transcribe", {"path": str(tmp_path / "nope.wav")})],
    )
    is_error, text = results[0]
    assert not is_error and json.loads(text)["error"] == "file_not_found"

    _, results = _run(
        "servers.vision_server",
        [("image.ocr", {"path": str(tmp_path / "nope.png")})],
    )
    is_error, text = results[0]
    assert not is_error and json.loads(text)["error"] == "file_not_found"


def test_nlp_task_extract_rules(tmp_path: Path) -> None:
    _, results = _run(
        "servers.nlp_server",
        [("task.extract", {"text": "明天交报告，后天开会", "max_items": 5})],
    )
    is_error, text = results[0]
    assert not is_error
    payload = json.loads(text)
    assert payload["count"] == 2 and [task["due"] for task in payload["tasks"]] == ["明天", "后天"]


def test_dependency_missing_message_shape() -> None:
    with pytest.raises(RuntimeError) as excinfo:
        load_first("aio_cu01_definitely_absent_package")
    assert str(excinfo.value).startswith("dependency_missing: aio_cu01_definitely_absent_package")
    assert "dependency_missing: " in str(dependency_missing("openpyxl"))
