"""对外部 HTTP 服务的适配（streamable HTTP）。"""

from __future__ import annotations

import asyncio
import concurrent.futures
from datetime import timedelta
from typing import Any, Callable

from core.models import Entry, ExecutionResult


def _run_async(factory: Callable[[], Any]) -> Any:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(factory())
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(lambda: asyncio.run(factory()))
        return future.result()


class McpHttpAdapter:
    def invoke(self, entry: Entry, arguments: dict[str, Any], file_path: str | None = None) -> ExecutionResult:
        ref = entry.exec_ref
        url = str(ref.get("url", ""))
        tool_name = str(ref.get("tool") or entry.name)
        timeout = float(ref.get("timeout", 30))
        headers = {str(k): str(v) for k, v in (ref.get("headers") or {}).items()}
        if not url:
            return ExecutionResult(False, stage="connect", stderr="HTTP 条目缺少 url")

        async def _call() -> Any:
            from mcp import ClientSession
            from mcp.client.streamable_http import streamablehttp_client

            async with streamablehttp_client(url, headers=headers or None, timeout=timeout) as (
                read_stream,
                write_stream,
                _get_session_id,
            ):
                async with ClientSession(
                    read_stream,
                    write_stream,
                    read_timeout_seconds=timedelta(seconds=timeout),
                ) as session:
                    await session.initialize()
                    return await session.call_tool(tool_name, arguments=arguments)

        try:
            result = _run_async(lambda: asyncio.wait_for(_call(), timeout=timeout + 1.0))
        except asyncio.TimeoutError:
            return ExecutionResult(False, stage="timeout", stderr=f"调用超时（{timeout:g}s）", retryable=True)
        except Exception as exc:
            return ExecutionResult(False, stage="connect", stderr=f"{type(exc).__name__}: {exc}", retryable=False)

        content = []
        for item in result.content or []:
            if hasattr(item, "model_dump"):
                data = item.model_dump(exclude_none=True)
                data.pop("annotations", None)
                data.pop("_meta", None)
                content.append(data)
            else:
                content.append({"type": "text", "text": str(item)})
        text = "\n".join(c.get("text", "") for c in content if c.get("type") == "text")
        if getattr(result, "isError", False):
            return ExecutionResult(False, output=text, content=content, stage="call", stderr=text or "外部工具返回 isError")
        return ExecutionResult(True, output=text, content=content)
