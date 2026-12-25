"""协议层：只暴露 search / call / list 三个工具，错误一律包成 isError。"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from typing import Any

from mcp import types
from mcp.server import Server
from mcp.server.stdio import stdio_server

from core.errors import Failure, exec_failed, invalid_args
from core.models import CallOutcome

log = logging.getLogger("all_in_one_mcp")

# 调用方由宿主在进程启动时绑定，模型不能自己填。默认 unknown 表示未识别宿主。
_HOST_CALLER = os.environ.get("AIMCP_CALLER", "").strip() or "unknown"
_HOST_SESSION = os.environ.get("AIMCP_SESSION", "").strip()

_SEARCH_SCHEMA = {
    "type": "object",
    "properties": {
        "descriptions": {
            "description": "1-3 条能力描述；每条含 use_when（8-60 字），可选 inputs / not_for。",
            "oneOf": [
                {"type": "string", "minLength": 8, "maxLength": 60},
                {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 3,
                    "items": {
                        "type": "object",
                        "properties": {
                            "use_when": {"type": "string", "minLength": 8, "maxLength": 60},
                            "inputs": {"type": "string"},
                            "not_for": {"type": "array", "items": {"type": "string"}, "maxItems": 3},
                        },
                        "required": ["use_when"],
                    },
                },
            ],
        },
        "k": {"type": "integer", "minimum": 1, "maximum": 10, "default": 3},
    },
    "required": ["descriptions"],
}

_CALL_SCHEMA = {
    "type": "object",
    "properties": {
        "name": {"type": "string", "description": "条目 name 或 id（tool:… / skill:…）。"},
        "arguments": {"type": "object", "description": "按 search 返回的 sig 拼参数。"},
        "file_path": {"type": "string", "description": "仅 skill：取 skill 目录内的二级文件。"},
        "skill_digest": {
            "type": "string",
            "description": "仅共享 skill：search 返回的 skill_digest，原样带回以锁定版本。",
        },
        "catalog_digest": {
            "type": "string",
            "description": "可选：任务开始时 search 返回的 catalog_digest。",
        },
    },
    "required": ["name"],
}


_LIST_SCHEMA = {
    "type": "object",
    "properties": {
        "profile": {"type": "string", "description": "可选；缺省用 AIMCP_PROFILE"},
        "cursor": {"type": "integer", "description": "上一页返回的 next_cursor，首页省略"},
        "limit": {"type": "integer", "description": "默认 50，上限 200"},
    },
}


def tool_definitions() -> list[dict[str, Any]]:
    return [
        {
            "name": "search",
            "description": "按能力描述检索工具或 skill，返回名字、用途与精简签名。",
            "inputSchema": _SEARCH_SCHEMA,
        },
        {
            "name": "call",
            "description": "调用 tool 或加载 skill；结果原样返回，不裁剪、不摘要。",
            "inputSchema": _CALL_SCHEMA,
        },
        {
            "name": "list",
            "description": "按会话绑定列出可见集全量（分页），可直接读，不是向量检索的 top-k。",
            "inputSchema": _LIST_SCHEMA,
        },
    ]


def _result(content: list[types.ContentBlock] | list[Any], is_error: bool = False) -> types.CallToolResult:
    return types.CallToolResult(content=content, isError=is_error)


def _failure_text(failure: Failure) -> str:
    data = failure.to_dict()
    data["message"] = failure.message
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def _content_blocks(outcome: CallOutcome) -> list[Any]:
    if outcome.content:
        blocks: list[Any] = []
        for item in outcome.content:
            kind = item.get("type")
            if kind == "text":
                blocks.append(types.TextContent(type="text", text=str(item.get("text", ""))))
            elif kind == "image":
                blocks.append(
                    types.ImageContent(type="image", data=str(item.get("data", "")), mimeType=str(item.get("mimeType", "image/png")))
                )
            else:
                blocks.append(types.TextContent(type="text", text=json.dumps(item, ensure_ascii=False)))
        return blocks
    return [types.TextContent(type="text", text=outcome.output or "")]


def create_server(gateway: Any) -> Server:
    server: Server = Server("all-in-one-mcp", version="0.1.0")

    @server.list_tools()
    async def list_tools() -> list[types.Tool]:
        return [types.Tool(**item) for item in tool_definitions()]

    @server.call_tool(validate_input=False)
    async def call_tool(name: str, arguments: dict[str, Any] | None) -> types.CallToolResult:
        arguments = arguments or {}
        try:
            if name == "search":
                if "descriptions" not in arguments:
                    return _result(
                        [types.TextContent(type="text", text=_failure_text(invalid_args("descriptions", "非空数组或字符串", "缺失")))],
                        True,
                    )
                k = arguments.get("k", 3)
                if not isinstance(k, int) or isinstance(k, bool):
                    return _result(
                        [types.TextContent(type="text", text=_failure_text(invalid_args("k", "integer", type(k).__name__)))],
                        True,
                    )
                outcome = gateway.search(arguments["descriptions"], k=k)
                if outcome.failure:
                    return _result([types.TextContent(type="text", text=_failure_text(outcome.failure))], True)
                text = json.dumps(outcome.data, ensure_ascii=False, separators=(",", ":"))
                return _result([types.TextContent(type="text", text=text)], False)

            if name == "call":
                call_name = arguments.get("name")
                call_args = arguments.get("arguments") or {}
                if not isinstance(call_args, dict):
                    return _result(
                        [types.TextContent(type="text", text=_failure_text(invalid_args("arguments", "object", type(call_args).__name__)))],
                        True,
                    )
                file_path = arguments.get("file_path")
                skill_digest = arguments.get("skill_digest") or ""
                catalog_digest = arguments.get("catalog_digest") or ""
                if not isinstance(skill_digest, str) or not isinstance(catalog_digest, str):
                    return _result(
                        [types.TextContent(type="text", text=_failure_text(invalid_args("skill_digest", "string", "非字符串")))],
                        True,
                    )
                outcome = gateway.call(
                    call_name,
                    call_args,
                    file_path=file_path,
                    skill_digest=skill_digest,
                    catalog_digest=catalog_digest,
                    caller=_HOST_CALLER,
                    session=_HOST_SESSION,
                )
                if not outcome.ok:
                    return _result([types.TextContent(type="text", text=_failure_text(outcome.failure))], True)
                return _result(_content_blocks(outcome), False)

            if name == "list":
                # profile 缺省时由网关自己读宿主给的 AIMCP_PROFILE；null 视同缺省。
                cursor = arguments.get("cursor")
                limit = arguments.get("limit")
                outcome = gateway.list_visible(
                    arguments.get("profile") or "",
                    cursor=0 if cursor is None else cursor,
                    limit=50 if limit is None else limit,
                )
                if outcome.failure:
                    return _result([types.TextContent(type="text", text=_failure_text(outcome.failure))], True)
                text = json.dumps(outcome.data, ensure_ascii=False, separators=(",", ":"))
                return _result([types.TextContent(type="text", text=text)], False)

            return _result(
                [types.TextContent(type="text", text=_failure_text(invalid_args("name", "search | call | list", name)))],
                True,
            )
        except Exception as exc:  # 最后一道闸：异常绝不穿透到协议层
            log.exception("tool handler failed")
            return _result(
                [types.TextContent(type="text", text=_failure_text(exec_failed("call", f"{type(exc).__name__}: {exc}")))],
                True,
            )

    return server


def serve_stdio(gateway: Any) -> None:
    logging.basicConfig(level=logging.WARNING, stream=__import__("sys").stderr)
    server = create_server(gateway)

    async def _run() -> None:
        async with stdio_server() as (read_stream, write_stream):
            await server.run(read_stream, write_stream, server.create_initialization_options())

    asyncio.run(_run())
