"""CU-26 · 清空储备区后带 stars 重爬。

* skill：本地 skill-registry 分片（256 个，312,902 条），按 9 个角色各取 >=20 条，
  stars 降序，license_state=unknown 不拦；判据完全复用 ``tools.reserve_ingest``。
* mcp：GitHub search API ``topic:mcp-server`` 按 stars 降序取前 100~200 条，
  license / last_commit(pushed_at) 用 GitHub 字段，再回官方 MCP registry 按名字
  对回 description / remotes / packages；不真调 MCP server 探针，probe 写 n/a。
* 只写 ``data/reserve/``，不写 catalog；按 id 去重可续跑；每 100 条 checkpoint。
"""

from __future__ import annotations

import argparse
import heapq
import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import requests  # noqa: E402

from tools import reserve_ingest as ri  # noqa: E402

RESERVE_DIR = ri.DEFAULT_RESERVE_DIR
STATE_PATH = RESERVE_DIR / "crawl_state.json"
PROVENANCE_PATH = RESERVE_DIR / "provenance.jsonl"
GITHUB_SEARCH_URL = "https://api.github.com/search/repositories"
MCP_REGISTRY_URL = ri.MCP_REGISTRY_URL

ROLES = (
    "coder",
    "reviewer",
    "designer",
    "writer",
    "researcher",
    "crawler",
    "analyst",
    "ops",
    "hermes",
)

ROLE_KEYWORDS: dict[str, tuple[str, ...]] = {
    "coder": (
        "code", "coding", "developer", "programming", "software", "implement",
        "python", "javascript", "typescript", "golang", "rust", "java", "react",
        "frontend", "backend", "api", "refactor", "debug", "bug", "function",
        "library", "sdk", "cli", "compile", "build", "git", "github", "sql",
    ),
    "reviewer": (
        "review", "reviewer", "audit", "critique", "lint", "pull request",
        "code review", "compliance", "quality", "checklist", "inspect",
        "validate", "validation", "security review", "pr review",
    ),
    "designer": (
        "design", "designer", "figma", "css", "tailwind", "visual", "layout",
        "brand", "graphic", "illustration", "wireframe", "theme", "color",
        "typography", "ui", "ux", "user interface", "art direction",
    ),
    "writer": (
        "write", "writer", "writing", "docs", "documentation", "docstring",
        "blog", "copywriting", "content", "markdown", "editor", "translate",
        "translation", "article", "prose", "story", "humanize", "summarize",
        "rewrite", "essay", "newsletter", "email",
    ),
    "researcher": (
        "research", "researcher", "paper", "academic", "arxiv", "literature",
        "study", "science", "scientific", "investigate", "discover", "scholar",
        "reference", "cite", "citation", "knowledge", "survey", "experiment",
    ),
    "crawler": (
        "crawl", "crawler", "scrape", "scraper", "scraping", "spider",
        "playwright", "selenium", "puppeteer", "browser", "fetch", "web automation",
        "navigation", "web scraping", "headless", "automation",
    ),
    "analyst": (
        "analy", "analytics", "analyst", "statistic", "dataset", "metrics",
        "dashboard", "chart", "report", "visualization", "business intelligence",
        "benchmark", "measurement", "forecast", "insight", "kpi", "spreadsheet",
    ),
    "ops": (
        "devops", "ops", "deploy", "deployment", "docker", "kubernetes", "k8s",
        "ci/cd", "continuous integration", "server", "infra", "infrastructure",
        "monitor", "monitoring", "cloud", "sre", "terraform", "ansible", "linux",
        "bash", "shell", "systemd", "nginx", "backup", "pipeline", "container",
    ),
    "hermes": (
        "hermes", "agent", "orchestration", "orchestrat", "workflow", "multi-agent",
        "multi agent", "autonomous", "skill creator", "skill-creator",
        "context management", "memory", "self-improvement", "self improvement",
        "tool use", "router", "subagent",
    ),
}

ROLE_CATEGORIES: dict[str, set[str]] = {
    "designer": {"design", "creative"},
    "writer": {"documents", "writing"},
    "analyst": {"analysis", "data"},
    "ops": {"devops", "bash", "platform"},
    "hermes": {"orchestration", "agent", "workflow"},
}

COMPILED_ROLE_RES: dict[str, re.Pattern[str]] = {
    role: re.compile(
        r"(?<![a-z0-9])(?:" + "|".join(re.escape(k) for k in kws) + r")"
    )
    for role, kws in ROLE_KEYWORDS.items()
}


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime | None = None) -> str:
    return ri.iso(dt or now_utc())


def load_state(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def init_state(per_role: int) -> dict[str, Any]:
    return {
        "version": 2,
        "cu": "CU-26",
        "skill": {
            "per_role": per_role,
            "roles": {role: [] for role in ROLES},
            "written": 0,
            "skipped": 0,
        },
        "mcp": {
            "written": 0,
            "skipped": 0,
            "github_items": [],
            "enriched": [],
        },
        "checkpoints": [],
        "last_checkpoint_at": "",
    }


def _record_text(record: dict[str, Any]) -> str:
    tags = record.get("tags") or []
    if isinstance(tags, list):
        tags_text = " ".join(str(t) for t in tags)
    else:
        tags_text = str(tags)
    parts = (
        record.get("name"),
        record.get("description"),
        record.get("category"),
        tags_text,
        record.get("repo"),
        record.get("author"),
        record.get("source_url"),
    )
    return " ".join(str(p or "") for p in parts).lower()


def matching_roles(record: dict[str, Any]) -> list[str]:
    text = _record_text(record)
    category = str(record.get("category") or "").lower()
    matched: list[str] = []
    for role in ROLES:
        if role in ROLE_CATEGORIES and category in ROLE_CATEGORIES[role]:
            matched.append(role)
            continue
        if COMPILED_ROLE_RES[role].search(text):
            matched.append(role)
    return matched


def select_skill_candidates(
    root: Path, per_role: int, cap: int = 500
) -> dict[str, list[tuple[dict[str, Any], Path, str]]]:
    heaps: dict[str, list[tuple[tuple[int, float, int], dict[str, Any], Path]]] = {
        role: [] for role in ROLES
    }
    mtimes: dict[str, float] = {}
    seq = 0
    for record, shard in ri.iter_skill_candidates(root):
        roles = matching_roles(record)
        if not roles:
            continue
        shard_key = str(shard)
        mtime = mtimes.get(shard_key)
        if mtime is None:
            try:
                mtime = shard.stat().st_mtime
            except OSError:
                mtime = 0.0
            mtimes[shard_key] = mtime
        stars = ri._maybe_int(record.get("stars"))
        key = (stars if isinstance(stars, int) else -1, mtime, seq)
        seq += 1
        for role in roles:
            heap = heaps[role]
            if len(heap) < cap:
                heapq.heappush(heap, (key, record, shard))
            elif key > heap[0][0]:
                heapq.heapreplace(heap, (key, record, shard))

    selected: dict[str, list[tuple[dict[str, Any], Path, str]]] = {}
    taken_ids: set[str] = set()
    taken_files: set[tuple[str, str]] = set()
    for role in ROLES:
        ordered = sorted(heaps[role], key=lambda item: item[0], reverse=True)
        picked: list[tuple[dict[str, Any], Path, str]] = []
        for _key, record, shard in ordered:
            name = str(record.get("name") or "").strip()
            rid = ri.safe_id("skill", name)
            repo_path = (
                str(record.get("repo") or "").strip().lower(),
                str(record.get("path") or "").strip().lower(),
            )
            if rid in taken_ids:
                continue
            if repo_path[0] and repo_path in taken_files:
                continue
            taken_ids.add(rid)
            if repo_path[0]:
                taken_files.add(repo_path)
            picked.append((record, shard, role))
            if len(picked) >= per_role:
                break
        if len(picked) < per_role:
            raise RuntimeError(f"角色 {role} 只选到 {len(picked)} 条，不足 {per_role}")
        selected[role] = picked
    return selected


class Checkpointer:
    def __init__(self, state: dict[str, Any], index: dict[str, dict[str, Any]], state_path: Path):
        self.state = state
        self.index = index
        self.state_path = state_path
        self.since = 0

    def bump(self, source: str, role: str = "") -> None:
        self.since += 1
        if self.since >= 100:
            self.checkpoint(source, role, force=True)

    def checkpoint(self, source: str, role: str = "", force: bool = False) -> None:
        if not force and self.since < 100:
            return
        at = iso()
        entry: dict[str, Any] = {
            "at": at,
            "source": source,
            "since_previous": self.since,
            "index_rows": len(self.index),
        }
        if role:
            entry["role"] = role
        self.state["last_checkpoint_at"] = at
        self.state.setdefault("checkpoints", []).append(entry)
        save_state(self.state_path, self.state)
        self.since = 0


def _write_row(
    row: dict[str, Any],
    payload: dict[str, Any] | None,
    reserve_dir: Path,
    index: dict[str, dict[str, Any]],
) -> tuple[str, str]:
    row = ri._resolve_id(row, index)
    if row["id"] in index:
        return row["id"], "skipped"
    ri.write_material(reserve_dir, row, payload)
    ri.append_index(reserve_dir, row)
    index[row["id"]] = row
    return row["id"], "written"


def crawl_skills(
    *,
    root: Path,
    reserve_dir: Path,
    per_role: int,
    index: dict[str, dict[str, Any]],
    state: dict[str, Any],
    checkpointer: Checkpointer,
) -> dict[str, Any]:
    fetched_at = now_utc()
    selected = select_skill_candidates(root, per_role)
    state["skill"]["per_role"] = per_role
    state["skill"]["roles"] = {role: [] for role in ROLES}
    written = 0
    skipped = 0
    for role in ROLES:
        for record, shard, _role in selected[role]:
            row, payload = ri.evaluate_skill(record, shard, fetched_at)
            payload["role"] = role
            row_id, status = _write_row(row, payload, reserve_dir, index)
            role_ids = state["skill"]["roles"][role]
            if row_id not in role_ids:
                role_ids.append(row_id)
            if status == "written":
                written += 1
                checkpointer.bump("skill", role)
            else:
                skipped += 1
    state["skill"]["written"] = int(state["skill"].get("written", 0)) + written
    state["skill"]["skipped"] = skipped
    save_state(STATE_PATH, state)
    return {
        "roles": {role: len(state["skill"]["roles"][role]) for role in ROLES},
        "written": written,
        "skipped": skipped,
    }


def _github_session() -> requests.Session:
    session = requests.Session()
    session.headers.update(
        {
            "Accept": "application/vnd.github+json",
            "User-Agent": "aio-reserve-cu26",
            "X-GitHub-Api-Version": "2022-11-28",
        }
    )
    return session


def _simplify_github(item: dict[str, Any]) -> dict[str, Any]:
    license_obj = item.get("license")
    spdx = ""
    if isinstance(license_obj, dict):
        spdx = str(license_obj.get("spdx_id") or "")
    stars = item.get("stargazers_count")
    try:
        stars_int = int(stars) if stars is not None else None
    except (TypeError, ValueError):
        stars_int = None
    return {
        "name": str(item.get("full_name") or ""),
        "repo": str(item.get("full_name") or ""),
        "html_url": str(item.get("html_url") or ""),
        "description": str(item.get("description") or ""),
        "stars": stars_int,
        "license": spdx if spdx and spdx != "NOASSERTION" else (spdx or ""),
        "pushed_at": str(item.get("pushed_at") or ""),
        "updated_at": str(item.get("updated_at") or ""),
        "language": item.get("language") or "",
        "topics": list(item.get("topics") or [])[:16],
    }


def fetch_github_mcp_items(
    *, pages: int, state: dict[str, Any], state_path: Path
) -> list[dict[str, Any]]:
    cached = state.get("mcp", {}).get("github_items") or []
    if isinstance(cached, list) and len(cached) >= min(100, pages * 100):
        return cached

    session = _github_session()
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    for page in range(1, pages + 1):
        params = {
            "q": "topic:mcp-server",
            "sort": "stars",
            "order": "desc",
            "per_page": 100,
            "page": page,
        }
        resp = session.get(GITHUB_SEARCH_URL, params=params, timeout=30)
        if resp.status_code == 403 or resp.status_code == 429:
            raise RuntimeError(
                f"GitHub search API 限流/拒绝：HTTP {resp.status_code} "
                f"remaining={resp.headers.get('X-RateLimit-Remaining')}"
            )
        resp.raise_for_status()
        data = resp.json()
        batch = data.get("items") or []
        if not batch:
            break
        for raw in batch:
            if not isinstance(raw, dict):
                continue
            item = _simplify_github(raw)
            if not item["repo"] or item["repo"] in seen:
                continue
            seen.add(item["repo"])
            items.append(item)
    if not items:
        raise RuntimeError("GitHub search 未返回任何条目")
    state.setdefault("mcp", {})["github_items"] = items
    save_state(state_path, state)
    return items


def _normalize_github_repo_from_url(url: str) -> str:
    text = (url or "").strip().lower()
    text = re.sub(r"^https?://(www\.)?github\.com/", "", text)
    text = text.split("#", 1)[0].split("?", 1)[0].strip("/")
    if text.endswith(".git"):
        text = text[:-4]
    return text


def _registry_match_score(entry: dict[str, Any], full_name: str, owner: str, repo: str) -> int:
    server = entry.get("server") or {}
    score = 0
    repo_obj = server.get("repository")
    repo_url = ""
    if isinstance(repo_obj, dict):
        repo_url = str(repo_obj.get("url") or "")
    elif isinstance(repo_obj, str):
        repo_url = repo_obj
    if repo_url and _normalize_github_repo_from_url(repo_url) == full_name.lower():
        score = max(score, 3)
    name = str(server.get("name") or "").lower()
    if name:
        full_lower = full_name.lower()
        if full_lower and full_lower in name:
            score = max(score, 2)
        if f"io.github.{owner.lower()}/{repo.lower()}" == name:
            score = max(score, 2)
        if name.endswith("/" + repo.lower()) and owner.lower() in name:
            score = max(score, 1)
    return score


def _pick_registry_entry(
    entries: list[dict[str, Any]], full_name: str, owner: str, repo: str
) -> dict[str, Any] | None:
    scored: list[tuple[int, int, int, dict[str, Any]]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        score = _registry_match_score(entry, full_name, owner, repo)
        if score <= 0:
            continue
        latest = 1 if ri._is_latest(entry) else 0
        meta = (entry.get("_meta") or {}).get("io.modelcontextprotocol.registry/official") or {}
        active = 1 if str(meta.get("status") or "").lower() == "active" else 0
        scored.append((score, latest, active, entry))
    if not scored:
        return None
    scored.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
    return scored[0][3]


def enrich_mcp_from_registry(
    items: list[dict[str, Any]], *, state: dict[str, Any], state_path: Path
) -> list[dict[str, Any]]:
    cached = state.get("mcp", {}).get("enriched") or []
    if isinstance(cached, list) and len(cached) >= len(items):
        return cached

    session = requests.Session()
    session.headers.update(
        {"accept": "application/json", "user-agent": "aio-reserve-cu26"}
    )
    search_cache: dict[str, list[dict[str, Any]]] = {}

    def query_registry(query: str) -> list[dict[str, Any]]:
        key = query.lower()
        if key in search_cache:
            return search_cache[key]
        entries: list[dict[str, Any]] = []
        for attempt in range(2):
            try:
                resp = session.get(
                    MCP_REGISTRY_URL,
                    params={"limit": 50, "search": query},
                    timeout=20,
                )
                resp.raise_for_status()
                data = resp.json()
                entries = data.get("servers") or []
                break
            except Exception:
                if attempt == 1:
                    entries = []
                else:
                    time.sleep(1.0)
        # 去重版本，只保留每个 server name 的最佳候选，减少后续匹配量
        search_cache[key] = entries
        return entries

    def enrich_one(item: dict[str, Any]) -> dict[str, Any]:
        full_name = item.get("repo") or ""
        owner, _, short = full_name.partition("/")
        if not short:
            short = full_name
        entries = query_registry(short)
        match = _pick_registry_entry(entries, full_name, owner, short)
        if match is None and owner:
            entries2 = query_registry(full_name)
            match = _pick_registry_entry(entries2, full_name, owner, short)
        return {
            "github": item,
            "registry": match,
        }

    enriched_map: dict[str, dict[str, Any]] = {}
    # 先查缓存，断点续跑时不重复打 registry
    if isinstance(cached, list):
        for row in cached:
            if not isinstance(row, dict):
                continue
            gh = row.get("github") or {}
            if gh.get("repo"):
                enriched_map[str(gh["repo"])] = row

    todo = [item for item in items if item.get("repo") not in enriched_map]
    if todo:
        with ThreadPoolExecutor(max_workers=6) as pool:
            futures = {pool.submit(enrich_one, item): item for item in todo}
            done = 0
            for fut in as_completed(futures):
                item = futures[fut]
                try:
                    enriched_map[item["repo"]] = fut.result()
                except Exception:
                    enriched_map[item["repo"]] = {"github": item, "registry": None}
                done += 1
                if done % 25 == 0:
                    ordered = [
                        enriched_map[it["repo"]]
                        for it in items
                        if it["repo"] in enriched_map
                    ]
                    state.setdefault("mcp", {})["enriched"] = ordered
                    save_state(state_path, state)

    ordered = [enriched_map[it["repo"]] for it in items if it["repo"] in enriched_map]
    state.setdefault("mcp", {})["enriched"] = ordered
    save_state(state_path, state)
    return ordered


def _build_mcp_entry(enriched: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    gh = enriched.get("github") or {}
    reg = enriched.get("registry")
    full_name = str(gh.get("repo") or gh.get("name") or "")
    html_url = str(gh.get("html_url") or f"https://github.com/{full_name}")
    pushed_at = str(gh.get("pushed_at") or gh.get("updated_at") or "")
    gh_license = str(gh.get("license") or "").strip()
    gh_desc = str(gh.get("description") or "").strip()

    if isinstance(reg, dict):
        server = dict(reg.get("server") or {})
        meta_all = reg.get("_meta") or {}
        meta = dict((meta_all.get("io.modelcontextprotocol.registry/official") or {}))
        server_license = str(server.get("license") or "").strip()
        if not server.get("description"):
            server["description"] = gh_desc
        if not server.get("repository"):
            server["repository"] = {"url": html_url, "source": "github"}
        if pushed_at:
            meta["updatedAt"] = pushed_at
            meta.setdefault("publishedAt", pushed_at)
        meta.setdefault("status", "active")
        entry = {
            "server": server,
            "_meta": {"io.modelcontextprotocol.registry/official": meta},
        }
        license_name = server_license or gh_license
        if server_license:
            license_source = "registry"
        elif gh_license:
            license_source = "repo"
        else:
            license_source = "none"
    else:
        server = {
            "name": full_name,
            "title": "",
            "version": "",
            "description": gh_desc,
            "websiteUrl": "",
            "repository": {"url": html_url, "source": "github"},
            "remotes": [],
            "packages": [],
        }
        entry = {
            "server": server,
            "_meta": {
                "io.modelcontextprotocol.registry/official": {
                    "status": "github-topic",
                    "publishedAt": pushed_at,
                    "updatedAt": pushed_at,
                }
            },
        }
        license_name = gh_license
        license_source = "repo" if gh_license else "none"

    meta_info = {
        "stars": gh.get("stars"),
        "stars_source": "github",
        "repo": full_name,
        "license_name": license_name,
        "license_source": license_source,
        "pushed_at": pushed_at,
    }
    return entry, meta_info


def crawl_mcp(
    *,
    reserve_dir: Path,
    pages: int,
    index: dict[str, dict[str, Any]],
    state: dict[str, Any],
    checkpointer: Checkpointer,
) -> dict[str, Any]:
    fetched_at = now_utc()
    items = fetch_github_mcp_items(pages=pages, state=state, state_path=STATE_PATH)
    enriched = enrich_mcp_from_registry(items, state=state, state_path=STATE_PATH)
    enriched.sort(
        key=lambda row: (
            1 if (row.get("github") or {}).get("stars") is not None else 0,
            int((row.get("github") or {}).get("stars") or 0),
            ri.parse_ts((row.get("github") or {}).get("pushed_at"))
            or datetime(1970, 1, 1, tzinfo=timezone.utc),
            1 if (row.get("github") or {}).get("license") else 0,
        ),
        reverse=True,
    )

    written = 0
    skipped = 0
    matched_registry = 0
    for row in enriched:
        entry, info = _build_mcp_entry(row)
        if row.get("registry"):
            matched_registry += 1
        evaluated, payload = ri.evaluate_mcp(
            entry,
            fetched_at=fetched_at,
            probe=ri.PROBE_NA,
            probe_note="本轮只拉元数据，未探针",
            stars=info["stars"],
            stars_source="github",
            repo=info["repo"],
            license_name=info["license_name"],
            license_source=info["license_source"],
            commit_method="github_pushed_at",
        )
        if isinstance(payload, dict):
            payload["stars"] = info["stars"]
            payload["stars_source"] = "github"
            payload["github_repo"] = info["repo"]
        row_id, status = _write_row(evaluated, payload, reserve_dir, index)
        if status == "written":
            written += 1
            checkpointer.bump("mcp")
        else:
            skipped += 1
    state["mcp"]["written"] = int(state["mcp"].get("written", 0)) + written
    state["mcp"]["skipped"] = skipped
    state["mcp"]["registry_matched"] = matched_registry
    save_state(STATE_PATH, state)
    return {
        "candidates": len(enriched),
        "written": written,
        "skipped": skipped,
        "registry_matched": matched_registry,
    }


def write_provenance(
    reserve_dir: Path, index: dict[str, dict[str, Any]], state: dict[str, Any]
) -> None:
    role_by_id: dict[str, str] = {}
    roles_state = state.get("skill", {}).get("roles") or {}
    if isinstance(roles_state, dict):
        for role, ids in roles_state.items():
            for rid in ids or []:
                role_by_id[rid] = role
    tmp = PROVENANCE_PATH.with_name(PROVENANCE_PATH.name + ".tmp")
    with tmp.open("w", encoding="utf-8", newline="\n") as handle:
        for row_id, row in index.items():
            prov: dict[str, Any] = {
                "id": row_id,
                "source": row.get("source"),
                "repo": row.get("repo") or "",
                "harvested_at": row.get("fetched_at") or "",
                "stars": row.get("stars"),
                "stars_source": row.get("stars_source"),
                "license_state": row.get("license_state"),
                "probe": row.get("probe"),
                "verdict": row.get("verdict"),
            }
            if row_id in role_by_id:
                prov["role"] = role_by_id[row_id]
            handle.write(json.dumps(prov, ensure_ascii=False) + "\n")
    os.replace(tmp, PROVENANCE_PATH)


def run_crawl(
    *,
    source: str,
    reserve_dir: Path,
    skill_registry: Path,
    per_role: int,
    mcp_pages: int,
) -> dict[str, Any]:
    reserve_dir = Path(reserve_dir)
    reserve_dir.mkdir(parents=True, exist_ok=True)
    state = load_state(STATE_PATH)
    if not state or state.get("cu") != "CU-26":
        state = init_state(per_role)
    state.setdefault("skill", {}).setdefault("roles", {role: [] for role in ROLES})
    state.setdefault("mcp", {}).setdefault("github_items", [])
    state.setdefault("mcp", {}).setdefault("enriched", [])
    state.setdefault("checkpoints", [])
    index = ri.load_index(reserve_dir)
    checkpointer = Checkpointer(state, index, STATE_PATH)
    summary: dict[str, Any] = {}

    if source in ("all", "skill"):
        summary["skill"] = crawl_skills(
            root=Path(skill_registry),
            reserve_dir=reserve_dir,
            per_role=per_role,
            index=index,
            state=state,
            checkpointer=checkpointer,
        )
        checkpointer.checkpoint("skill", "", force=True)

    if source in ("all", "mcp"):
        summary["mcp"] = crawl_mcp(
            reserve_dir=reserve_dir,
            pages=mcp_pages,
            index=index,
            state=state,
            checkpointer=checkpointer,
        )
        checkpointer.checkpoint("mcp", "", force=True)

    # 收尾 checkpoint（since_previous=0，与旧 crawl_state 形态一致）
    at = iso()
    state["checkpoints"].append(
        {"at": at, "source": "final", "since_previous": 0, "index_rows": len(index)}
    )
    state["last_checkpoint_at"] = at
    save_state(STATE_PATH, state)
    write_provenance(reserve_dir, index, state)
    summary["index_rows"] = len(index)
    return summary


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="CU-26 储备区带 stars 重爬（只写 data/reserve/）")
    parser.add_argument("--source", choices=("all", "skill", "mcp"), default="all")
    parser.add_argument("--reserve-dir", default=str(RESERVE_DIR))
    parser.add_argument("--skill-registry", default=str(ri.DEFAULT_SKILL_REGISTRY))
    parser.add_argument("--per-role", type=int, default=25)
    parser.add_argument("--mcp-pages", type=int, default=2)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    summary = run_crawl(
        source=args.source,
        reserve_dir=Path(args.reserve_dir),
        skill_registry=Path(args.skill_registry),
        per_role=args.per_role,
        mcp_pages=args.mcp_pages,
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
