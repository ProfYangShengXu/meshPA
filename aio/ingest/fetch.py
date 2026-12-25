"""从外部 stdio 服务抓 tools/list，生成 catalog 条目。"""

from __future__ import annotations

import asyncio
from typing import Any

from core.models import Entry
from ingest.normalize import sig_from_schema, template_use_when


def fetch_tools(command: str, args: list[str], server: str, timeout: float = 10.0) -> list[dict[str, Any]]:
    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    async def _list() -> list[dict[str, Any]]:
        params = StdioServerParameters(command=command, args=args)
        async with stdio_client(params) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                listed = await session.list_tools()
                return [
                    {
                        "name": tool.name,
                        "description": tool.description or "",
                        "inputSchema": tool.inputSchema or {},
                    }
                    for tool in listed.tools
                ]

    return asyncio.run(asyncio.wait_for(_list(), timeout=timeout))


def entries_from_tools(
    *,
    server: str,
    command: str,
    args: list[str],
    group: str | None = None,
) -> list[Entry]:
    entries: list[Entry] = []
    for tool in fetch_tools(command, args, server):
        schema = tool.get("inputSchema") or {}
        name = f"{server}.{tool['name']}"
        entries.append(
            Entry(
                id=f"tool:{name}",
                kind="tool",
                name=name,
                group=group or server,
                status="draft",  # 抓取后先 draft，人工/评测通过再 promoted
                use_when=template_use_when(name, group or server),
                sig=sig_from_schema(schema),
                schema=schema,
                exec_ref={"adapter": "mcp_stdio", "command": command, "args": args, "tool": tool["name"]},
            )
        )
    return entries
