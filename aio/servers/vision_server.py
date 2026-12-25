"""vision 服务：image.ocr。

优先 rapidocr_onnxruntime（老包名），其次 rapidocr；都缺时调用期报 dependency_missing。
"""

from __future__ import annotations

from typing import Any

from mcp import types
from mcp.server import Server

from servers._common import (
    SERVER_VERSION,
    call_guard,
    define_tool,
    failed,
    load_first,
    ok,
    require_path,
    serve,
)

server: Server = Server("vision-server", version=SERVER_VERSION)
_ENGINE: Any = None


def _engine() -> Any:
    global _ENGINE
    if _ENGINE is None:
        backend = load_first("rapidocr_onnxruntime", "rapidocr")
        factory = getattr(backend, "RapidOCR", None)
        if factory is None:
            factory = getattr(backend, "rapidocr", None)
        if factory is None:
            raise RuntimeError("dependency_missing: rapidocr")
        _ENGINE = factory()
    return _ENGINE


def _image_ocr(args: dict[str, Any]) -> list[types.TextContent]:
    path, error = require_path(args)
    if error is not None:
        return error
    lang = str(args.get("lang") or "").strip()
    engine = _engine()
    try:
        raw = engine(str(path))
    except Exception as exc:
        return failed("ocr_failed", f"{type(exc).__name__}: {exc}", path=str(path))
    result = raw[0] if isinstance(raw, tuple) else getattr(raw, "txts", None)
    boxes = raw[1] if isinstance(raw, tuple) and len(raw) > 1 else []
    lines: list[dict[str, Any]] = []
    for index, item in enumerate(result or []):
        if isinstance(item, (list, tuple)):
            content = str(item[1]) if len(item) > 1 else str(item[0])
            score = float(item[2]) if len(item) > 2 else 0.0
        else:
            content, score = str(item), 0.0
        box = boxes[index] if index < len(boxes or []) else []
        lines.append({"text": content.strip(), "score": round(score, 4), "box": box})
    return ok(
        path=str(path),
        lang=lang or "auto",
        lines=lines,
        text="\n".join(line["text"] for line in lines),
        line_count=len(lines),
    )


@server.list_tools()
async def list_tools() -> list[types.Tool]:
    return [
        define_tool(
            "image.ocr",
            "识别图片中的文字，返回逐行文本与置信度。",
            {
                "path": {"type": "string"},
                "lang": {"type": "string"},
            },
            ("path",),
        )
    ]


call_guard(server, {"image.ocr": _image_ocr})


if __name__ == "__main__":
    serve(server)
