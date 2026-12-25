"""CU-29: probe top-20 non-OCI MCP reserve candidates and build probe table.

Only reads data/reserve/**, writes data/mcp_probe_cu29.json. Does not touch
catalog.jsonl, capability_objects.toml, or reserve verdicts.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
RESERVE_DIR = ROOT / "data" / "reserve"
DEFAULT_OUT = ROOT / "data" / "mcp_probe_cu29.json"

PROBE_TIMEOUT = 25.0
MAX_SERVERS = 20
MAX_TOOLS = 5

# Stable, human-recognizable slugs for the selected servers.
SLUGS = {
    "mcp.io.github.d4vinci-scrapling": "scrapling",
    "mcp.io.github.ruvnet-ruflo": "ruflo",
    "mcp.io.github.upstash-context7": "context7",
    "mcp.io.github.chromedevtools-chrome-devtools-mcp": "chrome-devtools",
    "mcp.io.github.deusdata-codebase-memory-mcp": "codebase-memory",
    "mcp.io.github.amruthpillai-reactive-resume": "reactive-resume",
    "mcp.io.github.oraios-serena": "serena",
    "mcp.io.github.xerj-org-xerj": "xerj",
    "mcp.app.pascal-editor": "pascal-editor",
    "mcp.io.github.activepieces-activepieces": "activepieces",
    "mcp.io.github.zhouxiaoka-autoclip-mcp": "autoclip",
    "mcp.com.apify-apify-mcp-server": "apify",
    "mcp.io.github.kajisho5-ffmpeg-skill": "ffmpeg-skill",
    "mcp.io.github.open-metadata-openmetadata-mcp": "openmetadata",
    "mcp.io.github.spree-ecommerce-b2b-marketplace": "spree",
    "mcp.io.github.mobile-next-mobile-mcp": "mobile",
    "mcp.io.github.mutonby-openshorts": "openshorts",
    "mcp.io.github.awslabs-mcp-server-for-oscal": "oscal",
    "mcp.io.github.firecrawl-firecrawl-mcp-server": "firecrawl",
    "mcp.io.github.marker-inc-korea-autorag": "autorag",
}


def _exc_text(exc: BaseException) -> str:
    parts = [f"{type(exc).__name__}: {exc}"]
    for sub in getattr(exc, "exceptions", None) or []:
        if isinstance(sub, BaseException):
            parts.append(_exc_text(sub))
    seen: set[str] = set()
    unique: list[str] = []
    for part in parts:
        if part not in seen:
            seen.add(part)
            unique.append(part)
    return " | ".join(unique)


def _is_valid_remote(remote: dict[str, Any]) -> bool:
    url = str(remote.get("url") or "")
    kind = str(remote.get("type") or "")
    return (
        kind in {"streamable-http", "streamableHttp", "sse"}
        and url.startswith(("http://", "https://"))
        and "{" not in url
        and "}" not in url
    )


def load_candidates() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    rows: list[dict[str, Any]] = []
    with (RESERVE_DIR / "index.jsonl").open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    candidates: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for row in rows:
        if not str(row.get("id", "")).startswith("mcp."):
            continue
        if row.get("verdict") == "reject":
            continue
        meta_path = RESERVE_DIR / row["id"] / "meta.json"
        if not meta_path.is_file():
            continue
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        if not (meta.get("remotes") or meta.get("packages")):
            continue
        candidates.append((row, meta))
    candidates.sort(key=lambda item: (-(int(item[0].get("stars") or 0)), item[0]["id"]))

    selected: list[dict[str, Any]] = []
    skipped_oci: list[dict[str, Any]] = []
    for row, meta in candidates:
        packages = meta.get("packages") or []
        has_supported = any(_is_valid_remote(r) for r in meta.get("remotes") or []) or any(
            p.get("registryType") in {"npm", "pypi"} for p in packages
        )
        if not has_supported and packages and all(p.get("registryType") == "oci" for p in packages):
            skipped_oci.append(
                {
                    "id": row["id"],
                    "repo": row.get("repo"),
                    "url": row.get("url"),
                    "stars": row.get("stars"),
                    "license": row.get("license"),
                    "license_state": row.get("license_state"),
                    "packages": packages,
                    "remotes": meta.get("remotes") or [],
                    "reason": "oci_skipped",
                }
            )
            continue
        if len(selected) >= MAX_SERVERS:
            break
        selected.append(
            {
                "id": row["id"],
                "slug": SLUGS.get(row["id"], row["id"].rsplit(".", 1)[-1].lower()),
                "repo": row.get("repo"),
                "url": row.get("url"),
                "stars": row.get("stars"),
                "license": row.get("license"),
                "license_state": row.get("license_state"),
                "license_source": row.get("license_source"),
                "title": meta.get("title") or "",
                "description": meta.get("description") or "",
                "remotes": meta.get("remotes") or [],
                "packages": packages,
            }
        )
    return selected, skipped_oci


def choose_transports(server: dict[str, Any]) -> tuple[list[dict[str, Any]], str]:
    candidates: list[dict[str, Any]] = []
    seen: set[tuple[str, tuple[str, ...]]] = set()
    for remote in server.get("remotes") or []:
        if _is_valid_remote(remote):
            key = ("http", (str(remote["url"]),))
            if key not in seen:
                seen.add(key)
                candidates.append(
                    {
                        "transport": "http",
                        "adapter": "mcp_http",
                        "url": remote["url"],
                        "remote_type": remote.get("type"),
                    }
                )
    packages = server.get("packages") or []
    for registry, transport, command, make_args in (
        ("npm", "npm", "npx", lambda ident: ["-y", ident]),
        ("pypi", "pypi", "uvx", lambda ident: [ident]),
    ):
        for package in packages:
            if package.get("registryType") == registry and package.get("identifier"):
                args = make_args(str(package["identifier"]))
                key = (transport, tuple(args))
                if key not in seen:
                    seen.add(key)
                    candidates.append(
                        {
                            "transport": transport,
                            "adapter": "mcp_stdio",
                            "command": command,
                            "args": args,
                            "package": package,
                        }
                    )
    if candidates:
        return candidates, ""
    remotes = server.get("remotes") or []
    if remotes:
        return [], "invalid_or_placeholder_remote_url"
    kinds = sorted({str(p.get("registryType")) for p in packages})
    return [], f"unsupported_transport: {','.join(kinds) or 'none'}"


async def _http_probe(url: str, timeout: float) -> list[dict[str, Any]]:
    from datetime import timedelta
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client

    async def inner() -> list[dict[str, Any]]:
        async with streamablehttp_client(url, timeout=timeout) as (read_stream, write_stream, _):
            async with ClientSession(
                read_stream, write_stream, read_timeout_seconds=timedelta(seconds=timeout)
            ) as session:
                await session.initialize()
                listed = await session.list_tools()
                return [_tool_record(tool) for tool in listed.tools]

    return await asyncio.wait_for(inner(), timeout=timeout)


def _tool_record(tool: Any) -> dict[str, Any]:
    schema = getattr(tool, "inputSchema", None)
    if schema is None:
        schema = {}
    elif hasattr(schema, "model_dump"):
        schema = schema.model_dump(exclude_none=True)
    elif not isinstance(schema, dict):
        schema = dict(schema or {})
    return {
        "name": str(getattr(tool, "name", "")),
        "description": str(getattr(tool, "description", "") or ""),
        "inputSchema": schema,
    }


async def _stdio_probe(command: str, args: list[str], timeout: float, log_path: Path) -> list[dict[str, Any]]:
    from datetime import timedelta
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    async def inner() -> list[dict[str, Any]]:
        params = StdioServerParameters(command=command, args=args)
        with log_path.open("a", encoding="utf-8") as errlog:
            async with stdio_client(params, errlog=errlog) as (read_stream, write_stream):
                async with ClientSession(
                    read_stream,
                    write_stream,
                    read_timeout_seconds=timedelta(seconds=timeout),
                ) as session:
                    await session.initialize()
                    listed = await session.list_tools()
                    return [_tool_record(tool) for tool in listed.tools]

    try:
        return await asyncio.wait_for(inner(), timeout=timeout)
    except asyncio.TimeoutError:
        raise TimeoutError(f"probe timeout after {timeout:g}s")


async def probe_one(server: dict[str, Any], semaphore: asyncio.Semaphore) -> dict[str, Any]:
    transports, missing_reason = choose_transports(server)
    result: dict[str, Any] = {
        "id": server["id"],
        "slug": server["slug"],
        "repo": server["repo"],
        "url": server["url"],
        "stars": server["stars"],
        "license": server["license"],
        "license_state": server["license_state"],
        "remotes": server.get("remotes") or [],
        "packages": server.get("packages") or [],
        "title": server["title"],
        "description": server["description"],
        "transport": transports[0]["transport"] if transports else "none",
        "transport_spec": transports[0] if transports else None,
        "attempts": [],
        "probe": "failed",
        "reason": missing_reason,
        "elapsed_s": 0.0,
        "tools_count": 0,
        "expanded_count": 0,
        "tools": [],
    }
    started = time.perf_counter()
    log_dir = ROOT / "data" / ".cu29_probe_logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    for index, transport in enumerate(transports):
        attempt_log = log_dir / f"{server['slug']}-{index}.log"
        attempt_log.write_text("", encoding="utf-8")
        attempt: dict[str, Any] = {
            "transport": transport["transport"],
            "adapter": transport["adapter"],
            "spec": {k: v for k, v in transport.items() if k != "package"},
            "probe": "failed",
            "elapsed_s": 0.0,
            "reason": "",
        }
        attempt_started = time.perf_counter()
        try:
            async with semaphore:
                if transport["transport"] == "http":
                    tools = await _http_probe(transport["url"], PROBE_TIMEOUT)
                else:
                    tools = await _stdio_probe(
                        transport["command"], transport["args"], PROBE_TIMEOUT, attempt_log
                    )
            selected_tools = tools[:MAX_TOOLS]
            attempt["probe"] = "ok"
            attempt["reason"] = ""
            result["transport"] = transport["transport"]
            result["transport_spec"] = transport
            result["tools_count"] = len(tools)
            result["expanded_count"] = len(selected_tools)
            result["tools"] = selected_tools
            result["probe"] = "ok"
            result["reason"] = ""
            result["attempts"].append(attempt)
            break
        except BaseException as exc:  # noqa: BLE001
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            reason_text = _exc_text(exc)
            try:
                tail = attempt_log.read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                tail = ""
            if tail:
                reason_text = f"{reason_text} | stderr: {tail[-300:]}"
            attempt["reason"] = reason_text[:1000]
            result["reason"] = attempt["reason"]
            result["attempts"].append(attempt)
        finally:
            attempt["elapsed_s"] = round(time.perf_counter() - attempt_started, 2)
    result["elapsed_s"] = round(time.perf_counter() - started, 2)
    try:
        for leftover in log_dir.glob(f"{server['slug']}-*.log"):
            leftover.unlink()
        if not any(log_dir.glob("*.log")):
            log_dir.rmdir()
    except OSError:
        pass
    return result


async def run(*, allow: set[str] | None = None, concurrency: int = 4, timeout: float = PROBE_TIMEOUT) -> dict[str, Any]:
    global PROBE_TIMEOUT
    PROBE_TIMEOUT = timeout
    selected, skipped_oci = load_candidates()
    if allow:
        selected = [server for server in selected if server["slug"] in allow]
    semaphore = asyncio.Semaphore(concurrency)
    servers = await asyncio.gather(*(probe_one(server, semaphore) for server in selected))
    return {
        "generated_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "probe_timeout_s": PROBE_TIMEOUT,
        "selected_count": len(servers),
        "ok_count": sum(1 for s in servers if s["probe"] == "ok"),
        "failed_count": sum(1 for s in servers if s["probe"] != "ok"),
        "expanded_total": sum(s["expanded_count"] for s in servers),
        "skipped_oci": skipped_oci,
        "servers": servers,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default=str(DEFAULT_OUT))
    parser.add_argument("--timeout", type=float, default=PROBE_TIMEOUT)
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--slugs", default="")
    args = parser.parse_args(argv)
    allow = {x.strip() for x in args.slugs.split(",") if x.strip()} or None
    payload = asyncio.run(run(allow=allow, concurrency=args.concurrency, timeout=args.timeout))
    out = Path(args.out)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    for server in payload["servers"]:
        print(
            f"{server['id']} stars={server['stars']} transport={server['transport']} "
            f"probe={server['probe']} tools={server['tools_count']} expanded={server['expanded_count']} "
            f"elapsed={server['elapsed_s']}s reason={server['reason'][:160]}"
        )
    print(
        f"selected={payload['selected_count']} ok={payload['ok_count']} "
        f"failed={payload['failed_count']} expanded={payload['expanded_total']} "
        f"skipped_oci={len(payload['skipped_oci'])} -> {out}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
