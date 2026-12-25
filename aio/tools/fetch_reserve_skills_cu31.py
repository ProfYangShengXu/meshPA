"""CU-31 · 拉取 reserve 里 225 条带星 skill 的 SKILL.md 正文。

源：``data/reserve/index.jsonl`` 中 ``id`` 以 ``skill.`` 开头的条目。
GitHub blob 链接改写成 raw.githubusercontent.com 的 raw 链接，
不猜目录补全、不 clone；抓不到（404/网络/非 blob 链接）把原因写进
``data/reserve/fetch_state_cu31.json``。

落盘：``C:\\Users\\45140\\AppData\\Local\\hermes\\skills-reserve\\<slug>\\SKILL.md``
（slug = reserve id 去掉 ``skill.`` 前缀）。该目录 Hermes 不扫。

限流 5 req/s；网络/429/5xx 失败退避重试 3 次；每 50 条写一次 checkpoint。
"""

from __future__ import annotations

import hashlib
import json
import re
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RESERVE_INDEX = ROOT / "data" / "reserve" / "index.jsonl"
STATE_PATH = ROOT / "data" / "reserve" / "fetch_state_cu31.json"

# Windows 上的真实落盘位置；WSL 下映射到 /mnt/c/...，两边等价。
WINDOWS_RESERVE_ROOT = Path(r"C:\Users\45140\AppData\Local\hermes\skills-reserve")


def _reserve_root() -> Path:
    if WINDOWS_RESERVE_ROOT.exists():
        return WINDOWS_RESERVE_ROOT
    alt = Path("/mnt/c/Users/45140/AppData/Local/hermes/skills-reserve")
    if alt.exists() or alt.parent.exists():
        return alt
    return WINDOWS_RESERVE_ROOT


RESERVE_ROOT = _reserve_root()
RATE_LIMIT_RPS = 5.0
CHECKPOINT_EVERY = 50
MAX_RETRIES = 3
BLOB_RE = re.compile(r"^https://github\.com/([^/]+)/([^/]+)/blob/(.+)$")
SAFE_SLUG_RE = re.compile(r"[^A-Za-z0-9._-]+")


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def slug_of(reserve_id: str) -> str:
    raw = reserve_id[len("skill.") :] if reserve_id.startswith("skill.") else reserve_id
    slug = SAFE_SLUG_RE.sub("-", raw).strip(".-")
    return slug or "skill"


def raw_url_of(blob_url: str) -> str:
    match = BLOB_RE.match((blob_url or "").strip())
    if not match:
        return ""
    owner, repo, rest = match.groups()
    return f"https://raw.githubusercontent.com/{owner}/{repo}/{rest}"


def load_reserve_skill_rows(path: Path = RESERVE_INDEX) -> list[dict]:
    rows: list[dict] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        if str(row.get("id", "")).startswith("skill."):
            rows.append(row)
    return rows


def _fetch_once(url: str, timeout: float = 30.0) -> tuple[int | None, bytes, str]:
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": "aio-cu31-skill-fetch/1.0",
            "Accept": "text/markdown,text/plain,*/*",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return int(getattr(response, "status", 200)), response.read(), ""
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read()
        except Exception:
            body = b""
        return int(exc.code), body, f"HTTP {exc.code} {exc.reason}".strip()
    except Exception as exc:  # URLError / TimeoutError / 连接中断
        return None, b"", f"{type(exc).__name__}: {exc}"


def fetch_one(item: dict, last_request_at: list[float]) -> dict:
    raw_url = raw_url_of(item.get("url", ""))
    record: dict = {
        "reserve_id": item["id"],
        "slug": slug_of(item["id"]),
        "url": item.get("url", ""),
        "raw_url": raw_url,
        "status": "failed",
        "http_status": None,
        "attempts": 0,
        "bytes": 0,
        "sha256": "",
        "reason": "",
        "fetched_at": "",
    }
    if not raw_url:
        record["reason"] = "invalid_url: 不是 GitHub blob 链接，未猜路径"
        record["fetched_at"] = now_iso()
        return record

    last_error = ""
    for attempt in range(1, MAX_RETRIES + 1):
        record["attempts"] = attempt
        # 全局 5 req/s 限流（串行也保持最小间隔，重试间隙同样计入）。
        elapsed = time.monotonic() - last_request_at[0]
        if elapsed < 1.0 / RATE_LIMIT_RPS:
            time.sleep(1.0 / RATE_LIMIT_RPS - elapsed)
        last_request_at[0] = time.monotonic()

        status, body, error = _fetch_once(raw_url)
        record["http_status"] = status
        if status == 200 and body:
            record["status"] = "ok"
            record["bytes"] = len(body)
            record["sha256"] = hashlib.sha256(body).hexdigest()
            record["reason"] = ""
            record["fetched_at"] = now_iso()
            target = RESERVE_ROOT / record["slug"] / "SKILL.md"
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_name(f".{target.name}.tmp")
            tmp.write_bytes(body)
            tmp.replace(target)
            return record

        if status is not None and 400 <= status < 500 and status != 429:
            # 404 等确定性失败不重试，直接记原因。
            last_error = error or f"HTTP {status}"
            break
        last_error = error or ("empty body" if status == 200 else "fetch failed")
        if attempt < MAX_RETRIES:
            time.sleep(0.5 * (2 ** (attempt - 1)))

    record["reason"] = last_error or "fetch failed"
    record["fetched_at"] = now_iso()
    return record


def _summarize(state: dict) -> None:
    items = state.get("items") or {}
    state["total"] = len(items)
    state["ok"] = sum(1 for entry in items.values() if entry.get("status") == "ok")
    state["failed"] = sum(1 for entry in items.values() if entry.get("status") != "ok")


def save_state(state: dict, path: Path = STATE_PATH) -> None:
    _summarize(state)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(
        json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    tmp.replace(path)


def run(
    *,
    reserve_index: Path = RESERVE_INDEX,
    state_path: Path = STATE_PATH,
    reserve_root: Path | None = None,
    limit: int | None = None,
) -> dict:
    global RESERVE_ROOT
    if reserve_root is not None:
        RESERVE_ROOT = Path(reserve_root)
    rows = load_reserve_skill_rows(reserve_index)
    if limit is not None:
        rows = rows[:limit]
    existing: dict = {}
    if state_path.is_file():
        try:
            existing = json.loads(state_path.read_text(encoding="utf-8")).get("items") or {}
        except Exception:
            existing = {}
    state: dict = {
        "cu": "CU-31",
        "source": str(reserve_index.relative_to(ROOT) if reserve_index.is_relative_to(ROOT) else reserve_index),
        "reserve_root": str(WINDOWS_RESERVE_ROOT),
        "filesystem_root": str(RESERVE_ROOT),
        "rate_limit_rps": RATE_LIMIT_RPS,
        "checkpoint_every": CHECKPOINT_EVERY,
        "started_at": now_iso(),
        "last_checkpoint_at": "",
        "checkpoints": [],
        "items": existing,
    }
    last_request_at = [0.0]
    for index, row in enumerate(rows, start=1):
        slug = slug_of(row["id"])
        prior = existing.get(slug)
        target = RESERVE_ROOT / slug / "SKILL.md"
        skipped_ok = (
            prior
            and prior.get("status") == "ok"
            and prior.get("reserve_id") == row.get("id")
            and target.is_file()
            and target.stat().st_size > 0
        )
        if not skipped_ok:
            state["items"][slug] = fetch_one(row, last_request_at)
        if index % CHECKPOINT_EVERY == 0:
            at = now_iso()
            state["last_checkpoint_at"] = at
            state["checkpoints"].append({"at": at, "processed": index, "ok": sum(
                1 for entry in state["items"].values() if entry.get("status") == "ok"
            ), "failed": sum(
                1 for entry in state["items"].values() if entry.get("status") != "ok"
            )})
            save_state(state, state_path)
    at = now_iso()
    state["finished_at"] = at
    state["last_checkpoint_at"] = at
    state["checkpoints"].append({"at": at, "processed": len(rows), "ok": sum(
        1 for entry in state["items"].values() if entry.get("status") == "ok"
    ), "failed": sum(
        1 for entry in state["items"].values() if entry.get("status") != "ok"
    ), "final": True})
    save_state(state, state_path)
    return state


def main() -> int:
    state = run()
    print(
        f"CU-31 拉取完成：total={state['total']} ok={state['ok']} failed={state['failed']} "
        f"root={state['reserve_root']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
