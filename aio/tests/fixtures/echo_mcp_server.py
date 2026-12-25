"""测试用的最小 stdio 工具服务：验证 mcp_stdio 适配器。

它本身也是一个真实的外部 MCP server，只是能力只有 echo / word_count。
"""

from __future__ import annotations

import asyncio
import re

from mcp import types
from mcp.server import Server
from mcp.server.stdio import stdio_server

server: Server = Server("echo-fixture", version="0.1.0")


@server.list_tools()
async def list_tools() -> list[types.Tool]:
    return [
        types.Tool(
            name="echo",
            description="原样回显 text。",
            inputSchema={
                "type": "object",
                "properties": {"text": {"type": "string"}},
                "required": ["text"],
            },
        ),
        types.Tool(
            name="word_count",
            description="统计 text 的词数。",
            inputSchema={
                "type": "object",
                "properties": {"text": {"type": "string"}},
                "required": ["text"],
            },
        ),
    ]


@server.call_tool()
async def call_tool(name: str, arguments: dict) -> list[types.TextContent]:
    text = str((arguments or {}).get("text", ""))
    if name == "echo":
        return [types.TextContent(type="text", text=text)]
    if name == "word_count":
        return [types.TextContent(type="text", text=str(len(re.findall(r"\S+", text))))]
    raise ValueError(f"unknown tool: {name}")


async def _main() -> None:
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


if __name__ == "__main__":
    asyncio.run(_main())
