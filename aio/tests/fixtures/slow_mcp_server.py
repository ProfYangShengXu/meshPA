"""测试用的轻量 stdio MCP server：不 import mcp，启动可控且记录 spawn。

用环境变量配置：
  AIO_TEST_SPAWN_LOG          每次进程启动追加一行 JSON（含 pid）
  AIO_TEST_STARTUP_DELAY      启动后 sleep 秒数（模拟慢启动）
  AIO_TEST_EXIT_IMMEDIATELY   =1 时记录 spawn 后立即退出（验证失效重连上限）
"""

from __future__ import annotations

import json
import os
import sys
import time


def _log_spawn() -> None:
    path = os.environ.get("AIO_TEST_SPAWN_LOG", "").strip()
    if not path:
        return
    record = {"pid": os.getpid(), "at": time.time()}
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record) + "\n")


def _respond(mid, result) -> None:
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": mid, "result": result}) + "\n")
    sys.stdout.flush()


def _respond_error(mid, code: int, message: str) -> None:
    sys.stdout.write(
        json.dumps({"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}}) + "\n"
    )
    sys.stdout.flush()


def main() -> None:
    _log_spawn()
    delay = float(os.environ.get("AIO_TEST_STARTUP_DELAY", "0") or "0")
    if delay > 0:
        time.sleep(delay)
    if os.environ.get("AIO_TEST_EXIT_IMMEDIATELY") == "1":
        os._exit(1)

    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except ValueError:
            continue
        method = message.get("method")
        mid = message.get("id")
        if mid is None:
            continue  # notification (e.g. notifications/initialized)
        params = message.get("params") or {}
        if method == "initialize":
            version = params.get("protocolVersion") or "2024-11-05"
            _respond(
                mid,
                {
                    "protocolVersion": version,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "slow-fake", "version": "0.1.0"},
                },
            )
        elif method == "ping":
            _respond(mid, {})
        elif method == "tools/list":
            _respond(
                mid,
                {
                    "tools": [
                        {
                            "name": "echo",
                            "description": "fake echo",
                            "inputSchema": {
                                "type": "object",
                                "properties": {"text": {"type": "string"}},
                                "required": ["text"],
                            },
                        }
                    ]
                },
            )
        elif method == "tools/call":
            name = params.get("name")
            args = params.get("arguments") or {}
            text = str(args.get("text", ""))
            if name == "echo":
                _respond(
                    mid,
                    {
                        "content": [{"type": "text", "text": f"echo:{text}"}],
                        "isError": False,
                    },
                )
            else:
                _respond(
                    mid,
                    {
                        "content": [{"type": "text", "text": f"unknown tool: {name}"}],
                        "isError": True,
                    },
                )
        else:
            _respond_error(mid, -32601, f"method not found: {method}")


if __name__ == "__main__":
    main()
