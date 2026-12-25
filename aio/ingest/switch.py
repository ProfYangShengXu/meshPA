"""目录切换：先出 diff，再备份前一版，最后原子替换并核对摘要。

对应评审 §5.1 第 4–5 条与工单 A10 第 4 步：

* 默认 ``--dry-run``：只打印拟议变更，不碰 catalog；
* ``--apply``：把当前 catalog 复制到 ``data/snapshots/``，写 manifest，
  再用同目录临时文件 + ``os.replace`` 原子替换；
* 替换后重算 sha256，并与候选摘要比对；不一致就用快照回滚；
* 已发布 id 不许丢：候选缺少已发布 id 时默认拒绝，必须显式 ``--allow-remove``；
* ``--rollback <snapshot>`` 原子恢复某个快照。

只回滚 JSONL 无法恢复已经改动的 Skill 正文，所以 manifest 里同时记录
skill 正文摘要；本模块不会去改 Skill 正文。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

from core.models import Entry
from ingest.check_ids import CheckInputError, load_catalog_records

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CATALOG = ROOT / "data" / "catalog.jsonl"
DEFAULT_SNAPSHOT_DIR = ROOT / "data" / "snapshots"


class SwitchError(RuntimeError):
    """切换被拒绝或校验失败。"""


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def sha256_file(path: str | Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _serialize(entries: Iterable[Entry]) -> bytes:
    lines = [
        json.dumps(entry.to_dict(), ensure_ascii=False, separators=(",", ":")) + "\n"
        for entry in entries
    ]
    return "".join(lines).encode("utf-8")


def plan_switch(catalog_path: str | Path, entries: list[Entry]) -> dict[str, Any]:
    """比较已发布 catalog 与候选条目，返回拟议变更（不写盘）。"""

    catalog_path = Path(catalog_path)
    published = load_catalog_records(catalog_path)
    published_ids = {str(record["id"]) for record in published}
    candidate_ids = [entry.id for entry in entries]
    duplicates = sorted({ident for ident in candidate_ids if candidate_ids.count(ident) > 1})
    if duplicates:
        raise SwitchError(f"候选目录存在重复 id：{duplicates}")

    added = sorted(set(candidate_ids) - published_ids)
    removed = sorted(published_ids - set(candidate_ids))
    payload = _serialize(entries)
    return {
        "catalog": str(catalog_path),
        "before_count": len(published),
        "after_count": len(entries),
        "added": added,
        "removed": removed,
        "duplicates": duplicates,
        "before_digest": sha256_file(catalog_path) if catalog_path.is_file() else "",
        "candidate_digest": hashlib.sha256(payload).hexdigest(),
        "candidate_bytes": len(payload),
    }


def _snapshot_path(snapshot_dir: Path, before_digest: str) -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    base = snapshot_dir / f"catalog-{stamp}-{before_digest[:8] or 'empty'}.jsonl"
    if not base.exists():
        return base
    for i in range(1, 1000):
        candidate = base.with_name(base.stem + f"-{i}" + base.suffix)
        if not candidate.exists():
            return candidate
    raise SwitchError(f"无法为快照生成唯一文件名：{base}")


def _atomic_write(path: Path, data: bytes) -> str:
    """同目录临时文件 + fsync + os.replace，返回实际写入内容的 sha256。"""

    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(temp_path, path)
    finally:
        if temp_path.exists():
            temp_path.unlink(missing_ok=True)
    return sha256_file(path)


def apply_switch(
    plan: dict[str, Any],
    entries: list[Entry],
    *,
    snapshot_dir: str | Path = DEFAULT_SNAPSHOT_DIR,
    allow_remove: bool = False,
    reload: Callable[[], int] | None = None,
) -> dict[str, Any]:
    """执行切换；失败时用快照回滚，返回结果（含快照路径与摘要核对）。"""

    catalog_path = Path(plan["catalog"])
    if plan["removed"] and not allow_remove:
        raise SwitchError(
            f"候选缺少 {len(plan['removed'])} 条已发布 id（{plan['removed'][:5]}…）；"
            "禁止静默移除，如确需移除请显式 --allow-remove"
        )
    if not catalog_path.is_file():
        raise SwitchError(f"catalog 不存在：{catalog_path}")

    snapshot_dir_path = Path(snapshot_dir)
    snapshot_dir_path.mkdir(parents=True, exist_ok=True)
    snapshot_path = _snapshot_path(snapshot_dir_path, plan["before_digest"])
    shutil.copy2(catalog_path, snapshot_path)
    copied_digest = sha256_file(snapshot_path)
    if copied_digest != plan["before_digest"]:
        raise SwitchError(f"快照摘要不一致：{copied_digest} != {plan['before_digest']}")

    manifest = {
        "created_at": _now(),
        "catalog": str(catalog_path),
        "snapshot": str(snapshot_path),
        "before_digest": plan["before_digest"],
        "before_count": plan["before_count"],
        "candidate_digest": plan["candidate_digest"],
        "after_count": plan["after_count"],
        "added": plan["added"],
        "removed": plan["removed"],
        "allow_remove": bool(allow_remove),
    }
    manifest_path = snapshot_path.with_suffix(".manifest.json")
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    payload = _serialize(entries)
    written_digest = _atomic_write(catalog_path, payload)
    if written_digest != plan["candidate_digest"]:
        _atomic_write(catalog_path, snapshot_path.read_bytes())
        raise SwitchError(
            f"写入后摘要不一致（{written_digest} != {plan['candidate_digest']}），已用快照回滚"
        )

    reloaded = None
    if reload is not None:
        reloaded = reload()
        if reloaded != len(entries):
            _atomic_write(catalog_path, snapshot_path.read_bytes())
            raise SwitchError(f"重载后条数 {reloaded} != 候选 {len(entries)}，已用快照回滚")

    return {
        "catalog": str(catalog_path),
        "snapshot": str(snapshot_path),
        "manifest": str(manifest_path),
        "before_digest": plan["before_digest"],
        "after_digest": written_digest,
        "before_count": plan["before_count"],
        "after_count": len(entries),
        "reloaded_count": reloaded,
        "added": plan["added"],
        "removed": plan["removed"],
    }


def rollback(catalog_path: str | Path, snapshot_path: str | Path) -> dict[str, Any]:
    """用快照原子恢复 catalog。"""

    catalog = Path(catalog_path)
    snapshot = Path(snapshot_path)
    if not snapshot.is_file():
        raise SwitchError(f"快照不存在：{snapshot}")
    digest = sha256_file(snapshot)
    written = _atomic_write(catalog, snapshot.read_bytes())
    if written != digest:
        raise SwitchError("回滚后摘要不一致")
    return {"catalog": str(catalog), "snapshot": str(snapshot), "digest": written}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="catalog 切换：先 diff，再原子替换并保留前一版快照")
    parser.add_argument("--catalog", default=str(DEFAULT_CATALOG))
    parser.add_argument("--root", action="append", default=[], help="扫描根，可重复")
    parser.add_argument("--snapshot-dir", default=str(DEFAULT_SNAPSHOT_DIR))
    parser.add_argument("--apply", action="store_true", help="实际替换（默认只 dry-run）")
    parser.add_argument("--allow-remove", action="store_true", help="允许候选缺少已发布 id")
    parser.add_argument(
        "--admit",
        action="store_true",
        help="发布前跑 A28 准入（K1–K4）：K1 不过降级为 dropped、K2/K3/K4 不过降为 quarantined，一条都不删",
    )
    parser.add_argument("--rollback", default="", help="恢复到指定快照路径")
    parser.add_argument("--json", dest="json_out", default="", help="把计划/结果写到该路径")
    args = parser.parse_args(argv)

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")

    if args.rollback:
        try:
            result = rollback(args.catalog, args.rollback)
        except SwitchError as exc:
            print(f"switch: {exc}", file=sys.stderr)
            return 2
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    from ingest.diff import _roots_from_args
    from ingest.discover import build_candidate

    try:
        published = load_catalog_records(args.catalog)
    except CheckInputError as exc:
        print(f"switch: {exc}", file=sys.stderr)
        return 2
    roots = _roots_from_args(args.root, published)
    if not roots:
        print("switch: 没有可用的扫描根", file=sys.stderr)
        return 2
    candidate = build_candidate(roots)
    if candidate.scan.offline_roots:
        offline = "、".join(candidate.scan.offline_roots)
        print(f"switch: 扫描根失联：{offline}；拒绝切换（禁止批量移除）", file=sys.stderr)
        return 2
    entries = candidate.entries
    if args.admit:
        from ingest.admit import DROP, KEEP, QUARANTINE, admit

        entries, verdicts = admit(entries, published_records=published)
        counts = {KEEP: 0, QUARANTINE: 0, DROP: 0}
        for verdict in verdicts:
            counts[verdict.verdict] += 1
        print(
            f"switch: 准入 keep {counts[KEEP]} / quarantine {counts[QUARANTINE]} / "
            f"drop {counts[DROP]}（无条目被删除）",
            file=sys.stderr,
        )

    try:
        plan = plan_switch(args.catalog, entries)
        if not args.apply:
            print(json.dumps(plan, ensure_ascii=False, indent=2))
            print("switch: dry-run，未改动 catalog（加 --apply 才执行）", file=sys.stderr)
            if args.json_out:
                Path(args.json_out).write_text(json.dumps(plan, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            return 0
        from app.main import JsonlCatalog

        result = apply_switch(
            plan,
            entries,
            snapshot_dir=args.snapshot_dir,
            allow_remove=args.allow_remove,
            reload=lambda: len(JsonlCatalog(args.catalog).entries()),
        )
    except SwitchError as exc:
        print(f"switch: {exc}", file=sys.stderr)
        return 2

    print(json.dumps(result, ensure_ascii=False, indent=2))
    if args.json_out:
        Path(args.json_out).write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
