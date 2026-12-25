"""fs 服务：file.read（纯标准库）。"""

from __future__ import annotations

from typing import Any

from mcp import types
from mcp.server import Server

from servers._common import (
    SERVER_VERSION,
    call_guard,
    define_tool,
    decode,
    failed,
    ok,
    require_path,
    serve,
)

server: Server = Server("fs-server", version=SERVER_VERSION)


def _file_read(args: dict[str, Any]) -> list[types.TextContent]:
    path, error = require_path(args)
    if error is not None:
        return error
    encoding = str(args.get("encoding") or "utf-8")
    max_bytes = args.get("max_bytes")
    try:
        data = path.read_bytes()
    except OSError as exc:
        return failed("read_failed", f"{type(exc).__name__}: {exc}", path=str(path))
    truncated = False
    if isinstance(max_bytes, int) and max_bytes >= 0 and len(data) > max_bytes:
        data = data[:max_bytes]
        truncated = True
    return ok(
        path=str(path),
        encoding=encoding,
        bytes=len(data),
        truncated=truncated,
        text=decode(data, encoding),
    )


@server.list_tools()
async def list_tools() -> list[types.Tool]:
    return [
        define_tool(
            "file.read",
            "读取本地文本文件内容，按 encoding 解码；max_bytes 可截断。",
            {
                "path": {"type": "string"},
                "encoding": {"type": "string"},
                "max_bytes": {"type": "integer"},
            },
            ("path",),
        )
    ]


call_guard(server, {"file.read": _file_read})


if __name__ == "__main__":
    serve(server)
