"""A11 证据：以 dsh 身份（宿主绑定 env）经 MCP stdio 加载共享技能。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

PROJECT = "/mnt/c/Users/45140/OneDrive/Desktop/code/All_in_one_mcp"
PYTHON = "/mnt/.a11venv-mcp/bin/python"
USE_WHEN = "Use when 要改 Framer 项目（换色卡/改文案/换版式）或用官方模板起站。"


async def main() -> None:
    params = StdioServerParameters(
        command=PYTHON,
        args=["-m", "app.main", "--serve", "--encoder", "hashing"],
        cwd=PROJECT,
        env={**os.environ, "AIMCP_CALLER": "dsh", "AIMCP_SESSION": "dsh-a11-mcp-001"},
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = await session.list_tools()
            call_schema = next(t for t in tools.tools if t.name == "call").inputSchema
            print("tools", [t.name for t in tools.tools])
            print("call_schema_props", sorted(call_schema["properties"]))

            found = await session.call_tool("search", {"descriptions": USE_WHEN, "k": 3})
            data = json.loads(found.content[0].text)
            pilot = next(item for item in data["candidates"] if item["name"] == "framer-project-automation")
            print("search.match", data["match"])
            print("search.pilot.skill_digest", pilot["skill_digest"])
            print("search.pilot.catalog_digest", pilot["catalog_digest"])

            loaded = await session.call_tool(
                "call",
                {
                    "name": "framer-project-automation",
                    "skill_digest": pilot["skill_digest"],
                    "catalog_digest": pilot["catalog_digest"],
                },
            )
            text = loaded.content[0].text
            print("call.isError", loaded.isError)
            print("call.sha256", hashlib.sha256(text.encode("utf-8")).hexdigest())
            print("call.has_v2_note", "A11 发布试点 v2" in text)

            expired = await session.call_tool(
                "call",
                {
                    "name": "framer-project-automation",
                    "skill_digest": "sha256:" + "0" * 64,
                    "catalog_digest": pilot["catalog_digest"],
                },
            )
            print("expired.isError", expired.isError)
            print("expired.text", expired.content[0].text)

            await session.call_tool("call", {"name": "framer-project-automation"})


asyncio.run(main())
