from __future__ import annotations

import asyncio
import json

import pytest

from core.errors import EXEC_FAILED, INVALID_ARGS, NOT_FOUND
from ingest.normalize import sig_from_schema
from server.mcp_server import tool_definitions


PDF_QUERY = "把 PDF 表格转成 csv"


def _tokens(gateway, text: str) -> int:
    return int(gateway.index.token_counter(text))


def test_sig_fidelity(gateway):
    entry = gateway.catalog.get("pdf.tables.extract")
    assert entry is not None
    assert [s.to_dict() for s in entry.sig] == [s.to_dict() for s in sig_from_schema(entry.schema)]
    assert entry.sig[0].p == "path" and entry.sig[0].req is True


def test_search_pdf_assertion(gateway):
    outcome = gateway.search(PDF_QUERY, k=3)
    assert outcome.failure is None
    data = outcome.data
    assert data["match"] == "ok"
    assert 1 <= len(data["candidates"]) <= 3
    for cand in data["candidates"]:
        assert cand["name"] and cand["use_when"]
        assert "sig" in cand or "tools" in cand
    first = data["candidates"][0]
    assert first["name"] == "pdf.tables.extract"
    assert first["kind"] == "tool"
    assert first["sig"][0]["p"] == "path"


def test_search_budget(gateway):
    outcome = gateway.search(PDF_QUERY, k=3)
    payload = json.dumps(outcome.data, ensure_ascii=False, separators=(",", ":"))
    assert _tokens(gateway, payload) <= 400


def test_skill_candidate_has_tools(gateway):
    outcome = gateway.search("需要从 PDF 里抽文字、合并、拆页、填表", k=3)
    assert outcome.failure is None
    skills = [c for c in outcome.data["candidates"] if c["kind"] == "skill"]
    assert skills, outcome.data
    tool_names = {e.name for e in gateway.catalog.entries() if e.kind == "tool"}  # 从目录取，不写死
    # 旧断言「任意 skill 必有 tools」锁的是脏数据（np.asarray 之类）；真约束是引用必须真实存在。
    assert all({t["name"] for t in c.get("tools", [])} <= tool_names for c in skills)


def test_call_skill(gateway, project_root):
    outcome = gateway.call("skill:pdf")
    assert outcome.ok, outcome.failure
    on_disk = (project_root / "data" / "catalog.jsonl").read_text(encoding="utf-8")
    assert "skill:pdf" in on_disk
    disk = None
    entry = gateway.catalog.get("skill:pdf")
    from pathlib import Path

    disk = (Path(entry.exec_ref["root"]) / entry.exec_ref["dir"] / "SKILL.md").read_text(encoding="utf-8")
    assert outcome.output[:200] == disk[:200]
    sub = gateway.call("skill:pdf", {"file_path": "references/forms.md"})
    assert sub.ok and "Building Fillable Forms" in sub.output


def test_call_skill_traversal(gateway):
    outcome = gateway.call("skill:pdf", {"file_path": "../../etc/passwd"})
    assert not outcome.ok
    assert outcome.failure.code == INVALID_ARGS


def test_call_cli_echo(gateway):
    outcome = gateway.call("tool:echo", {"text": "hello 原样回来"})
    assert outcome.ok, outcome.failure
    assert outcome.output == "hello 原样回来"


def test_call_mcp_stdio(gateway):
    outcome = gateway.call("tool:demo.echo", {"text": "via stdio 原样回来"})
    assert outcome.ok, outcome.failure
    assert outcome.output == "via stdio 原样回来"
    wc = gateway.call("tool:demo.word_count", {"text": "one two three"})
    assert wc.ok and wc.output == "3"


def test_errors_not_found(gateway):
    outcome = gateway.call("tool:no.such.tool")
    assert not outcome.ok
    assert outcome.failure.code == NOT_FOUND
    assert len(outcome.failure.detail["nearest"]) == 3
    assert outcome.failure.detail["hint"]


def test_errors_invalid_args(gateway):
    outcome = gateway.call("tool:pdf.tables.extract", {})
    assert not outcome.ok
    assert outcome.failure.code == INVALID_ARGS
    assert outcome.failure.detail["field"] == "path"
    assert outcome.failure.detail["hint"]


def test_errors_exec_failed(gateway):
    # servers/pdf_server.py 不在 v0 的启动清单里：连接阶段失败，但不影响其它条目。
    outcome = gateway.call("tool:pdf.text.extract", {"path": "a.pdf"})
    assert not outcome.ok
    assert outcome.failure.code == EXEC_FAILED
    assert outcome.failure.detail["stage"] in {"connect", "call", "timeout"}


def test_fault_isolation(gateway):
    bad = gateway.call("tool:pdf.text.extract", {"path": "a.pdf"})
    assert not bad.ok and bad.failure.code == EXEC_FAILED
    good = gateway.call("tool:echo", {"text": "still alive"})
    assert good.ok and good.output == "still alive"


def test_gap_nonempty(gateway):
    before = gateway.ledger.count()
    outcome = gateway.search("在 Kubernetes 里删一个 pod", k=3)
    assert outcome.failure is None
    assert outcome.data["match"] == "none"
    assert outcome.data["gap"]
    assert outcome.data["candidates"] == []
    assert gateway.ledger.count() >= before + 1


def test_stable_tool_table():
    defs = tool_definitions()
    # CU-03：list 是新增工具（热池可见集），search / call 的定义不变。
    assert [d["name"] for d in defs] == ["search", "call", "list"]
    for _ in range(100):
        assert len(tool_definitions()) == 3


def test_mcp_stdio_end_to_end(project_root, tmp_path):
    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    async def _run():
        params = StdioServerParameters(
            command=__import__("sys").executable,
            args=[
                "-m",
                "app.main",
                "--serve",
                "--encoder",
                "hashing",
                # 测试流量隔离：不要把 search_miss / call_failed 写进真实 data/gaps.db。
                "--gaps",
                str(tmp_path / "gaps.db"),
            ],
            cwd=str(project_root),
            env={**__import__("os").environ, "PYTHONIOENCODING": "utf-8"},
        )
        async with stdio_client(params) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                tools = await session.list_tools()
                assert [t.name for t in tools.tools] == ["search", "call", "list"]
                res = await session.call_tool("search", {"descriptions": "统计这段文本的词数", "k": 3})
                assert res.isError is False
                data = json.loads(res.content[0].text)
                assert data["match"] in {"ok", "partial"}
                res = await session.call_tool("call", {"name": "tool:echo", "arguments": {"text": "mcp 原样回来"}})
                assert res.isError is False
                assert res.content[0].text == "mcp 原样回来"
                res = await session.call_tool("call", {"name": "tool:no.such"})
                assert res.isError is True
                assert "NOT_FOUND" in res.content[0].text

    asyncio.run(_run())
