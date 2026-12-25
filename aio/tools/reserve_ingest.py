"""CU-12 · 能力储备区：把外部 skill / MCP 收进 ``data/reserve/``，不进可调用池。

储备区与 catalog 严格分离：

* 只写 ``data/reserve/index.jsonl`` 与 ``data/reserve/<id>/meta.json``；
* 永不写 ``data/catalog.jsonl``，``search`` 也不读 ``data/reserve``
  （装配点只有一个：``app.main.DEFAULT_CATALOG``）；
* 没有 promote 路径：``verdict`` 只有 ``reserve`` / ``reject`` 两档，升格要人点头。

两个来源（先只做这两个）：

1. ``skill-registry``：本地 ``skill-registry`` 快照（``registry.json`` →
   ``registry-shards/*.json``），离线、可重复、不触发 GitHub 限流；
2. ``mcp-registry``：``https://registry.modelcontextprotocol.io/v0/servers``，
   只取元数据（名称/描述/仓库），不 clone、不下二进制。

准入判据（对应 index 里的 ``probe`` / ``license_ok`` / ``license_state`` /
``license_source`` / ``verdict`` / ``reason``）。**判据顺序固定为 P → A → L → S**：
先花时间做信息量最大的探针，再谈新鲜度与许可，别让「来源没写 license」这种
元数据缺失把整批条目挡在第一条就灭掉。

MCP 与 skill 不再共用一套判据：

* **P（MCP 专属，最先做）** 能起：``npx <pkg>`` / ``uvx <pkg>`` 起一次
  ``initialize`` + ``tools/list``，或对 remote server 走一次 HTTP ``initialize``；
  起不来 → ``probe='failed'`` → reject。skill 没有 MCP 启动点 → ``probe='n/a'``
  （不算失败，也不花时间）。
* **A** 近 90 天：MCP 用 registry ``updatedAt``/``publishedAt``（``registry_meta``），
  skill 用分片文件 mtime 兜底。
* **L** 许可：白名单（MIT / Apache-2.0 / BSD / CC0）→ ``license_state='ok'``；
  ``license`` 字段缺失（MCP 官方 registry v0 本来就没有这个字段）→
  ``license_state='unknown'``，**不直接 reject**，落中间档，promote 要人点头；
  明确 GPL-3.0 / AGPL / 专有（proprietary）→ ``license_state='blocked'`` → reject。
  ``license_source`` 记 ``registry`` / ``repo`` / ``none``（本工具不 clone 仓库，
  ``repo`` 留给上游显式给了仓库内许可结论的场景）。
* **S（skill 专属）** SKILL.md 形态合格：frontmatter ``name`` + ``description`` 齐，
  且没有硬编码 token（``sk-`` / ``ghp_`` / ``xoxb-`` / ``AKIA`` / PRIVATE KEY 头）。
  MCP 条目没有 SKILL.md，S 记 ``n/a``。

``verdict`` 三档：

* ``reserve``：P 过 + A 过 + L 明确白名单（skill 侧还得 S 过）；
* ``reserve_unverified_license``：P 过 + A 过 + L=unknown（可用但要人点头才 promote）；
* ``reject``：其余，``reason`` 末尾写清挡在哪几条判据上。

``reason`` 按 P / A / L / S 的顺序把四条一起写清楚，便于人复核。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

try:  # 已有依赖，装了就用；没装走标准库 urllib。
    import requests  # type: ignore
except Exception:  # pragma: no cover - 兜底路径
    requests = None  # type: ignore


ROOT = Path(__file__).resolve().parent.parent
DEFAULT_RESERVE_DIR = ROOT / "data" / "reserve"
DEFAULT_SKILL_REGISTRY = Path(
    os.environ.get("RESERVE_SKILL_REGISTRY") or "D:/code/skill-registry"
)
MCP_REGISTRY_URL = "https://registry.modelcontextprotocol.io/v0/servers"

INDEX_NAME = "index.jsonl"
META_NAME = "meta.json"

RESERVE = "reserve"
# 中间档：探针与新鲜度都过，只是来源没写 license（MCP registry v0 就是没有）。
# 可进储备区，但 promote 必须人点头；不进 catalog、不进 search。
RESERVE_UNVERIFIED = "reserve_unverified_license"
REJECT = "reject"
PROBE_OK = "ok"
PROBE_FAILED = "failed"
PROBE_NA = "n/a"

LICENSE_STATE_OK = "ok"
LICENSE_STATE_UNKNOWN = "unknown"
LICENSE_STATE_BLOCKED = "blocked"
LICENSE_SOURCES = ("registry", "repo", "none")

FRESH_DAYS = 90
MAX_ENTRY_BYTES = 200 * 1024  # 单条 ≤ 200 KB（红线）
DESCRIPTION_KEEP = 4000

# index 一行一条，键的顺序固定，便于人工 diff。
FIELDS = (
    "id",
    "source",
    "repo",
    "url",
    "license",
    "license_source",
    "stars",
    "stars_source",
    "last_commit",
    "license_ok",
    "license_state",
    "probe",
    "verdict",
    "reason",
    "fetched_at",
)

LICENSE_ALLOW = ("MIT", "APACHE-2.0", "BSD", "CC0")

# 明确不可用：不能进储备区，也不能靠「unknown 不拦」蒙过去。
LICENSE_BLOCKED = ("GPL-3.0", "GPLV3", "AGPL", "PROPRIETARY", "专有")

# 硬编码 token 的「字样」：要求至少一段足够长的随机串，避免误杀 risk-based 这类词。
TOKEN_RES = (
    (re.compile(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_\-]{16,}"), "sk-"),
    (re.compile(r"(?<![A-Za-z0-9])ghp_[A-Za-z0-9]{16,}"), "ghp_"),
    (re.compile(r"(?<![A-Za-z0-9])gh[oprsu]_[A-Za-z0-9]{20,}"), "gh*_"),
    (re.compile(r"(?<![A-Za-z0-9])xox[baprs]-[A-Za-z0-9\-]{10,}"), "xox?-"),
    (re.compile(r"(?<![A-Za-z0-9])AKIA[0-9A-Z]{16}"), "AKIA"),
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"), "private-key"),
)

_SAFE_ID = re.compile(r"[^a-z0-9._-]+")


# ---------------------------------------------------------------------------
# 时间与文本
# ---------------------------------------------------------------------------


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime | None) -> str:
    if dt is None:
        return ""
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_ts(value: Any) -> datetime | None:
    """尽量把 ISO8601（含 ``Z`` / 小数秒 / 仅日期）解成 UTC 时间。"""

    if value in (None, "", 0):
        return None
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value), tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    text = str(value).strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
            try:
                dt = datetime.strptime(text, fmt)
                break
            except ValueError:
                continue
        else:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def age_days(dt: datetime | None, ref: datetime | None = None) -> float | None:
    if dt is None:
        return None
    ref = ref or now_utc()
    return (ref - dt).total_seconds() / 86400.0


def token_hits(text: str) -> list[str]:
    """返回命中的 token 字样名（去重保序）；空列表表示干净。"""

    hits: list[str] = []
    for pattern, label in TOKEN_RES:
        if pattern.search(text or "") and label not in hits:
            hits.append(label)
    return hits


def redact(text: str) -> str:
    for pattern, _label in TOKEN_RES:
        text = pattern.sub("[REDACTED]", text)
    return text


def safe_id(prefix: str, name: str) -> str:
    """id 要同时能当目录名（Windows 不许 ``:`` ``/``）。"""

    slug = _SAFE_ID.sub("-", (name or "").strip().lower()).strip("-.")
    slug = slug or "unnamed"
    return f"{prefix}.{slug[:120]}"


def license_ok(license_name: str) -> bool:
    norm = (license_name or "").strip().upper()
    if not norm:
        return False
    return any(norm == allow or norm.startswith(allow) for allow in LICENSE_ALLOW)


def license_state(license_name: str) -> str:
    """把许可证名归一成三态：``ok`` / ``unknown`` / ``blocked``。

    ``unknown`` 不是「不行」，而是「来源没说」，交给人复核；
    ``blocked`` 才是硬拒（GPL-3.0 / AGPL / 专有）。
    """

    norm = (license_name or "").strip().upper().replace("_", "-")
    if not norm:
        return LICENSE_STATE_UNKNOWN
    if any(mark in norm for mark in LICENSE_BLOCKED):
        return LICENSE_STATE_BLOCKED
    if license_ok(norm):
        return LICENSE_STATE_OK
    return LICENSE_STATE_UNKNOWN


# ---------------------------------------------------------------------------
# 判据组装
# ---------------------------------------------------------------------------


def freshness(ts: datetime | None, method: str) -> tuple[bool, str]:
    """A：近 90 天。``method`` 说明这个时间是怎么来的（mtime / registry_meta / …）。"""

    days = age_days(ts)
    if ts is None:
        return False, f"A:{method}=缺时间戳"
    if days is None:
        return False, f"A:{method}=无法解析"
    if days > FRESH_DAYS:
        return False, f"A:{method}={iso(ts)} 距今 {days:.0f}d > {FRESH_DAYS}d"
    return True, f"A:{method}={iso(ts)} 距今 {max(days, 0):.0f}d"


def finalize(
    *,
    id: str,
    source: str,
    url: str,
    license_name: str,
    license_source: str = "none",
    repo: str = "",
    stars: Any,
    stars_source: str = "none",
    last_commit: datetime | None,
    commit_method: str,
    probe: str,
    probe_note: str,
    shape_ok: bool,
    shape_note: str,
    token_text: str,
    fetched_at: datetime,
    criteria: Iterable[str],
    unknown_license_ok: bool = False,
) -> dict[str, Any]:
    """把四条判据汇总成一行 index 记录。

    ``criteria`` 是本次适用的判据代号；``reason`` 固定按 P → A → L → S 写。
    ``unknown_license_ok=True``（MCP 侧）时 L=unknown 不拦，改落中间档
    ``reserve_unverified_license``。
    """

    applicable = set(criteria)
    state = license_state(license_name)
    lic_ok = state == LICENSE_STATE_OK
    blockers: list[str] = []
    reasons: list[str] = []
    unverified = False

    # ① P：探针最先（MCP 专属），只有 skill 才走 n/a 分支。
    if probe == PROBE_FAILED:
        blockers.append("P")
        reasons.append(f"P:启动探针失败（{probe_note}）")
    elif probe == PROBE_OK:
        reasons.append(f"P:{probe_note}")
    elif "P" in applicable:
        reasons.append(f"P:{probe_note or '未探针'}")
    else:
        reasons.append("P:n/a（skill 无 MCP 启动点）")

    # ② A：新鲜度。
    if "A" in applicable:
        fresh, note = freshness(last_commit, commit_method)
        if not fresh:
            blockers.append("A")
        reasons.append(note)
    else:
        reasons.append("A:n/a")

    # ③ L：许可。unknown 不拦（中间档），blocked 硬拒。
    if "L" in applicable:
        if state == LICENSE_STATE_BLOCKED:
            blockers.append("L")
            reasons.append(f"L:license={license_name} 明确不可用（GPL-3.0/AGPL/专有）")
        elif state == LICENSE_STATE_OK:
            reasons.append(f"L:license={license_name}（license_source={license_source}）")
        elif unknown_license_ok:
            unverified = True
            reasons.append(
                f"L:license=unknown（license_source={license_source}，无 license 字段，"
                "不拦判据但要人复核才 promote）"
            )
        else:
            blockers.append("L")
            if not license_name:
                reasons.append("L:来源无 license 字段")
            else:
                reasons.append(f"L:license={license_name} 不在白名单 {'/'.join(LICENSE_ALLOW)}")
    else:
        reasons.append("L:n/a")

    # ④ S：形态（skill 专属）。
    if "S" in applicable:
        hits = token_hits(token_text)
        if not shape_ok:
            blockers.append("S")
            reasons.append(f"S:{shape_note}")
        elif hits:
            blockers.append("S")
            reasons.append(f"S:命中硬编码 token 字样 {','.join(hits)}")
        else:
            reasons.append(f"S:{shape_note}")
    else:
        reasons.append("S:n/a（MCP 条目无 SKILL.md）")

    if blockers:
        verdict = REJECT
        reasons.append(f"verdict=reject（挡在 {','.join(blockers)}）")
    elif unverified:
        verdict = RESERVE_UNVERIFIED
        reasons.append("verdict=reserve_unverified_license（P+A 过，L=unknown，promote 需人点头）")
    else:
        verdict = RESERVE
        reasons.append("verdict=reserve（P/A/L 全过）")

    return {
        "id": id,
        "source": source,
        "repo": repo or "",
        "url": url or "",
        "license": license_name or "",
        "license_source": license_source if license_source in LICENSE_SOURCES else "none",
        "stars": stars if isinstance(stars, int) else _maybe_int(stars),
        "stars_source": stars_source if stars_source in ("registry", "github", "none") else "none",
        "last_commit": iso(last_commit),
        "license_ok": bool(lic_ok),
        "license_state": state,
        "probe": probe,
        "verdict": verdict,
        "reason": "; ".join(reasons),
        "fetched_at": iso(fetched_at),
    }


def _maybe_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# 来源 ①：本地 skill-registry 快照
# ---------------------------------------------------------------------------


def skill_registry_shards(root: Path) -> list[Path]:
    """按 ``registry.json`` → ``registry-manifest.json`` → 目录兜底的顺序找分片。"""

    root = Path(root)
    candidates: list[Path] = []

    for pointer in (root / "registry.json", root / "registry-manifest.json"):
        if not pointer.is_file():
            continue
        try:
            data = json.loads(pointer.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for shard in data.get("shards") or []:
            rel = shard.get("path") if isinstance(shard, dict) else shard
            if not rel:
                continue
            path = root / str(rel)
            if path.is_file() and path not in candidates:
                candidates.append(path)
        if candidates:
            break

    if not candidates:
        candidates = sorted((root / "registry-shards").glob("*.json"))

    return candidates


def iter_skill_candidates(root: Path) -> Iterable[tuple[dict[str, Any], Path]]:
    """逐条产出 (registry 记录, 分片文件)。分片文件只用来取 mtime 兜底。"""

    for shard in skill_registry_shards(root):
        try:
            data = json.loads(shard.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for record in data.get("skills") or []:
            if isinstance(record, dict):
                yield record, shard


def skill_url(record: dict[str, Any]) -> str:
    url = str(record.get("source_url") or "").strip()
    if url:
        return url
    repo = str(record.get("repo") or "").strip()
    if not repo:
        return ""
    branch = str(record.get("branch") or "main").strip() or "main"
    path = str(record.get("path") or "SKILL.md").strip() or "SKILL.md"
    return f"https://github.com/{repo}/blob/{branch}/{path}"


def skill_payload(record: dict[str, Any]) -> dict[str, Any]:
    """落盘的裁剪版元数据（不存正文、不存二进制）。"""

    return {
        "kind": "skill",
        "name": record.get("name") or "",
        "description": str(record.get("description") or "")[:DESCRIPTION_KEEP],
        "repo": record.get("repo") or "",
        "path": record.get("path") or "",
        "branch": record.get("branch") or "",
        "category": record.get("category") or "",
        "tags": list(record.get("tags") or [])[:32],
        "author": record.get("author") or "",
        "license": record.get("license") or "",
        "stars": _maybe_int(record.get("stars")),
        "source": record.get("source") or "",
        "source_url": skill_url(record),
        "note": "本目录只存元数据，SKILL.md 正文在 source_url 指向的上游；不 clone、不下二进制。",
    }


def evaluate_skill(
    record: dict[str, Any], shard: Path, fetched_at: datetime
) -> tuple[dict[str, Any], dict[str, Any]]:
    """skill 条目：L / A(mtime) / S 三条适用，P 记 n/a。"""

    name = str(record.get("name") or "").strip()
    description = str(record.get("description") or "").strip()
    payload = skill_payload(record)
    mtime = datetime.fromtimestamp(shard.stat().st_mtime, tz=timezone.utc)

    shape_ok = bool(name) and len(description) >= 10
    if not name:
        shape_note = "缺 frontmatter name"
    elif len(description) < 10:
        shape_note = f"description 过短（{len(description)} 字）"
    else:
        shape_note = f"name+description 齐（description {len(description)} 字）"

    return finalize(
        id=safe_id("skill", name),
        source="skill-registry",
        url=skill_url(record),
        license_name=str(record.get("license") or ""),
        license_source="registry" if str(record.get("license") or "").strip() else "none",
        repo=str(record.get("repo") or ""),
        stars=record.get("stars"),
        stars_source="registry",
        last_commit=mtime,
        commit_method="mtime",
        probe=PROBE_NA,
        probe_note="",
        shape_ok=shape_ok,
        shape_note=shape_note,
        token_text=json.dumps(payload, ensure_ascii=False),
        fetched_at=fetched_at,
        criteria=("L", "A", "S"),
        # skill 侧判据不变：许可必须明确写在快照里，没写就是 reject。
        unknown_license_ok=False,
    ), payload


def ingest_skill_registry(
    *,
    root: Path,
    limit: int,
    reserve_dir: Path,
    dry_run: bool,
    index: dict[str, dict[str, Any]],
    refresh: bool = False,
) -> dict[str, Any]:
    fetched_at = now_utc()
    summary = _new_summary("skill-registry", limit, dry_run, reserve_dir)

    for record, shard in iter_skill_candidates(root):
        if summary["examined"] >= limit:
            break
        summary["examined"] += 1
        row, payload = evaluate_skill(record, shard, fetched_at)
        _record(summary, row, payload, reserve_dir, dry_run, index, refresh=refresh)

    return summary


# ---------------------------------------------------------------------------
# 来源 ②：MCP 官方 registry（只取元数据）
# ---------------------------------------------------------------------------


def fetch_json(url_or_path: str, params: dict[str, Any], timeout: float) -> Any:
    """支持 http(s) 与本地文件（测试用 fixture），不引入新依赖。"""

    local = Path(url_or_path)
    if local.is_file():
        return json.loads(local.read_text(encoding="utf-8"))

    target = url_or_path
    if not target.lower().startswith(("http://", "https://")):
        raise ValueError(f"不支持的来源地址: {url_or_path!r}")

    if requests is not None:
        resp = requests.get(
            target, params=params or None, timeout=timeout, headers={"accept": "application/json"}
        )
        resp.raise_for_status()
        return resp.json()

    from urllib.parse import urlencode
    from urllib.request import Request, urlopen

    full = target + ("?" + urlencode(params) if params else "")
    req = Request(full, headers={"accept": "application/json", "user-agent": "aio-reserve/1"})
    with urlopen(req, timeout=timeout) as resp:  # noqa: S310 - 只连白名单 registry
        return json.loads(resp.read().decode("utf-8"))


def mcp_url(server: dict[str, Any]) -> str:
    repo = server.get("repository") or {}
    if isinstance(repo, dict) and repo.get("url"):
        return str(repo["url"])
    for remote in server.get("remotes") or []:
        if isinstance(remote, dict) and remote.get("url"):
            return str(remote["url"])
    return str(server.get("websiteUrl") or "")


def mcp_payload(entry: dict[str, Any]) -> dict[str, Any]:
    server = entry.get("server") or {}
    meta = (entry.get("_meta") or {}).get("io.modelcontextprotocol.registry/official") or {}
    return {
        "kind": "mcp-server",
        "name": server.get("name") or "",
        "title": server.get("title") or "",
        "version": server.get("version") or "",
        "description": str(server.get("description") or "")[:DESCRIPTION_KEEP],
        "websiteUrl": server.get("websiteUrl") or "",
        "repository": server.get("repository") or {},
        "remotes": [
            {"type": r.get("type"), "url": r.get("url")}
            for r in (server.get("remotes") or [])
            if isinstance(r, dict)
        ][:8],
        "packages": [
            {
                "registryType": p.get("registryType"),
                "identifier": p.get("identifier"),
                "version": p.get("version"),
                "transport": (p.get("transport") or {}).get("type"),
            }
            for p in (server.get("packages") or [])
            if isinstance(p, dict)
        ][:8],
        "registry_status": meta.get("status") or "",
        "published_at": meta.get("publishedAt") or "",
        "updated_at": meta.get("updatedAt") or meta.get("statusChangedAt") or "",
        "note": "只存 registry 元数据；不 clone 仓库、不下载包。",
    }


def mcp_timestamp(payload: dict[str, Any]) -> datetime | None:
    for key in ("updated_at", "published_at"):
        dt = parse_ts(payload.get(key))
        if dt is not None:
            return dt
    return None


def evaluate_mcp(
    entry: dict[str, Any],
    *,
    fetched_at: datetime,
    probe: str,
    probe_note: str,
    stars: Any = None,
    stars_source: str = "none",
    repo: str | None = None,
    license_name: str | None = None,
    license_source: str | None = None,
    commit_method: str = "registry_meta",
) -> tuple[dict[str, Any], dict[str, Any]]:
    """MCP 条目：P（已先跑）/ A（registry_meta）/ L（unknown 不拦），S 记 n/a。"""

    payload = mcp_payload(entry)
    server = entry.get("server") or {}
    if license_name is None:
        license_name = str(server.get("license") or payload.get("license") or "").strip()
    else:
        license_name = str(license_name).strip()
    if license_source is None:
        # registry 官方 v0 接口不带 license 字段；没写就是 none，不是「有问题」。
        license_source = "registry" if license_name else "none"
    ts = mcp_timestamp(payload)
    name = str(payload["name"] or "").strip()
    description = str(payload["description"] or "").strip()
    shape_ok = bool(name) and len(description) >= 10
    shape_note = "name+description 齐" if shape_ok else "缺 name 或 description"
    if repo is None:
        server_repo = server.get("repository")
        if isinstance(server_repo, dict):
            repo = str(server_repo.get("url") or "")
        else:
            repo = str(server_repo or "")

    row = finalize(
        id=safe_id("mcp", name),
        source="mcp-registry",
        url=mcp_url(server),
        license_name=license_name,
        license_source=license_source,
        repo=repo,
        stars=stars,
        stars_source=stars_source,
        last_commit=ts,
        commit_method=commit_method,
        probe=probe,
        probe_note=probe_note,
        shape_ok=shape_ok,
        shape_note=shape_note,
        token_text=json.dumps(payload, ensure_ascii=False),
        fetched_at=fetched_at,
        criteria=("P", "A", "L"),
        unknown_license_ok=True,
    )
    return row, payload


def _is_latest(entry: dict[str, Any]) -> bool:
    """registry 同一 server 的多个版本各占一条；只留 isLatest 那条。"""

    meta = (entry.get("_meta") or {}).get("io.modelcontextprotocol.registry/official") or {}
    return meta.get("isLatest") is not False


def ingest_mcp_registry(
    *,
    url: str,
    limit: int,
    reserve_dir: Path,
    dry_run: bool,
    probe_all: bool,
    probe_timeout: float,
    index: dict[str, dict[str, Any]],
    refresh: bool = False,
) -> dict[str, Any]:
    fetched_at = now_utc()
    summary = _new_summary("mcp-registry", limit, dry_run, reserve_dir)
    # probe_all 已废弃：CU-12b 起探针一律先跑，不再看 license 脸色（保留只为老调用不报错）。
    _ = probe_all
    # 一个 server 的多个版本各占一条，先多取一些再按 isLatest 收敛，limit 才是「不同 server」数。
    fetch_limit = min(100, max(limit * 4, limit))
    data = fetch_json(url, {"limit": fetch_limit}, timeout=max(probe_timeout, 15.0))
    entries = data.get("servers") if isinstance(data, dict) else data
    entries = [e for e in (entries or []) if isinstance(e, dict)]
    entries = [e for e in entries if _is_latest(e)][:limit]

    for entry in entries:
        summary["examined"] += 1
        # ① P 先跑：能不能起、tools/list 有什么，才是这批条目唯一有信息量的判据；
        #    许可缺失（registry v0 无 license）不得再把它拦在门口。
        if dry_run:
            probe, note = PROBE_NA, "dry-run 未探针"
        else:
            probe, note = probe_server(entry, timeout=probe_timeout)
        row, payload = evaluate_mcp(entry, fetched_at=fetched_at, probe=probe, probe_note=note)
        _record(summary, row, payload, reserve_dir, dry_run, index, refresh=refresh)

    return summary


# ---------------------------------------------------------------------------
# 启动探针（P）
# ---------------------------------------------------------------------------


def _resolve_command(argv: list[str]) -> list[str]:
    if not argv:
        return argv
    exe = shutil.which(argv[0])
    if exe is None:
        return argv
    if os.name == "nt" and exe.lower().endswith((".cmd", ".bat")):
        return ["cmd", "/c", exe, *argv[1:]]
    return [exe, *argv[1:]]


def _read_lines(stream: Any, sink: "queue.Queue[bytes | None]") -> None:
    try:
        for line in iter(stream.readline, b""):
            sink.put(line)
    except Exception:  # pragma: no cover - 管道被对面关掉
        pass
    finally:
        sink.put(None)


def _wait_response(sink: "queue.Queue[bytes | None]", want_id: int, deadline: float) -> dict[str, Any] | None:
    while True:
        remain = deadline - time.time()
        if remain <= 0:
            return None
        try:
            line = sink.get(timeout=remain)
        except queue.Empty:
            return None
        if line is None:
            return None
        text = line.decode("utf-8", "replace").strip()
        if not text:
            continue
        try:
            msg = json.loads(text)
        except ValueError:
            continue  # stdout 里的日志行直接跳过
        if msg.get("id") == want_id:
            return msg


def probe_stdio(argv: list[str], timeout: float) -> tuple[str, str]:
    """起一次 stdio MCP server，跑 initialize + tools/list。"""

    cmd = _resolve_command(argv)
    if not argv or (shutil.which(argv[0]) is None and not Path(argv[0]).exists()):
        return PROBE_FAILED, f"找不到可执行文件 {argv[0] if argv else '?'}"
    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except (OSError, ValueError) as exc:
        return PROBE_FAILED, f"进程起不来：{exc}"

    sink: "queue.Queue[bytes | None]" = queue.Queue()
    thread = threading.Thread(target=_read_lines, args=(proc.stdout, sink), daemon=True)
    thread.start()
    deadline = time.time() + timeout
    try:
        assert proc.stdin is not None
        init = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "aio-reserve", "version": "0.1.0"},
            },
        }
        proc.stdin.write((json.dumps(init) + "\n").encode("utf-8"))
        proc.stdin.flush()
        reply = _wait_response(sink, 1, deadline)
        if reply is None:
            return PROBE_FAILED, f"initialize 超时（{timeout:.0f}s）"
        if "error" in reply:
            return PROBE_FAILED, f"initialize 报错 {reply['error']}"
        proc.stdin.write(
            (json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n").encode("utf-8")
        )
        proc.stdin.flush()
        proc.stdin.write(
            (json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}) + "\n").encode(
                "utf-8"
            )
        )
        proc.stdin.flush()
        tools = _wait_response(sink, 2, deadline)
        if tools is None:
            return PROBE_FAILED, f"tools/list 超时（{timeout:.0f}s）"
        if "error" in tools:
            return PROBE_FAILED, f"tools/list 报错 {tools['error']}"
        listed = ((tools.get("result") or {}).get("tools")) or []
        return PROBE_OK, f"stdio {argv[0]} 起了 initialize+tools/list（{len(listed)} 个 tool）"
    finally:
        try:
            if proc.stdin:
                proc.stdin.close()
        except Exception:
            pass
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except Exception:  # pragma: no cover
            try:
                proc.kill()
            except Exception:
                pass


def _http_rpc(
    url: str, payload: dict[str, Any], session_id: str | None, timeout: float
) -> tuple[dict[str, Any] | None, str | None]:
    headers = {
        "accept": "application/json, text/event-stream",
        "content-type": "application/json",
    }
    if session_id:
        headers["mcp-session-id"] = session_id
    raw = ""
    new_session = session_id
    if requests is not None:
        resp = requests.post(url, data=json.dumps(payload), headers=headers, timeout=timeout)
        if resp.status_code >= 400:
            raise RuntimeError(f"HTTP {resp.status_code}")
        new_session = resp.headers.get("mcp-session-id") or session_id
        raw = resp.text
    else:  # pragma: no cover - 兜底路径
        from urllib.request import Request, urlopen

        req = Request(url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST")
        with urlopen(req, timeout=timeout) as resp:  # noqa: S310
            new_session = resp.headers.get("mcp-session-id") or session_id
            raw = resp.read().decode("utf-8", "replace")

    for line in raw.splitlines():
        chunk = line.strip()
        if not chunk or chunk.startswith(("event:", "id:", ":")):
            continue
        if chunk.startswith("data:"):
            chunk = chunk[5:].strip()
        try:
            msg = json.loads(chunk)
        except ValueError:
            continue
        if isinstance(msg, dict) and ("result" in msg or "error" in msg):
            return msg, new_session
    return None, new_session


def probe_http(url: str, timeout: float) -> tuple[str, str]:
    """remote server（streamable-http / sse）走一次 initialize；不下载任何东西。"""

    init = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "aio-reserve", "version": "0.1.0"},
        },
    }
    try:
        reply, session = _http_rpc(url, init, None, timeout)
        if reply is None:
            return PROBE_FAILED, "initialize 无 JSON-RPC 响应"
        if "error" in reply:
            return PROBE_FAILED, f"initialize 报错 {reply['error']}"
        tools, _ = _http_rpc(url, {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}, session, timeout)
        if tools is None:
            return PROBE_OK, "http initialize 成功（tools/list 无响应）"
        if "error" in tools:
            return PROBE_FAILED, f"tools/list 报错 {tools['error']}"
        listed = ((tools.get("result") or {}).get("tools")) or []
        return PROBE_OK, f"http initialize+tools/list 成功（{len(listed)} 个 tool）"
    except Exception as exc:  # 网络/协议问题都算「起不来」
        return PROBE_FAILED, f"http 探针异常：{type(exc).__name__}: {exc}"


def probe_server(entry: dict[str, Any], *, timeout: float = 45.0) -> tuple[str, str]:
    """按 packages → remotes 的顺序试着起一次；都起不来就是 failed。"""

    server = entry.get("server") or {}
    tried: list[str] = []
    for package in server.get("packages") or []:
        if not isinstance(package, dict):
            continue
        registry = str(package.get("registryType") or "").lower()
        ident = str(package.get("identifier") or "")
        version = str(package.get("version") or "")
        if not ident:
            continue
        if registry == "npm":
            spec = f"{ident}@{version}" if version else ident
            result = probe_stdio(["npx", "-y", spec], timeout)
            return result
        if registry == "pypi":
            tool = "uvx" if shutil.which("uvx") else None
            if tool is None:
                return PROBE_FAILED, f"pypi 包 {ident} 需要 uvx，本机没有"
            spec = f"{ident}=={version}" if version else ident
            return probe_stdio([tool, spec], timeout)
        tried.append(registry or "unknown")

    for remote in server.get("remotes") or []:
        if not isinstance(remote, dict):
            continue
        kind = str(remote.get("type") or "")
        url = str(remote.get("url") or "")
        if url and kind in ("streamable-http", "sse", "streamableHttp"):
            return probe_http(url, timeout)

    detail = f"没有可启动入口（packages/remotes 均为空或类型 {tried or '未知'}）"
    return PROBE_FAILED, detail


# ---------------------------------------------------------------------------
# 落盘
# ---------------------------------------------------------------------------


def load_index(reserve_dir: Path) -> dict[str, dict[str, Any]]:
    """读已有 index，按 id 建表；坏行直接报错，不静默跳过。"""

    path = Path(reserve_dir) / INDEX_NAME
    if not path.is_file():
        return {}
    rows: dict[str, dict[str, Any]] = {}
    with path.open("r", encoding="utf-8") as handle:
        for lineno, line in enumerate(handle, 1):
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except ValueError as exc:
                raise ValueError(f"{path}:{lineno} 不是合法 JSON: {exc}") from exc
            if not isinstance(row, dict) or not row.get("id"):
                raise ValueError(f"{path}:{lineno} 缺 id")
            rows[row["id"]] = row
    return rows


def append_index(reserve_dir: Path, row: dict[str, Any]) -> None:
    path = Path(reserve_dir) / INDEX_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps({key: row.get(key) for key in FIELDS}, ensure_ascii=False)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(line + "\n")


def _backfill(row: dict[str, Any]) -> dict[str, Any]:
    """给旧 index 行补上 CU-12b 新增的两个键（只加键，不改 verdict / reason）。

    旧 skill 行的 license 判据仍是严格模式，因此 ``license_state`` 直接由
    ``license_ok`` + 三态分类得出，不重算 verdict。
    """

    if "license_state" not in row:
        row = dict(row)
        row["license_state"] = (
            LICENSE_STATE_OK if row.get("license_ok") else license_state(str(row.get("license") or ""))
        )
    if "license_source" not in row:
        row = dict(row)
        row["license_source"] = "registry" if str(row.get("license") or "").strip() else "none"
    return row


def rewrite_index(reserve_dir: Path, index: dict[str, dict[str, Any]]) -> None:
    """整文件重写 index.jsonl：保留原行序，旧行顺手补齐新键（--refresh 用）。"""

    path = Path(reserve_dir) / INDEX_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(INDEX_NAME + ".tmp")
    with tmp.open("w", encoding="utf-8", newline="\n") as handle:
        for key, row in list(index.items()):
            row = _backfill(row)
            index[key] = row
            handle.write(json.dumps({name: row.get(name) for name in FIELDS}, ensure_ascii=False) + "\n")
    os.replace(tmp, path)


def _fit(payload: dict[str, Any]) -> bytes:
    """单条 ≤ 200 KB：先缩 description，再砍可选字段，绝不写二进制。"""

    data = redact(json.dumps(payload, ensure_ascii=False, indent=2)).encode("utf-8")
    if len(data) <= MAX_ENTRY_BYTES:
        return data

    trimmed = dict(payload)
    if isinstance(trimmed.get("description"), str):
        trimmed["description"] = trimmed["description"][:1000]
    for key in ("tags", "remotes", "packages"):
        if isinstance(trimmed.get(key), list):
            trimmed[key] = trimmed[key][:4]
    data = redact(json.dumps(trimmed, ensure_ascii=False, indent=2)).encode("utf-8")
    if len(data) <= MAX_ENTRY_BYTES:
        return data

    minimal = {
        "kind": payload.get("kind"),
        "name": payload.get("name"),
        "description": str(payload.get("description") or "")[:500],
        "source_url": payload.get("source_url") or payload.get("websiteUrl") or "",
        "truncated": True,
    }
    return redact(json.dumps(minimal, ensure_ascii=False, indent=2)).encode("utf-8")[:MAX_ENTRY_BYTES]


def write_material(reserve_dir: Path, row: dict[str, Any], payload: dict[str, Any] | None) -> bool:
    """写 ``<id>/meta.json``；目录已存在就不动（幂等）。"""

    target = Path(reserve_dir) / row["id"]
    if target.exists():
        return False
    target.mkdir(parents=True, exist_ok=True)
    body = _fit(payload if payload is not None else {"id": row["id"]})
    (target / META_NAME).write_bytes(body)
    return True


def _new_summary(source: str, limit: int, dry_run: bool, reserve_dir: Path) -> dict[str, Any]:
    return {
        "source": source,
        "limit": limit,
        "dry_run": bool(dry_run),
        "reserve_dir": str(reserve_dir),
        "examined": 0,
        "planned": 0,
        "reserve": 0,
        "reserve_unverified_license": 0,
        "reject": 0,
        "skipped": 0,
        "refreshed": 0,
        "written": 0,
        "rows": [],
    }


def _resolve_id(row: dict[str, Any], index: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """同名（slug 相同）但不同上游时加确定性后缀，别把两条悄悄压成一条。"""

    base = row["id"]
    url = str(row.get("url") or "")
    digest = hashlib.sha1(url.encode("utf-8")).hexdigest()
    for candidate in [base] + [f"{base}-{digest[:width]}" for width in (6, 8, 12)]:
        taken = index.get(candidate)
        if taken is None or taken.get("url") == url:
            return row if candidate == base else dict(row, id=candidate)
    return dict(row, id=f"{base}-{digest}")


def _record(
    summary: dict[str, Any],
    row: dict[str, Any],
    payload: dict[str, Any] | None,
    reserve_dir: Path,
    dry_run: bool,
    index: dict[str, dict[str, Any]],
    refresh: bool = False,
) -> None:
    """判定 → 幂等去重 → 落盘/index。已在 index 里的 id 不新增行、不覆盖目录。

    ``refresh=True`` 时改判据后重算的旧 id 会就地换行（不追加重复行），
    这样 CU-12b 换了判据顺序才能真的把旧结论刷新过来。
    """

    summary["planned"] += 1
    row = _resolve_id(row, index)
    summary["rows"].append(row)
    if row["id"] in index:
        if not refresh:
            summary["skipped"] += 1
            return
        if dry_run:
            index[row["id"]] = row
            return
        index[row["id"]] = row
        summary["refreshed"] += 1
        summary[row["verdict"]] += 1
        return
    summary[row["verdict"]] += 1
    if dry_run:
        index[row["id"]] = row
        return
    write_material(reserve_dir, row, payload)
    if not refresh:
        append_index(reserve_dir, row)
    index[row["id"]] = row
    summary["written"] += 1


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def run(
    *,
    source: str,
    limit: int,
    reserve_dir: Path = DEFAULT_RESERVE_DIR,
    skill_registry: Path = DEFAULT_SKILL_REGISTRY,
    mcp_url: str = MCP_REGISTRY_URL,
    dry_run: bool = False,
    probe_all: bool = False,
    probe_timeout: float = 45.0,
    refresh: bool = False,
) -> dict[str, Any]:
    reserve_dir = Path(reserve_dir)
    index = load_index(reserve_dir)

    if source == "skill-registry":
        summary = ingest_skill_registry(
            root=Path(skill_registry),
            limit=limit,
            reserve_dir=reserve_dir,
            dry_run=dry_run,
            index=index,
            refresh=refresh,
        )
    elif source == "mcp-registry":
        summary = ingest_mcp_registry(
            url=mcp_url,
            limit=limit,
            reserve_dir=reserve_dir,
            dry_run=dry_run,
            probe_all=probe_all,
            probe_timeout=probe_timeout,
            index=index,
            refresh=refresh,
        )
    else:  # pragma: no cover - argparse 已经挡住
        raise SystemExit(f"未知来源: {source!r}")

    # refresh：就地把旧 id 换行，并把旧行缺的新键补齐（不重算旧行的 verdict）。
    if refresh and not dry_run:
        rewrite_index(reserve_dir, index)

    summary["index_rows"] = len(index)
    summary["index"] = str(reserve_dir / INDEX_NAME)
    return summary


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="CU-12 能力储备区：抓 skill / MCP 进 data/reserve（不进 catalog、不进 search）"
    )
    parser.add_argument("--source", required=True, choices=("skill-registry", "mcp-registry"))
    parser.add_argument("--limit", type=int, default=50, help="本次最多处理的候选条数")
    parser.add_argument("--reserve-dir", default=str(DEFAULT_RESERVE_DIR))
    parser.add_argument("--skill-registry", default=str(DEFAULT_SKILL_REGISTRY), help="本地 skill-registry 快照根")
    parser.add_argument("--mcp-url", default=MCP_REGISTRY_URL, help="MCP registry 地址（可给本地 fixture 文件）")
    parser.add_argument("--dry-run", action="store_true", help="只判定不落盘、不探针")
    parser.add_argument(
        "--probe-all",
        action="store_true",
        help="已无作用（CU-12b 起探针一律先跑），保留仅为老命令不报错",
    )
    parser.add_argument("--probe-timeout", type=float, default=45.0)
    parser.add_argument(
        "--refresh",
        action="store_true",
        help="重算本来源的旧 id 并就地换行（判据变了之后刷新旧结论）",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    summary = run(
        source=args.source,
        limit=args.limit,
        reserve_dir=Path(args.reserve_dir),
        skill_registry=Path(args.skill_registry),
        mcp_url=args.mcp_url,
        dry_run=args.dry_run,
        probe_all=args.probe_all,
        probe_timeout=args.probe_timeout,
        refresh=args.refresh,
    )

    rows = summary.pop("rows")
    if args.dry_run:
        for row in rows:
            print(json.dumps(row, ensure_ascii=False))
    print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
