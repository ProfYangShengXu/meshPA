"""web 服务：fetch（纯标准库 urllib，不装第三方抓取库）。"""

from __future__ import annotations

import re
import urllib.error
import urllib.request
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

server: Server = Server("web-server", version=SERVER_VERSION)

TAG_RE = re.compile(r"(?is)<(script|style)\b.*?</\1>|<[^>]+>")
BLANK_RE = re.compile(r"\n{3,}")


def _web_fetch(args: dict[str, Any]) -> list[types.TextContent]:
    url = str(args.get("url") or "").strip()
    if not url:
        return failed("invalid_args", "url 必填（非空字符串）")
    if not url.lower().startswith(("http://", "https://")):
        return failed("invalid_args", f"url 必须是 http(s) 绝对地址: {url}")
    timeout = as_positive_int(args.get("timeout"), 10, 120)
    raw = bool(args.get("raw"))
    request = urllib.request.Request(url, headers={"User-Agent": "aio-web-fetch/0.1"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read()
            charset = response.headers.get_content_charset() or "utf-8"
            status = int(getattr(response, "status", 200))
            final_url = response.geturl()
    except urllib.error.HTTPError as exc:
        return failed("fetch_failed", f"HTTP {exc.code}: {exc.reason}", url=url, status=int(exc.code))
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return failed("fetch_failed", f"{type(exc).__name__}: {exc}", url=url)
    text = decode(body, charset)
    if not raw:
        text = BLANK_RE.sub("\n\n", TAG_RE.sub("\n", text)).strip()
    return ok(url=url, final_url=final_url, status=status, raw=raw, bytes=len(body), text=text)


@server.list_tools()
async def list_tools() -> list[types.Tool]:
    fetch_tool = define_tool(
        "web.fetch",
        "抓取一个网页，返回正文纯文本；raw=true 时返回原始 HTML。",
        {
            "url": {"type": "string"},
            "timeout": {"type": "integer"},
            "raw": {"type": "boolean"},
        },
        ("url",),
    )
    # catalog 的 exec_ref.tool 是短名 fetch，两套名字都要能调通。
    alias_fetch = fetch_tool.model_copy(update={"name": "fetch"})
    return [fetch_tool, alias_fetch]


WEB_TOOLS = {"web.fetch": _web_fetch, "fetch": _web_fetch}
call_guard(server, WEB_TOOLS)


if __name__ == "__main__":
    serve(server)
