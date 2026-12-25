"""nlp 服务：task.extract（纯标准库，规则切分，不调模型）。"""

from __future__ import annotations

import re
from typing import Any

from mcp import types
from mcp.server import Server

from servers._common import (
    SERVER_VERSION,
    as_positive_int,
    call_guard,
    define_tool,
    failed,
    ok,
    serve,
)

server: Server = Server("nlp-server", version=SERVER_VERSION)

CLAUSE_RE = re.compile(r"[\n\r。；;！!？?，,、]+")
ACTION_RE = re.compile(
    r"(交|提交|完成|跟进|安排|确认|准备|整理|写|发|回复|通知|评审|讨论|开会|上线|修复|调研|核对|推进|缴纳|预约|联系|部署|测试|更新)"
)
TIME_RE = re.compile(r"(今天|明天|后天|本周|下周|本月|下月|\d{1,2}\s*[月/]\s*\d{1,2}\s*日?|\d{1,2}[:：]\d{2}|周[一二三四五六日天])")
OWNER_RE = re.compile(r"^(?:请|让|由)?\s*([\u4e00-\u9fa5A-Za-z]{2,4})\s*(?:负责|来|去)")


def _clean(clause: str) -> str:
    return clause.strip().strip("　 ").strip("-*·• 　")


def _is_task(clause: str) -> bool:
    return bool(ACTION_RE.search(clause) or TIME_RE.search(clause))


def _task_extract(args: dict[str, Any]) -> list[types.TextContent]:
    text = args.get("text")
    if not isinstance(text, str) or not text.strip():
        return failed("invalid_args", "text 必填（非空字符串）")
    source = str(args.get("source") or "").strip()
    limit = as_positive_int(args.get("max_items"), 20, 200)
    tasks: list[dict[str, Any]] = []
    for clause in CLAUSE_RE.split(text):
        cleaned = _clean(clause)
        if len(cleaned) < 2 or not _is_task(cleaned):
            continue
        owner = OWNER_RE.match(cleaned)
        tasks.append(
            {
                "order": len(tasks) + 1,
                "text": cleaned,
                "due": (TIME_RE.search(cleaned).group(1) if TIME_RE.search(cleaned) else ""),
                "owner": owner.group(1) if owner else "",
            }
        )
        if len(tasks) >= limit:
            break
    return ok(text=text.strip(), source=source, tasks=tasks, count=len(tasks))


@server.list_tools()
async def list_tools() -> list[types.Tool]:
    return [
        define_tool(
            "task.extract",
            "从会议记录或长文本中按规则抽取待办事项，max_items 控制条数上限。",
            {
                "text": {"type": "string"},
                "source": {"type": "string"},
                "max_items": {"type": "integer"},
            },
            ("text",),
        )
    ]


call_guard(server, {"task.extract": _task_extract})


if __name__ == "__main__":
    serve(server)
