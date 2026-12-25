"""CU-19 储备区爬虫：只补 data/reserve/，复用 tools/reserve_ingest 的判据。

特性：
- skill 源：本地 skill-registry 快照（registry-manifest.json -> registry-shards/*.json）；
- MCP 源：官方 registry v0，分页 cursor 抓取元数据；
- 限流 <= 5 req/s（令牌间隔 0.2s）；
- 网络/读取失败最多 3 次退避重试（1s/2s/4s）；
- 每 100 条落一次 checkpoint（data/reserve/crawl_state.json），可从游标续跑；
- 去重：skill 按 id + repo+path；MCP 按 repo + server name；
- 每条写 provenance 字段：source/repo/harvested_at/stars/license_state/probe/verdict
  （同时保留原有 index 字段，verdict/reason 完全沿用 reserve_ingest 的判据）。
- 不探针 MCP（红线：不真调 MCP server 30 次以上），新抓 MCP 的 probe 记 n/a。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools import reserve_ingest as ri  # noqa: E402

RESERVE_DIR = ROOT / "data" / "reserve"
INDEX_PATH = RESERVE_DIR / "index.jsonl"
STATE_PATH = RESERVE_DIR / "crawl_state.json"
PROVENANCE_PATH = RESERVE_DIR / "provenance.jsonl"

PROVENANCE_FIELDS = (
    "source",
    "repo",
    "harvested_at",
    "stars",
    "license_state",
    "probe",
    "verdict",
)
EXTRA_FIELDS = ("repo", "harvested_at")
MCP_REGISTRY_URL = ri.MCP_REGISTRY_URL


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime | None) -> str:
    return ri.iso(dt) if dt is not None else ""


class RateLimiter:
    """简单令牌间隔限流：任何两次抓取之间至少 1/rate 秒。"""

    def __init__(self, rate: float = 5.0) -> None:
        self.interval = 1.0 / max(rate, 0.001)
        self.last = 0.0
        self.calls = 0

    def acquire(self) -> None:
        now = time.monotonic()
        wait = self.interval - (now - self.last)
        if wait > 0:
            time.sleep(wait)
        self.last = time.monotonic()
        self.calls += 1


def load_json(path: Path, default: Any) -> Any:
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def save_json_atomic(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def load_index_rows() -> dict[str, dict[str, Any]]:
    rows: dict[str, dict[str, Any]] = {}
    if not INDEX_PATH.is_file():
        return rows
    for line in INDEX_PATH.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        row = json.loads(line)
        rows[row["id"]] = row
    return rows


def write_index_rows(rows: dict[str, dict[str, Any]]) -> None:
    tmp = INDEX_PATH.with_name(INDEX_PATH.name + ".tmp")
    with tmp.open("w", encoding="utf-8", newline="\n") as handle:
        for row in rows.values():
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    os.replace(tmp, INDEX_PATH)


def append_row(row: dict[str, Any]) -> None:
    with INDEX_PATH.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(row, ensure_ascii=False) + "\n")


def load_meta(row_id: str) -> dict[str, Any]:
    p = RESERVE_DIR / row_id / "meta.json"
    if not p.is_file():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def meta_repo(row: dict[str, Any], meta: dict[str, Any]) -> str:
    if row.get("source") == "skill-registry":
        return str(meta.get("repo") or "")
    repo = meta.get("repository")
    if isinstance(repo, dict):
        url = str(repo.get("url") or "").strip()
        if url:
            return url
    elif isinstance(repo, str) and repo.strip():
        return repo.strip()
    return str(meta.get("name") or row.get("url") or "")


def backfill_provenance(rows: dict[str, dict[str, Any]]) -> int:
    """给既有行补 repo / harvested_at，不改 verdict/reason/其它字段。"""

    changed = 0
    for row_id, row in rows.items():
        meta = load_meta(row_id)
        need = False
        if "repo" not in row:
            row["repo"] = meta_repo(row, meta)
            need = True
        if "harvested_at" not in row:
            row["harvested_at"] = row.get("fetched_at") or ""
            need = True
        if need:
            changed += 1
    if changed:
        write_index_rows(rows)
    return changed


def write_provenance(rows: dict[str, dict[str, Any]]) -> None:
    tmp = PROVENANCE_PATH.with_name(PROVENANCE_PATH.name + ".tmp")
    with tmp.open("w", encoding="utf-8", newline="\n") as handle:
        for row in rows.values():
            prov = {
                "id": row.get("id"),
                "source": row.get("source"),
                "repo": row.get("repo") or "",
                "harvested_at": row.get("harvested_at") or row.get("fetched_at") or "",
                "stars": row.get("stars"),
                "license_state": row.get("license_state"),
                "probe": row.get("probe"),
                "verdict": row.get("verdict"),
            }
            handle.write(json.dumps(prov, ensure_ascii=False) + "\n")
    os.replace(tmp, PROVENANCE_PATH)


def skill_rp_key(record: dict[str, Any]) -> tuple[str, str]:
    return (
        str(record.get("repo") or "").strip().lower(),
        str(record.get("path") or "").strip().lower(),
    )


def mcp_server_key(entry: dict[str, Any]) -> str:
    server = entry.get("server") or {}
    return str(server.get("name") or "").strip().lower()


def mcp_repo_key(entry: dict[str, Any]) -> str:
    server = entry.get("server") or {}
    repo = server.get("repository") or {}
    if isinstance(repo, dict):
        return str(repo.get("url") or "").strip().lower()
    return str(repo or "").strip().lower()


def unique_id(row: dict[str, Any], index: dict[str, dict[str, Any]]) -> dict[str, Any]:
    base = row["id"]
    if base not in index:
        return row
    key = str(row.get("url") or "") + "|" + str(row.get("repo") or "")
    digest = hashlib.sha1(key.encode("utf-8")).hexdigest()
    for width in (6, 8, 12, 40):
        cand = f"{base}-{digest[:width]}"
        if cand not in index:
            return dict(row, id=cand)
    return dict(row, id=f"{base}-{digest}")


class Crawler:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.reserve_dir = Path(args.reserve_dir)
        self.limiter = RateLimiter(args.rate)
        self.index = load_index_rows()
        self.state = load_json(STATE_PATH, {})
        self.state.setdefault("version", 1)
        self.state.setdefault("rate_limit_rps", args.rate)
        self.state.setdefault("retry", {"max_retries": 3, "backoff_seconds": [1, 2, 4]})
        self.state.setdefault("checkpoints", [])
        self.state.setdefault("skill", {})
        self.state.setdefault("mcp", {})
        self.since_checkpoint = 0
        self.harvested_at = iso(now_utc())
        self.summary = {"skill_added": 0, "skill_skipped": 0, "mcp_added": 0, "mcp_skipped": 0}

    # ---------- checkpoint ----------
    def checkpoint(self, source: str, force: bool = False) -> None:
        if not force and self.since_checkpoint < self.args.checkpoint_every:
            return
        self._sync_counts()
        self.state["last_checkpoint_at"] = iso(now_utc())
        self.state["checkpoints"].append(
            {
                "at": self.state["last_checkpoint_at"],
                "source": source,
                "since_previous": self.since_checkpoint,
                "index_rows": len(self.index),
            }
        )
        save_json_atomic(STATE_PATH, self.state)
        write_provenance(self.index)
        self.since_checkpoint = 0

    def _sync_counts(self) -> None:
        skill_rows = sum(1 for r in self.index.values() if r.get("source") == "skill-registry")
        mcp_rows = sum(1 for r in self.index.values() if r.get("source") == "mcp-registry")
        self.state["counts"] = {
            "index_rows": len(self.index),
            "skill": skill_rows,
            "mcp": mcp_rows,
        }

    # ---------- skill ----------
    def crawl_skill(self, target_total: int) -> None:
        ri.DEFAULT_SKILL_REGISTRY
        shards = ri.skill_registry_shards(Path(self.args.skill_registry))
        sk = self.state["skill"]
        start_shard_idx = int(sk.get("shard_index", 0))
        start_offset = int(sk.get("record_offset", 0))

        # 去重索引：既有 id + 既有/已抓 repo+path
        seen_rp: set[tuple[str, str]] = set()
        for row_id, row in self.index.items():
            if row.get("source") != "skill-registry":
                continue
            meta = load_meta(row_id)
            repo = str(meta.get("repo") or row.get("repo") or "").strip().lower()
            path = str(meta.get("path") or "").strip().lower()
            if repo or path:
                seen_rp.add((repo, path))

        total_skill = sum(1 for r in self.index.values() if r.get("source") == "skill-registry")
        if total_skill >= target_total:
            self.checkpoint("skill", force=True)
            return

        for si in range(start_shard_idx, len(shards)):
            shard = shards[si]
            try:
                data = self._retry_local(lambda p=shard: json.loads(p.read_text(encoding="utf-8")))
            except Exception as exc:  # pragma: no cover
                print(f"[warn] shard read failed {shard}: {exc}", file=sys.stderr)
                continue
            skills = [s for s in (data.get("skills") or []) if isinstance(s, dict)]
            offset0 = start_offset if si == start_shard_idx else 0
            for idx in range(offset0, len(skills)):
                if total_skill >= target_total:
                    sk.update({"shard_index": si, "record_offset": idx, "shard": str(shard)})
                    self.checkpoint("skill", force=True)
                    return
                if self.args.max_new and self.summary["skill_added"] >= self.args.max_new:
                    sk.update({"shard_index": si, "record_offset": idx, "shard": str(shard)})
                    self.checkpoint("skill", force=True)
                    return
                record = skills[idx]
                self.limiter.acquire()
                self.since_checkpoint += 1
                rp = skill_rp_key(record)
                row_id = ri.safe_id("skill", str(record.get("name") or ""))
                if rp in seen_rp or row_id in self.index:
                    self.summary["skill_skipped"] += 1
                    sk.update(
                        {
                            "shard_index": si,
                            "record_offset": idx + 1,
                            "shard": str(shard),
                            "examined": int(sk.get("examined", 0)) + 1,
                            "skipped": int(sk.get("skipped", 0)) + 1,
                        }
                    )
                    self.checkpoint("skill")
                    continue

                row, payload = ri.evaluate_skill(record, shard, now_utc())
                row = unique_id(row, self.index)
                row["repo"] = str(record.get("repo") or "")
                row["harvested_at"] = self.harvested_at
                ri.write_material(self.reserve_dir, row, payload)
                append_row(row)
                self.index[row["id"]] = row
                seen_rp.add(rp)
                self.summary["skill_added"] += 1
                total_skill += 1
                sk.update(
                    {
                        "shard_index": si,
                        "record_offset": idx + 1,
                        "shard": str(shard),
                        "examined": int(sk.get("examined", 0)) + 1,
                        "added": int(sk.get("added", 0)) + 1,
                    }
                )
                self.checkpoint("skill")

            sk.update({"shard_index": si + 1, "record_offset": 0})
            start_offset = 0
            self.checkpoint("skill", force=False)
        self.checkpoint("skill", force=True)

    # ---------- MCP ----------
    def _retry_local(self, fn):
        last = None
        for attempt in range(self.args.max_retries + 1):
            try:
                return fn()
            except Exception as exc:  # noqa: BLE001
                last = exc
                if attempt >= self.args.max_retries:
                    break
                time.sleep(2**attempt)
        raise last  # type: ignore[misc]

    def fetch_json(self, url: str, params: dict[str, Any], timeout: float = 30.0) -> Any:
        """带限流 + 3 次退避重试的 GET JSON。"""
        last: Exception | None = None
        for attempt in range(self.args.max_retries + 1):
            self.limiter.acquire()
            try:
                data = ri.fetch_json(url, params, timeout)
                return data
            except Exception as exc:  # noqa: BLE001
                last = exc
                if attempt >= self.args.max_retries:
                    break
                delay = (2**attempt)
                print(
                    f"[retry] {url} attempt={attempt + 1}/{self.args.max_retries} "
                    f"sleep={delay}s err={type(exc).__name__}: {exc}",
                    file=sys.stderr,
                )
                time.sleep(delay)
        raise RuntimeError(f"fetch failed after {self.args.max_retries} retries: {last}")

    def crawl_mcp(self, target_total: int) -> None:
        mc = self.state["mcp"]
        cursor = mc.get("cursor")
        exhausted = bool(mc.get("exhausted", False))

        seen_names: set[str] = set()
        seen_repos: set[str] = set()
        for row_id, row in self.index.items():
            if row.get("source") != "mcp-registry":
                continue
            meta = load_meta(row_id)
            name = str(meta.get("name") or "").strip().lower()
            if name:
                seen_names.add(name)
            repo = meta_repo(row, meta).strip().lower()
            if repo and str(row.get("url") or "") == repo:
                seen_repos.add(repo)
            # 以 server name 为主去重键，repo 另外记录
            if repo.startswith("http"):
                seen_repos.add(repo)

        total_mcp = sum(1 for r in self.index.values() if r.get("source") == "mcp-registry")
        if total_mcp >= target_total or exhausted:
            self.checkpoint("mcp", force=True)
            return

        page = 0
        while total_mcp < target_total:
            if self.args.max_new and self.summary["mcp_added"] >= self.args.max_new:
                break
            if cursor is not None and cursor != "":
                params = {"limit": 100, "cursor": cursor}
            else:
                params = {"limit": 100}
            data = self.fetch_json(self.args.mcp_url, params, timeout=30.0)
            page += 1
            entries = data.get("servers") if isinstance(data, dict) else data
            entries = [e for e in (entries or []) if isinstance(e, dict)]
            entries = [e for e in entries if ri._is_latest(e)]
            if not entries:
                exhausted = True
                break
            page_added_before = self.summary["mcp_added"]
            stopped_early = False
            for entry in entries:
                if total_mcp >= target_total:
                    stopped_early = total_mcp < target_total
                    break
                if self.args.max_new and self.summary["mcp_added"] >= self.args.max_new:
                    stopped_early = True
                    break
                self.limiter.acquire()
                self.since_checkpoint += 1
                name_key = mcp_server_key(entry)
                repo_key = mcp_repo_key(entry)
                row_id = ri.safe_id("mcp", str((entry.get("server") or {}).get("name") or ""))
                if (
                    not name_key
                    or name_key in seen_names
                    or (repo_key and repo_key in seen_repos)
                    or row_id in self.index
                ):
                    self.summary["mcp_skipped"] += 1
                    mc["skipped"] = int(mc.get("skipped", 0)) + 1
                    self.checkpoint("mcp")
                    continue

                row, payload = ri.evaluate_mcp(
                    entry,
                    fetched_at=now_utc(),
                    probe=ri.PROBE_NA,
                    probe_note="n/a（CU-19 批量抓取，遵守红线不逐条真调 MCP 探针）",
                )
                row = unique_id(row, self.index)
                repo_val = str((payload.get("repository") or {}).get("url") or "").strip()
                row["repo"] = repo_val or str(payload.get("name") or "")
                row["harvested_at"] = self.harvested_at
                ri.write_material(self.reserve_dir, row, payload)
                append_row(row)
                self.index[row["id"]] = row
                if name_key:
                    seen_names.add(name_key)
                if repo_key:
                    seen_repos.add(repo_key)
                self.summary["mcp_added"] += 1
                total_mcp += 1
                mc["added"] = int(mc.get("added", 0)) + 1
                mc["examined"] = int(mc.get("examined", 0)) + 1
                self.checkpoint("mcp")

            metadata = data.get("metadata") if isinstance(data, dict) else None
            next_cursor = metadata.get("nextCursor") if isinstance(metadata, dict) else None
            mc["pages"] = int(mc.get("pages", 0)) + 1
            mc["last_page_added"] = self.summary["mcp_added"] - page_added_before
            if stopped_early and next_cursor:
                # 在本页中途停下：保留本页游标，续跑时重放本页（已抓条目按去重跳过）
                mc["cursor"] = cursor
                mc["exhausted"] = False
            else:
                mc.update({"cursor": next_cursor, "exhausted": not bool(next_cursor)})
                cursor = next_cursor
            self.checkpoint("mcp", force=True)
            if stopped_early:
                break
            if not next_cursor:
                exhausted = True
                break
            if self.args.max_new and self.summary["mcp_added"] >= self.args.max_new:
                break

        self.checkpoint("mcp", force=True)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="CU-19 储备区爬虫（只写 data/reserve/）")
    parser.add_argument("--source", choices=("skill", "mcp", "all"), default="all")
    parser.add_argument("--reserve-dir", default=str(RESERVE_DIR))
    parser.add_argument("--skill-registry", default=str(ri.DEFAULT_SKILL_REGISTRY))
    parser.add_argument("--mcp-url", default=MCP_REGISTRY_URL)
    parser.add_argument("--target-skill", type=int, default=300)
    parser.add_argument("--target-mcp", type=int, default=120)
    parser.add_argument("--rate", type=float, default=5.0, help="每秒最多抓取/处理条数（上限 5）")
    parser.add_argument("--checkpoint-every", type=int, default=100)
    parser.add_argument("--max-retries", type=int, default=3)
    parser.add_argument("--max-new", type=int, default=0, help="本次最多新增 N 条（演示断点续跑用）")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if args.rate > 5.0:
        raise SystemExit("红线：限流不得超过 5 req/s")
    crawler = Crawler(args)
    changed = backfill_provenance(crawler.index)
    crawler.index = load_index_rows()
    crawler.summary["backfilled_existing"] = changed
    crawler.state["skill"]["before"] = sum(
        1 for r in crawler.index.values() if r.get("source") == "skill-registry"
    )
    crawler.state["mcp"]["before"] = sum(
        1 for r in crawler.index.values() if r.get("source") == "mcp-registry"
    )

    if args.source in ("skill", "all"):
        crawler.crawl_skill(args.target_skill)
    if args.source in ("mcp", "all"):
        crawler.crawl_mcp(args.target_mcp)
    crawler.checkpoint("final", force=True)
    crawler._sync_counts()
    save_json_atomic(STATE_PATH, crawler.state)
    write_provenance(crawler.index)
    crawler._sync_counts()
    out = dict(crawler.summary)
    out.update(crawler.state["counts"])
    out["limiter_calls"] = crawler.limiter.calls
    out["state"] = str(STATE_PATH)
    print(json.dumps(out, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
