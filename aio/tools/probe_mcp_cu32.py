"""CU-32：按角色打分排序后，探测前 20 条尚未探过的非 OCI/mcpb MCP 候选。

只读 data/reserve/** 与 tools/mcp_scores_cu32.json，写 data/mcp_probe_cu32.json。
每个候选 25s 超时，失败保留原因；通过的 server 取前 5 个 tool。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import probe_mcp_cu29 as base

ROOT = Path(__file__).resolve().parent.parent
RESERVE_DIR = ROOT / "data" / "reserve"
SCORES_PATH = ROOT / "tools" / "mcp_scores_cu32.json"
DEFAULT_OUT = ROOT / "data" / "mcp_probe_cu32.json"

PROBE_TIMEOUT = 25.0
MAX_SERVERS = 20
MAX_TOOLS = 5
CONCURRENCY = 5

SLUGS = {
    "mcp.io.github.haris-musa-excel-mcp-server": "excel-mcp",
    "mcp.io.github.bytebase-dbhub": "dbhub",
    "mcp.io.github.54yyyu-zotero-mcp": "zotero",
    "mcp.io.github.vitali87-code-graph-rag": "code-graph-rag",
    "mcp.io.github.atilaahmettaner-tradingmcp": "tradingmcp",
    "mcp.io.github.ivanmurzak-unity-mcp": "unity",
    "mcp.io.github.vybenetwork-solana-mcp-vybe": "vybe",
    "mcp.io.github.cocoindex-io-cocoindex-code": "cocoindex-code",
    "mcp.io.github.blazickjp-arxiv-mcp-server": "arxiv",
    "mcp.io.github.jerbouma-financetoolkit": "financetoolkit",
    "mcp.io.github.llmsresearch-paperbanana": "paperbanana",
    "mcp.dev.remocn-remocn": "remocn",
    "mcp.io.github.get-concord-ai-concord-mcp": "concord",
    "mcp.io.github.chrisryugj-kordoc": "kordoc",
    "mcp.io.github.chrisryugj-korean-law-mcp": "korean-law",
    "mcp.io.github.jgravelle-jcodemunch-mcp": "jcodemunch",
    "mcp.io.github.brightdata-brightdata-mcp": "brightdata",
    "mcp.io.github.zereight-gitlab-mcp": "gitlab",
    "mcp.ai.klavis-strata": "strata",
    "mcp.io.github.knockoutez-wigolo": "wigolo",
}


def load_selected(scores: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    rows = [
        json.loads(line)
        for line in (RESERVE_DIR / "index.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    by_id = {row["id"]: row for row in rows}
    score_by_id = {row["id"]: row for row in scores["rows"]}
    selected: list[dict[str, Any]] = []
    unsupported: list[dict[str, Any]] = []
    for ident in scores.get("selected_new_probe_ids") or []:
        if len(selected) >= MAX_SERVERS:
            break
        row = by_id[ident]
        meta = json.loads((RESERVE_DIR / ident / "meta.json").read_text(encoding="utf-8"))
        score = score_by_id[ident]
        slug = SLUGS.get(ident) or ident.rsplit(".", 1)[-1].lower()
        server = {
            "id": ident,
            "slug": slug,
            "repo": row.get("repo"),
            "url": row.get("url"),
            "stars": row.get("stars"),
            "license": row.get("license"),
            "license_state": row.get("license_state"),
            "license_source": row.get("license_source"),
            "title": meta.get("title") or "",
            "description": meta.get("description") or "",
            "remotes": meta.get("remotes") or [],
            "packages": meta.get("packages") or [],
            "score": score["best_score"],
            "roles": score["roles"],
        }
        transports, missing_reason = base.choose_transports(server)
        if not transports:
            unsupported.append(
                {
                    "id": ident,
                    "slug": slug,
                    "packages": server["packages"],
                    "remotes": server["remotes"],
                    "reason": missing_reason or "unsupported_transport",
                }
            )
            continue
        selected.append(server)
    return selected, unsupported


async def probe_one(server: dict[str, Any], semaphore: asyncio.Semaphore, timeout: float) -> dict[str, Any]:
    transports, missing_reason = base.choose_transports(server)
    result: dict[str, Any] = {
        "id": server["id"],
        "slug": server["slug"],
        "repo": server["repo"],
        "url": server["url"],
        "stars": server["stars"],
        "license": server["license"],
        "license_state": server["license_state"],
        "title": server["title"],
        "description": server["description"],
        "score": server["score"],
        "roles": server["roles"],
        "remotes": server.get("remotes") or [],
        "packages": server.get("packages") or [],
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
    log_dir = ROOT / "data" / ".cu32_probe_logs"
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
                    tools = await base._http_probe(transport["url"], timeout)
                else:
                    tools = await base._stdio_probe(
                        transport["command"], transport["args"], timeout, attempt_log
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
            reason_text = base._exc_text(exc)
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


async def run(
    *, allow: set[str] | None = None, concurrency: int = CONCURRENCY, timeout: float = PROBE_TIMEOUT
) -> dict[str, Any]:
    scores = json.loads(SCORES_PATH.read_text(encoding="utf-8"))
    selected, unsupported = load_selected(scores)
    if allow:
        selected = [server for server in selected if server["slug"] in allow]
    semaphore = asyncio.Semaphore(concurrency)
    servers = await asyncio.gather(
        *(probe_one(server, semaphore, timeout) for server in selected)
    )
    return {
        "generated_at": datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z"),
        "probe_timeout_s": timeout,
        "selected_count": len(servers),
        "ok_count": sum(1 for s in servers if s["probe"] == "ok"),
        "failed_count": sum(1 for s in servers if s["probe"] != "ok"),
        "expanded_total": sum(s["expanded_count"] for s in servers),
        "excluded_unsupported": unsupported,
        "servers": servers,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default=str(DEFAULT_OUT))
    parser.add_argument("--timeout", type=float, default=PROBE_TIMEOUT)
    parser.add_argument("--concurrency", type=int, default=CONCURRENCY)
    parser.add_argument("--slugs", default="")
    args = parser.parse_args(argv)
    allow = {x.strip() for x in args.slugs.split(",") if x.strip()} or None
    payload = asyncio.run(
        run(allow=allow, concurrency=args.concurrency, timeout=args.timeout)
    )
    out = Path(args.out)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    for server in payload["servers"]:
        print(
            f"{server['slug']:<15} probe={server['probe']:<6} tools={server['tools_count']:<3} "
            f"elapsed={server['elapsed_s']:>5}s reason={server['reason'][:120]}"
        )
    print(
        f"selected={payload['selected_count']} ok={payload['ok_count']} "
        f"failed={payload['failed_count']} expanded_total={payload['expanded_total']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
