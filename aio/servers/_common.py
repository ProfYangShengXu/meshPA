"""servers/* 的公共件：工具定义、回包封装、缺依赖报错。

约定（与 catalog 的契约对齐）：
* 缺依赖不在 import 期崩：server 仍能 initialize、tools/list 仍能列全，
  调用期抛 ``dependency_missing: <包名>``，协议层会把它翻成 isError=true；
* 业务失败（路径不存在、参数不合法、解码失败）走普通文本回包，
  不伪装成依赖问题，也不假装成功（回包里 ``ok`` 为 false）；
* 所有回包统一是单条 TextContent，JSON 正文，便于调用方与探针解析。
"""

from __future__ import annotations

import asyncio
import importlib
import json
from typing import Any, Iterable, Sequence

from mcp import types
from mcp.server import Server
from mcp.server.stdio import stdio_server

SERVER_VERSION = "0.1.0"


def define_tool(
    name: str,
    description: str,
    properties: dict[str, dict[str, Any]],
    required: Sequence[str] = (),
) -> types.Tool:
    """按 catalog 的 sig 写 inputSchema：必填/可选与类型一一对应。"""

    return types.Tool(
        name=name,
        description=description,
        inputSchema={
            "type": "object",
            "properties": properties,
            "required": list(required),
        },
    )


def _emit(data: dict[str, Any]) -> list[types.TextContent]:
    return [types.TextContent(type="text", text=json.dumps(data, ensure_ascii=False))]


def ok(**fields: Any) -> list[types.TextContent]:
    return _emit({"ok": True, **fields})


def failed(code: str, message: str, **fields: Any) -> list[types.TextContent]:
    return _emit({"ok": False, "error": code, "message": message, **fields})


def dependency_missing(package: str) -> RuntimeError:
    """调用期缺依赖的唯一出口：文本必须含 dependency_missing: <包名>。"""

    return RuntimeError(f"dependency_missing: {package}")


def load_first(*candidates: str) -> Any:
    """按顺序尝试 import，全缺则抛 dependency_missing（报第一个包名）。"""

    for name in candidates:
        try:
            return importlib.import_module(name)
        except ImportError:
            continue
    raise dependency_missing(candidates[0])


def absolute_path(raw: str, field: str = "path"):
    """stdio 服务跑在子进程里，cwd 与调用方无关：相对路径一律拒绝。

    拒绝是调用错误（协议层回 isError=true），不是依赖问题；而绝对路径只是
    不存在时走业务错误回包，两者不混。
    """

    from pathlib import Path

    message = f"invalid_args: {field} 必须是绝对路径（服务进程的工作目录与调用方不同）: {raw}"
    if not raw:
        raise RuntimeError(f"invalid_args: {field} 必填（非空字符串）")
    path = Path(raw)
    if not path.is_absolute():
        raise RuntimeError(message)
    return path


def require_path(arguments: dict[str, Any], field: str = "path"):
    """取必填路径参数；返回 (Path, None) 或 (None, 失败回包)。"""

    raw = str(arguments.get(field) or "").strip()
    path = absolute_path(raw, field)
    if not path.exists():
        return None, failed("file_not_found", f"路径不存在: {raw}", path=str(path))
    return path, None


def decode(data: bytes, encoding: str = "utf-8") -> str:
    try:
        return data.decode(encoding)
    except (UnicodeDecodeError, LookupError):
        return data.decode(encoding if encoding.lower() in {"utf-8", "utf8"} else "utf-8", errors="replace")


def as_positive_int(value: Any, default: int, upper: int | None = None) -> int:
    try:
        out = int(value)
    except (TypeError, ValueError):
        return default
    if out <= 0:
        return default
    return min(out, upper) if upper else out


def serve(server: Server) -> None:
    """统一的 stdio 启动入口，供各模块 __main__ 调用。"""

    async def _run() -> None:
        async with stdio_server() as (read_stream, write_stream):
            await server.run(read_stream, write_stream, server.create_initialization_options())

    asyncio.run(_run())


def call_guard(server: Server, table: dict[str, Any]) -> None:
    """把「tool 名 -> 同步实现」注册成 call_tool 处理器。

    未知名与实现里的异常按 MCP 语义返回 isError=true；缺依赖正是靠这条路径上报。
    """

    @server.call_tool()
    async def _call_tool(name: str, arguments: dict[str, Any]) -> Iterable[types.TextContent]:
        handler = table.get(name)
        if handler is None:
            raise ValueError(f"unknown tool: {name}")
        return handler(dict(arguments or {}))
