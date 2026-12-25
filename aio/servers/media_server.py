"""media 服务：asr.transcribe。

优先 faster-whisper，其次 whisper；两者都缺时调用期报 dependency_missing。
"""

from __future__ import annotations

from typing import Any

from mcp import types
from mcp.server import Server

from servers._common import (
    SERVER_VERSION,
    as_positive_int,
    call_guard,
    define_tool,
    failed,
    load_first,
    ok,
    require_path,
    serve,
)

server: Server = Server("media-server", version=SERVER_VERSION)
DEFAULT_MODEL = "base"


def _transcribe(args: dict[str, Any]) -> list[types.TextContent]:
    path, error = require_path(args)
    if error is not None:
        return error
    language = str(args.get("language") or "").strip() or None
    timestamps = bool(args.get("timestamps", False))
    backend = load_first("faster_whisper", "whisper")
    segments: list[dict[str, Any]] = []
    text = ""
    if hasattr(backend, "WhisperModel"):
        try:
            model = backend.WhisperModel(DEFAULT_MODEL)
        except Exception as exc:  # 模型文件缺失 / 下载失败
            return failed("model_unavailable", f"{type(exc).__name__}: {exc}", model=DEFAULT_MODEL)
        try:
            produced, _info = model.transcribe(str(path), language=language)
        except Exception as exc:
            return failed("transcribe_failed", f"{type(exc).__name__}: {exc}", path=str(path))
        for segment in produced:
            segments.append(
                {
                    "start": round(float(getattr(segment, "start", 0.0)), 3),
                    "end": round(float(getattr(segment, "end", 0.0)), 3),
                    "text": str(getattr(segment, "text", "")).strip(),
                }
            )
        text = "".join(item["text"] for item in segments).strip()
    else:
        try:
            model = backend.load_model(DEFAULT_MODEL)
            result = model.transcribe(str(path), language=language)
        except Exception as exc:
            return failed("transcribe_failed", f"{type(exc).__name__}: {exc}", path=str(path))
        text = str(result.get("text") or "").strip()
        for segment in result.get("segments") or []:
            segments.append(
                {
                    "start": round(float(segment.get("start", 0.0)), 3),
                    "end": round(float(segment.get("end", 0.0)), 3),
                    "text": str(segment.get("text") or "").strip(),
                }
            )
    payload_segments = segments if timestamps else []
    return ok(
        path=str(path),
        language=language or "",
        model=DEFAULT_MODEL,
        text=text,
        segments=payload_segments,
        segment_count=len(segments),
    )


@server.list_tools()
async def list_tools() -> list[types.Tool]:
    return [
        define_tool(
            "asr.transcribe",
            "把音频文件转成文字，timestamps 为 true 时返回分段时间戳。",
            {
                "path": {"type": "string"},
                "language": {"type": "string"},
                "timestamps": {"type": "boolean"},
            },
            ("path",),
        )
    ]


call_guard(server, {"asr.transcribe": _transcribe})


if __name__ == "__main__":
    serve(server)
