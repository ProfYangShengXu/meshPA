"""tool 探活：把「收录状态」和「当前可用性」分开。

评审 §5.2「收录状态与 availability 分离」：

* ``ready``        声明的无副作用探针通过；
* ``unknown``      **未验证**（没探针、探针环境缺依赖、或显式 ``--no-probe``）；
* ``degraded``     能连上但降级（保留值，本版探针不主动产生）；
* ``unavailable``  探针明确失败（进程起不来 / 模块不存在 / 连接被拒）；
* ``disabled``     人工关闭（保留值，本版探针不主动产生）。

unknown 绝不默认当 ready：快照里必须写明 ``reason``，且运行时会把
``availability`` 带回给调用方。探针只做握手 / 列工具 / 可执行文件解析，
**不调用任何业务工具**，所以没有副作用。

用法::

    python -m ingest.availability                 # 写 data/availability.json
    python -m ingest.availability --no-probe      # 全部标 unknown（未验证）
    python -m ingest.availability --out docs/A10-availability.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import platform
import shlex
import shutil
import sys
import time
from datetime import datetime, timezone
from importlib.util import find_spec
from pathlib import Path
from typing import Any, Iterable

from adapters.registry import expand_command
from core.models import KIND_TOOL, Entry

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CATALOG = ROOT / "data" / "catalog.jsonl"
DEFAULT_OUT = ROOT / "data" / "availability.json"

READY = "ready"
UNKNOWN = "unknown"
DEGRADED = "degraded"
UNAVAILABLE = "unavailable"
DISABLED = "disabled"
VALUES = (READY, UNKNOWN, DEGRADED, UNAVAILABLE, DISABLED)


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _result(availability: str, probe: str, reason: str, *, checked_at: str | None = None) -> dict[str, str]:
    if availability not in VALUES:
        raise ValueError(f"非法 availability: {availability!r}")
    return {
        "availability": availability,
        "probe": probe,
        "reason": reason,
        "checked_at": checked_at or _now(),
        "host": platform.node() or "unknown-host",
    }


def _run_async(factory) -> Any:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(factory())
    # 探活 CLI 是同步入口；真在事件循环里被调用时换线程。
    import concurrent.futures

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(lambda: asyncio.run(factory())).result()


def _exc_text(exc: BaseException) -> str:
    """把 ExceptionGroup 里的真实原因摊开，别只报 "unhandled errors in a TaskGroup"。"""

    parts = [f"{type(exc).__name__}: {exc}"]
    for sub in getattr(exc, "exceptions", None) or []:
        if isinstance(sub, BaseException):
            parts.append(_exc_text(sub))
    # 去重并保留顺序
    seen: set[str] = set()
    unique: list[str] = []
    for part in parts:
        if part not in seen:
            seen.add(part)
            unique.append(part)
    return " | ".join(unique)


def _probe_stdio(entry: Entry, *, cwd: Path, timeout: float) -> dict[str, str]:
    ref = entry.exec_ref
    command = expand_command(str(ref.get("command", "")))
    args = [str(x) for x in (ref.get("args") or [])]
    tool_name = str(ref.get("tool") or entry.name)
    if not command:
        return _result(UNAVAILABLE, "stdio.handshake", "stdio 条目缺少 command")
    # 先做一次纯静态的模块检查，避免只报 "Connection closed" 这种没有信息量的原因。
    if args[:1] == ["-m"] and len(args) > 1:
        root_text = str(cwd)
        inserted = root_text not in sys.path
        if inserted:
            sys.path.insert(0, root_text)
        try:
            spec = find_spec(args[1])
        except (ImportError, ValueError):
            spec = None
        finally:
            if inserted:
                try:
                    sys.path.remove(root_text)
                except ValueError:
                    pass
        if spec is None:
            return _result(
                UNAVAILABLE,
                "stdio.module",
                f"服务模块不存在或不可导入：{args[1]}（cwd={cwd}）",
            )

    async def _handshake() -> dict[str, str]:
        from mcp import ClientSession
        from mcp.client.stdio import StdioServerParameters, stdio_client

        params = StdioServerParameters(command=command, args=args, cwd=str(cwd))
        async with stdio_client(params) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                listed = await session.list_tools()
                names = {tool.name for tool in listed.tools}
                if tool_name not in names:
                    return _result(
                        UNAVAILABLE,
                        "stdio.handshake",
                        f"握手成功但工具列表里没有 {tool_name!r}（有：{sorted(names)}）",
                    )
                return _result(READY, "stdio.handshake", f"initialize + tools/list 成功，含 {tool_name!r}")

    last_error: BaseException | None = None
    for _attempt in range(2):  # 冷启动可能超过单次超时，重试一次再判死。
        try:
            return _run_async(lambda: asyncio.wait_for(_handshake(), timeout=timeout))
        except Exception as exc:  # noqa: BLE001 - 统一归因
            last_error = exc
    if isinstance(last_error, asyncio.TimeoutError):
        return _result(UNAVAILABLE, "stdio.handshake", f"握手超时（{timeout:g}s × 2）")
    text = _exc_text(last_error) if last_error else "unknown"
    lowered = text.lower()
    if "no module named" in lowered or "modulenotfound" in lowered:
        reason = f"服务模块不存在或无法导入（{text[:180]}）"
    elif "enoent" in lowered or "no such file" in lowered or "cannot find" in lowered:
        reason = f"进程无法启动（{text[:180]}）"
    else:
        reason = f"握手失败（{text[:180]}）"
    return _result(UNAVAILABLE, "stdio.handshake", reason)


def _probe_http(entry: Entry, *, timeout: float) -> dict[str, str]:
    ref = entry.exec_ref
    url = str(ref.get("url", ""))
    tool_name = str(ref.get("tool") or entry.name)
    if not url:
        return _result(UNAVAILABLE, "http.handshake", "HTTP 条目缺少 url")

    async def _handshake() -> dict[str, str]:
        from mcp import ClientSession
        from mcp.client.streamable_http import streamablehttp_client

        async with streamablehttp_client(url, timeout=timeout) as (read_stream, write_stream, _):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                listed = await session.list_tools()
                names = {tool.name for tool in listed.tools}
                if tool_name not in names:
                    return _result(
                        UNAVAILABLE,
                        "http.handshake",
                        f"握手成功但工具列表里没有 {tool_name!r}（有：{sorted(names)}）",
                    )
                return _result(READY, "http.handshake", f"initialize + tools/list 成功，含 {tool_name!r}")

    last_error: BaseException | None = None
    for _attempt in range(2):  # 冷启动/瞬时拒绝给一次重试
        try:
            return _run_async(lambda: asyncio.wait_for(_handshake(), timeout=timeout))
        except Exception as exc:  # noqa: BLE001 - 统一归因
            last_error = exc
    if isinstance(last_error, asyncio.TimeoutError):
        return _result(UNAVAILABLE, "http.handshake", f"握手超时（{timeout:g}s × 2）")
    return _result(
        UNAVAILABLE,
        "http.handshake",
        f"连接失败：{_exc_text(last_error)[:180] if last_error else 'unknown'}",
    )


def _probe_cli(entry: Entry) -> dict[str, str]:
    ref = entry.exec_ref
    command = expand_command(str(ref.get("command", "")))
    if not command:
        return _result(UNAVAILABLE, "cli.resolve", "cli 条目缺少 command")
    try:
        parts = shlex.split(command, posix=os.name != "nt")
    except ValueError:
        parts = [command]
    executable = parts[0] if parts else command
    resolved = shutil.which(executable) or (executable if Path(executable).is_file() else None)
    if not resolved:
        return _result(UNAVAILABLE, "cli.resolve", f"可执行文件不存在：{executable!r}")
    return _result(
        READY,
        "cli.resolve",
        f"可执行文件可解析：{resolved}（只验证存在，未验证具体子命令参数）",
    )


def probe_entry(
    entry: Entry,
    *,
    cwd: str | Path | None = None,
    timeout: float = 5.0,
    no_probe: bool = False,
) -> dict[str, str]:
    """对单条 tool 做无副作用探活；无法验证时返回 unknown，而不是 ready。"""

    if entry.kind != KIND_TOOL:
        return _result(UNKNOWN, "n/a", "未验证：availability 只对 tool 探活")
    if no_probe:
        return _result(UNKNOWN, "none", "未验证：--no-probe，未执行任何探针")

    adapter = str(entry.exec_ref.get("adapter", ""))
    if adapter in {"mcp_stdio", "mcp_http"} and find_spec("mcp") is None:
        return _result(
            UNKNOWN,
            f"{adapter}.handshake",
            "未验证：探活器所在解释器缺少 mcp 依赖，无法握手",
        )
    if adapter == "mcp_stdio":
        return _probe_stdio(entry, cwd=Path(cwd) if cwd else ROOT, timeout=timeout)
    if adapter == "mcp_http":
        return _probe_http(entry, timeout=timeout)
    if adapter == "cli":
        return _probe_cli(entry)
    return _result(
        UNKNOWN,
        "none",
        f"未验证：没有为 adapter {adapter!r} 声明无副作用探针",
    )


def probe_catalog(
    entries: Iterable[Entry],
    *,
    cwd: str | Path | None = None,
    timeout: float = 5.0,
    no_probe: bool = False,
    ttl_seconds: int = 86400,
) -> dict[str, Any]:
    """对 catalog 里的全部 tool 逐个探活，返回可落盘的快照。"""

    tools = [entry for entry in entries if entry.kind == KIND_TOOL]
    records: dict[str, dict[str, Any]] = {}
    distribution = {value: 0 for value in VALUES}
    started = time.perf_counter()
    for entry in sorted(tools, key=lambda item: item.id):
        record = probe_entry(entry, cwd=cwd, timeout=timeout, no_probe=no_probe)
        record["name"] = entry.name
        records[entry.id] = record
        distribution[record["availability"]] += 1
    return {
        "generated_at": _now(),
        "host": platform.node() or "unknown-host",
        "ttl_seconds": int(ttl_seconds),
        "probe_seconds": round(time.perf_counter() - started, 3),
        "distribution": distribution,
        "entries": records,
    }


def load_snapshot(path: str | Path) -> dict[str, dict[str, Any]]:
    """读 availability 快照；坏文件抛 ValueError（装配阶段就该失败，不静默）。"""

    snapshot_path = Path(path)
    data = json.loads(snapshot_path.read_text(encoding="utf-8"))
    entries = data.get("entries") if isinstance(data, dict) else None
    if not isinstance(entries, dict):
        raise ValueError(f"{snapshot_path} 缺少 entries 对象")
    out: dict[str, dict[str, Any]] = {}
    for ident, record in entries.items():
        if not isinstance(record, dict):
            raise ValueError(f"{snapshot_path} 的 {ident!r} 不是对象")
        value = record.get("availability")
        if value not in VALUES:
            raise ValueError(f"{snapshot_path} 的 {ident!r} availability 非法: {value!r}")
        if value == UNKNOWN and not str(record.get("reason", "")).strip():
            raise ValueError(f"{snapshot_path} 的 {ident!r} 标了 unknown 却没写 reason")
        out[str(ident)] = dict(record)
    return out


def render_table(snapshot: dict[str, Any]) -> str:
    lines = ["id\tname\tavailability\tprobe\treason"]
    for ident, record in snapshot["entries"].items():
        lines.append(
            f"{ident}\t{record.get('name', '')}\t{record.get('availability')}\t"
            f"{record.get('probe', '')}\t{record.get('reason', '')}"
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="逐个探活 catalog 里的 15 个 tool（无副作用）")
    parser.add_argument("--catalog", default=str(DEFAULT_CATALOG))
    parser.add_argument("--out", default=str(DEFAULT_OUT), help="availability 快照输出路径")
    parser.add_argument("--timeout", type=float, default=5.0)
    parser.add_argument("--ttl", type=int, default=86400)
    parser.add_argument("--no-probe", action="store_true", help="不探活，全部标 unknown（未验证）")
    parser.add_argument("--check", action="store_true", help="存在 unknown 时退出码 1")
    args = parser.parse_args(argv)

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")

    from app.main import JsonlCatalog

    catalog = JsonlCatalog(args.catalog)
    snapshot = probe_catalog(
        catalog.entries(),
        timeout=args.timeout,
        no_probe=args.no_probe,
        ttl_seconds=args.ttl,
    )
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print(render_table(snapshot))
    print(json.dumps(snapshot["distribution"], ensure_ascii=False), file=sys.stderr)
    print(f"wrote {out}（{len(snapshot['entries'])} tools）", file=sys.stderr)
    if args.check and snapshot["distribution"].get(UNKNOWN, 0):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
