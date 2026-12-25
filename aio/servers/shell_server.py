"""shell 服务：shell.run（subprocess，带 timeout）。"""

from __future__ import annotations

import subprocess
from typing import Any

from mcp import types
from mcp.server import Server

from servers._common import (
    SERVER_VERSION,
    as_positive_int,
    call_guard,
    decode,
    define_tool,
    failed,
    ok,
    serve,
)

server: Server = Server("shell-server", version=SERVER_VERSION)
MAX_TIMEOUT = 600


def _shell_run(args: dict[str, Any]) -> list[types.TextContent]:
    cmd = str(args.get("cmd") or "")
    if not cmd.strip():
        return failed("invalid_args", "cmd 必填（非空字符串）")
    timeout = as_positive_int(args.get("timeout"), 30, MAX_TIMEOUT)
    cwd = str(args.get("cwd") or "").strip() or None
    try:
        proc = subprocess.run(
            cmd,
            shell=True,
            cwd=cwd,
            capture_output=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return failed("timeout", f"命令超时（{timeout}s）", cmd=cmd)
    except OSError as exc:
        return failed("exec_failed", f"{type(exc).__name__}: {exc}", cmd=cmd)
    return ok(
        cmd=cmd,
        cwd=cwd or "",
        exit_code=proc.returncode,
        stdout=decode(proc.stdout),
        stderr=decode(proc.stderr),
    )


@server.list_tools()
async def list_tools() -> list[types.Tool]:
    return [
        define_tool(
            "shell.run",
            "在本机执行一条命令并取回标准输出与退出码；timeout 单位为秒。",
            {
                "cmd": {"type": "string"},
                "cwd": {"type": "string"},
                "timeout": {"type": "integer"},
            },
            ("cmd",),
        )
    ]


call_guard(server, {"shell.run": _shell_run})


if __name__ == "__main__":
    serve(server)
