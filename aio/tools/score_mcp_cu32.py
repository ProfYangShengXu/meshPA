"""CU-32：对 52 条可入 MCP 候选按「关键词命中 + 星标」打分并分配角色。

* 候选 = data/reserve/index.jsonl 中 id 以 mcp. 开头、verdict != reject、
  有 meta.json 且至少带 remotes / packages 的条目（52 条）。
* 关键词在 title + name + description 上匹配：title/name 命中 ×3，
  description 命中 ×1；ASCII 按词首前缀，中文按子串（与 CU-31 同口径）。
* star_term = min(5.0, log10(1 + stars))，score = kw + star_term。
* kw==0 的角色不进；同一个 mcp 最多进 2 个角色（按 score 取前 2）。
* 结果写 tools/mcp_scores_cu32.json；同时给出新探候选排序（排除已探 20 条
  与 oci/mcpb 不支持传输，按所有角色中的最高分排序取前 20）。
"""

from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
RESERVE = ROOT / "data" / "reserve"
PROBE_CU29 = ROOT / "data" / "mcp_probe_cu29.json"
KEYWORDS = ROOT / "tools" / "role_keywords_mcp_cu32.json"
OUTPUT = ROOT / "tools" / "mcp_scores_cu32.json"

ROLE_ORDER = [
    "coder",
    "reviewer",
    "designer",
    "researcher",
    "crawler",
    "analyst",
    "ops",
    "writer",
    "hermes",
]
MAX_ROLES_PER_MCP = 2
MAX_NEW_PROBES = 20


def _count(text: str, keyword: str) -> int:
    key = keyword.lower()
    if not key:
        return 0
    if key.isascii():
        pattern = r"(?<![a-z0-9])" + re.escape(key)
        return len(re.findall(pattern, text))
    return text.count(key)


def load_keywords(path: Path = KEYWORDS) -> dict[str, Any]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    return raw


def _clean_name(name: str) -> str:
    text = str(name or "").lower()
    for prefix in ("mcp.io.github.", "io.github.", "mcp.", "com.", "app.", "ai.", "dev."):
        if text.startswith(prefix):
            text = text[len(prefix) :]
    return text.replace("/", " ")


def score_text(title: str, name: str, description: str, words: list[str], weights: dict[str, int]) -> int:
    title_text = f"{title} {name}".lower()
    # 避免 owner/registry 前缀里的 github 被 git 关键词误命中。
    title_text = title_text.replace("github", "gh")
    desc_text = str(description or "").lower().replace("github", "gh")
    title_hits = sum(_count(title_text, word) for word in words)
    desc_hits = sum(_count(desc_text, word) for word in words)
    return int(weights.get("title_name", 3)) * title_hits + int(weights.get("description", 1)) * desc_hits


def _is_valid_remote(remote: dict[str, Any]) -> bool:
    url = str(remote.get("url") or "")
    kind = str(remote.get("type") or "")
    return (
        kind in {"streamable-http", "streamableHttp", "sse"}
        and url.startswith(("http://", "https://"))
        and "{" not in url
        and "}" not in url
    )


def has_supported_transport(meta: dict[str, Any]) -> bool:
    if any(_is_valid_remote(r) for r in meta.get("remotes") or []):
        return True
    return any(p.get("registryType") in {"npm", "pypi"} for p in meta.get("packages") or [])


def load_candidates() -> list[dict[str, Any]]:
    rows = [
        json.loads(line)
        for line in (RESERVE / "index.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    out: list[dict[str, Any]] = []
    for row in rows:
        if not str(row.get("id", "")).startswith("mcp."):
            continue
        if row.get("verdict") == "reject":
            continue
        meta_path = RESERVE / row["id"] / "meta.json"
        if not meta_path.is_file():
            continue
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        if not (meta.get("remotes") or meta.get("packages")):
            continue
        out.append(
            {
                "id": row["id"],
                "stars": int(row.get("stars") or 0),
                "verdict": row.get("verdict"),
                "title": str(meta.get("title") or ""),
                "name": str(meta.get("name") or ""),
                "description": str(meta.get("description") or ""),
                "remotes": meta.get("remotes") or [],
                "packages": meta.get("packages") or [],
                "supported_transport": has_supported_transport(meta),
            }
        )
    out.sort(key=lambda item: (-item["stars"], item["id"]))
    return out


def score_all() -> dict[str, Any]:
    kw_cfg = load_keywords()
    words_by_role: dict[str, list[str]] = kw_cfg["keywords"]
    weights: dict[str, int] = kw_cfg.get("weights") or {}
    order = [role for role in ROLE_ORDER if role in words_by_role]
    order.extend(role for role in words_by_role if role not in order)

    candidates = load_candidates()
    probe_cu29 = json.loads(PROBE_CU29.read_text(encoding="utf-8"))
    probed_status = {server["id"]: server["probe"] for server in probe_cu29["servers"]}
    probed_slugs = {server["id"]: server["slug"] for server in probe_cu29["servers"]}

    scored_rows: list[dict[str, Any]] = []
    role_scores_raw: dict[str, dict[str, dict[str, Any]]] = {role: {} for role in order}
    for cand in candidates:
        star_term = min(5.0, math.log10(1 + cand["stars"]))
        per_role: dict[str, dict[str, Any]] = {}
        for role in order:
            kw = score_text(
                cand["title"], cand["name"], cand["description"], words_by_role[role], weights
            )
            if kw <= 0:
                continue
            per_role[role] = {
                "kw": kw,
                "star_term": round(star_term, 6),
                "score": round(kw + star_term, 6),
            }
        ranked_roles = sorted(
            per_role.items(), key=lambda item: (-item[1]["score"], order.index(item[0]))
        )
        assigned = [role for role, _ in ranked_roles[:MAX_ROLES_PER_MCP]]
        for role in assigned:
            role_scores_raw[role][cand["id"]] = per_role[role]
        best_role, best = ranked_roles[0] if ranked_roles else ("", {"kw": 0, "star_term": round(star_term, 6), "score": 0.0})
        scored_rows.append(
            {
                "id": cand["id"],
                "stars": cand["stars"],
                "star_term": round(star_term, 6),
                "title": cand["title"],
                "roles": assigned,
                "best_role": best_role,
                "best_score": best["score"],
                "per_role": per_role,
                "supported_transport": cand["supported_transport"],
                "probe_status_cu29": probed_status.get(cand["id"], "unprobed"),
                "slug_cu29": probed_slugs.get(cand["id"], ""),
            }
        )

    scored_rows.sort(key=lambda row: (-row["best_score"], -row["stars"], row["id"]))

    # 新探候选：未探过、且非仅 oci/mcpb（有受支持传输），按所有角色最高分排序。
    new_candidates = [
        row
        for row in scored_rows
        if row["probe_status_cu29"] == "unprobed" and row["supported_transport"]
    ]
    new_candidates.sort(key=lambda row: (-row["best_score"], -row["stars"], row["id"]))
    selected_new = [row["id"] for row in new_candidates[:MAX_NEW_PROBES]]
    excluded_unsupported = [
        row["id"]
        for row in scored_rows
        if row["probe_status_cu29"] == "unprobed" and not row["supported_transport"]
    ]

    role_scores: dict[str, list[dict[str, Any]]] = {}
    for role in order:
        items = [
            {"id": ident, **payload}
            for ident, payload in role_scores_raw[role].items()
        ]
        items.sort(key=lambda item: (-item["score"], item["id"]))
        role_scores[role] = items

    return {
        "cu": "CU-32",
        "candidate_count": len(scored_rows),
        "keywords_file": "tools/role_keywords_mcp_cu32.json",
        "scoring": {
            "kw": "title+name 命中×3 + description 命中×1",
            "star_term": "min(5.0, log10(1 + stars))",
            "score": "kw + star_term",
            "max_roles_per_mcp": MAX_ROLES_PER_MCP,
        },
        "probed_cu29_ids": sorted(probed_status),
        "new_candidates_ranked": [row["id"] for row in new_candidates],
        "selected_new_probe_ids": selected_new,
        "excluded_unsupported_ids": excluded_unsupported,
        "rows": scored_rows,
        "role_scores": role_scores,
    }


def main() -> int:
    payload = score_all()
    OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"candidates={payload['candidate_count']} new_eligible={len(payload['new_candidates_ranked'])}")
    print("TOP15:")
    for row in payload["rows"][:15]:
        print(
            f"  {row['id']} stars={row['stars']} star_term={row['star_term']:.3f} "
            f"best={row['best_score']:.3f} roles={','.join(row['roles'])} "
            f"probe={row['probe_status_cu29']}"
        )
    print("SELECTED_NEW_20:")
    for ident in payload["selected_new_probe_ids"]:
        print(" ", ident)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
