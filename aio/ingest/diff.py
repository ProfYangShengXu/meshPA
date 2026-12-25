"""目录差异报告：把「已发布 catalog」和「当前扫描结果」逐项对比。

原则（评审 §5.1 第 2 条 / 工单 A10 第 1 步）：

* **只读**。本模块绝不写 ``data/catalog.jsonl``；要切换目录走 ``ingest.switch``。
* 根目录失联时**禁止批量移除**：失联根下的已发布条目记为「受保护」，
  从 ``disappeared`` 里剔除，并以非 0 退出码报错。
* 同名 skill 出现在多个文件时报告冲突，**不按先扫到的归属**；
  冲突条目不参与 added / disappeared / path_moved 的判断。

用法::

    python -m ingest.diff                      # 用 catalog 里记录的根重新扫描
    python -m ingest.diff --root D:/skills     # 指定根
    python -m ingest.diff --check              # 有差异时退出码 1

退出码：0 无差异（或仅报告）；1 ``--check`` 下有差异；2 输入不可读或根失联。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter
from pathlib import Path
from typing import Any, Iterable

from core.models import KIND_SKILL, KIND_TOOL, Entry
from ingest.check_ids import CheckInputError, load_catalog_records
from ingest.discover import (
    ROOT_OFFLINE,
    Candidate,
    DiscoverResult,
    canonical_root,
    discover_skills,
    resolve_root_for_os,
)
from ingest.skills import TOOL_SEEDS, default_roots

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CATALOG = ROOT / "data" / "catalog.jsonl"

# 只比较这些会改变「条目的含义」的字段；status 与 availability 不在其中。
_META_FIELDS = (
    "name",
    "version",
    "group",
    "use_when",
    "not_for",
    "description",
    "files",
    "tools",
    "sig",
    "schema",
)


def _id_of(record: dict[str, Any]) -> str:
    return str(record.get("id", ""))


def _exec_ref(record: dict[str, Any]) -> dict[str, Any]:
    ref = record.get("exec_ref")
    return ref if isinstance(ref, dict) else {}


def _candidate_records(entries: Iterable[Entry]) -> list[dict[str, Any]]:
    return [entry.to_dict() for entry in entries]


def _skill_path(record: dict[str, Any]) -> Path | None:
    ref = _exec_ref(record)
    if ref.get("adapter") != "skill_dir":
        return None
    root = ref.get("root")
    rel = ref.get("dir")
    if not root or not rel:
        return None
    return resolve_root_for_os(root) / str(rel) / "SKILL.md"


def _digest_file(path: Path | None) -> str | None:
    if path is None:
        return None
    try:
        import hashlib

        # 与 ingest.discover 完全一致：先按 UTF-8 文本读，再对重新编码的字节取摘要。
        # 直接用 read_bytes 会在 Windows 上把 CRLF 算进去，导致同一文件「正文变化」。
        text = path.read_text(encoding="utf-8")
        return hashlib.sha256(text.encode("utf-8")).hexdigest()
    except (OSError, UnicodeDecodeError):
        return None


def _meta_diff(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    changes: dict[str, Any] = {}
    for field in _META_FIELDS:
        left = before.get(field)
        right = after.get(field)
        if left != right:
            changes[field] = {"before": left, "after": right}
    return changes


def _published_skill_roots(published: list[dict[str, Any]]) -> list[str]:
    roots: list[str] = []
    seen: set[str] = set()
    for record in published:
        if record.get("kind") != KIND_SKILL:
            continue
        root = _exec_ref(record).get("root")
        if not isinstance(root, str) or not root:
            continue
        key = canonical_root(root)
        if key in seen:
            continue
        seen.add(key)
        roots.append(root)
    return roots


def _roots_from_args(args_roots: list[str], published: list[dict[str, Any]]) -> list[Path]:
    if args_roots:
        return [Path(root) for root in args_roots]
    published_roots = _published_skill_roots(published)
    if published_roots:
        return [resolve_root_for_os(root) for root in published_roots]
    return [Path(root) for root in default_roots()]


def build_report(
    published: list[dict[str, Any]],
    candidate: list[Entry],
    scan: DiscoverResult,
    *,
    scanned_roots: list[str] | None = None,
) -> dict[str, Any]:
    """生成差异报告（纯函数，便于测试）。"""

    published_by_id = {_id_of(record): record for record in published}
    candidate_by_id = {entry.id: entry.to_dict() for entry in candidate}

    offline = {canonical_root(root) for root in scan.offline_roots}
    scanned = {canonical_root(root) for root in (scanned_roots or list(scan.roots))}
    published_roots = {
        _id_of(record): canonical_root(_exec_ref(record)["root"])
        for record in published
        if isinstance(_exec_ref(record).get("root"), str)
    }
    # 已发布条目的根要么在本次扫描里，要么就该被保护；没扫到的根不当作「消失」。
    not_scanned = {key for key in published_roots.values() if key not in scanned}
    protected_roots = offline | not_scanned

    protected: list[dict[str, str]] = []
    disappeared: list[str] = []
    for ident in sorted(set(published_by_id) - set(candidate_by_id)):
        root_key = published_roots.get(ident)
        if root_key is not None and root_key in protected_roots:
            reason = "scan_root_offline" if root_key in offline else "scan_root_not_scanned"
            protected.append({"id": ident, "reason": reason, "root": _exec_ref(published_by_id[ident]).get("root", "")})
        else:
            disappeared.append(ident)

    added = sorted(set(candidate_by_id) - set(published_by_id))

    path_moved: list[dict[str, Any]] = []
    metadata_changed: list[dict[str, Any]] = []
    tool_signature_changed: list[dict[str, Any]] = []
    body_digest_changed: list[dict[str, Any]] = []
    body_digest_unavailable: list[str] = []

    for ident in sorted(set(published_by_id) & set(candidate_by_id)):
        before = published_by_id[ident]
        after = candidate_by_id[ident]
        before_ref = _exec_ref(before)
        after_ref = _exec_ref(after)

        before_root = before_ref.get("root")
        after_root = after_ref.get("root")
        before_dir = before_ref.get("dir")
        after_dir = after_ref.get("dir")
        if before.get("kind") == KIND_SKILL:
            root_changed = (
                canonical_root(before_root) != canonical_root(after_root)
                if before_root and after_root
                else before_root != after_root
            )
            if root_changed or before_dir != after_dir:
                path_moved.append(
                    {
                        "id": ident,
                        "before": {"root": before_root, "dir": before_dir},
                        "after": {"root": after_root, "dir": after_dir},
                    }
                )
        elif before.get("kind") == KIND_TOOL and before_ref != after_ref:
            path_moved.append({"id": ident, "before": before_ref, "after": after_ref})

        changes = _meta_diff(before, after)
        if changes:
            metadata_changed.append({"id": ident, "changes": changes})
            if before.get("kind") == KIND_TOOL and ("sig" in changes or "schema" in changes):
                tool_signature_changed.append(
                    {"id": ident, "sig": changes.get("sig"), "schema": changes.get("schema")}
                )

        if before.get("kind") == KIND_SKILL:
            old_digest = _digest_file(_skill_path(before))
            new_digest = scan.digests.get(ident)
            if old_digest is None:
                body_digest_unavailable.append(ident)
            elif new_digest is not None and old_digest != new_digest:
                body_digest_changed.append(
                    {"id": ident, "before": old_digest, "after": new_digest}
                )

    published_counts = Counter(_id_of(record) for record in published)
    candidate_counts = Counter(record.get("id") for record in candidate_by_id.values())

    conflicts = [conflict.to_dict() for conflict in scan.conflicts]
    duplicate_ids = {
        "published": sorted(ident for ident, n in published_counts.items() if n > 1),
        "candidate": sorted(ident for ident, n in candidate_counts.items() if n > 1),
    }

    actionable = any(
        [
            added,
            disappeared,
            path_moved,
            metadata_changed,
            tool_signature_changed,
            body_digest_changed,
            conflicts,
            duplicate_ids["published"],
            duplicate_ids["candidate"],
        ]
    )
    root_offline = sorted(scan.offline_roots)
    return {
        "catalog": {
            "published": len(published),
            "candidate": len(candidate),
            "kinds": dict(sorted(Counter(record.get("kind") for record in candidate_by_id.values()).items())),
        },
        "roots": {
            "scanned": {root: state for root, state in scan.roots.items()},
            "offline": root_offline,
            "not_scanned": sorted(not_scanned),
        },
        "root_error": bool(root_offline),
        "protected": protected,
        "added": added,
        "disappeared": disappeared,
        "path_moved": path_moved,
        "metadata_changed": metadata_changed,
        "tool_signature_changed": tool_signature_changed,
        "body_digest_changed": body_digest_changed,
        "body_digest_unavailable": sorted(body_digest_unavailable),
        "conflicts": conflicts,
        "duplicate_ids": duplicate_ids,
        "actionable": actionable,
    }


def render_markdown(report: dict[str, Any]) -> str:
    """把报告渲染成人类可读的 Markdown（不省略任何条目）。"""

    lines: list[str] = ["# A10 目录差异报告", ""]
    catalog = report["catalog"]
    lines.append(
        f"- 已发布：**{catalog['published']}** 条；本次扫描候选：**{catalog['candidate']}** 条"
        f"（{', '.join(f'{k} {v}' for k, v in catalog['kinds'].items())}）"
    )
    lines.append(f"- 扫描根：{json.dumps(report['roots']['scanned'], ensure_ascii=False)}")
    if report["root_error"]:
        lines.append("- **扫描根失联：已禁止批量移除，本次不把失联根下的条目记为消失。**")
    lines.append("")

    def section(title: str, items: list[Any], formatter) -> None:
        lines.append(f"## {title}（{len(items)}）")
        if not items:
            lines.append("- 无")
        for item in items:
            lines.append(f"- {formatter(item)}")
        lines.append("")

    section("新增", report["added"], lambda x: f"`{x}`")
    section("消失（已扣除受保护项）", report["disappeared"], lambda x: f"`{x}`")
    section(
        "受保护（根失联/未扫描，不判消失）",
        report["protected"],
        lambda x: f"`{x['id']}` — {x['reason']}（{x.get('root', '')}）",
    )
    section(
        "路径迁移",
        report["path_moved"],
        lambda x: f"`{x['id']}`：{json.dumps(x['before'], ensure_ascii=False)} → {json.dumps(x['after'], ensure_ascii=False)}",
    )
    section(
        "元数据变化",
        report["metadata_changed"],
        lambda x: f"`{x['id']}`：{', '.join(sorted(x['changes']))}",
    )
    section(
        "工具签名变化",
        report["tool_signature_changed"],
        lambda x: f"`{x['id']}`",
    )
    section(
        "正文摘要变化",
        report["body_digest_changed"],
        lambda x: f"`{x['id']}`：{x['before'][:12]} → {x['after'][:12]}",
    )
    section("正文不可读（摘要缺失）", report["body_digest_unavailable"], lambda x: f"`{x}`")
    section(
        "同名冲突（不按先扫到的归属）",
        report["conflicts"],
        lambda x: f"`{x['id']}` 出现在 {len(x['paths'])} 处：" + "；".join(f"`{p}`" for p in x["paths"]),
    )
    lines.append("## 重复 id")
    lines.append(f"- published：{report['duplicate_ids']['published'] or '无'}")
    lines.append(f"- candidate：{report['duplicate_ids']['candidate'] or '无'}")
    lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="对比已发布 catalog 与当前扫描结果（只读）")
    parser.add_argument("--catalog", default=str(DEFAULT_CATALOG), help="已发布 catalog.jsonl")
    parser.add_argument("--root", action="append", default=[], help="扫描根，可重复；默认用 catalog 里记录的根")
    parser.add_argument("--no-tools", action="store_true", help="候选只含 skill")
    parser.add_argument("--json", dest="json_out", default="", help="额外把 JSON 报告写到该路径")
    parser.add_argument("--out", default="", help="把 Markdown 报告写到该路径（默认 stdout）")
    parser.add_argument("--check", action="store_true", help="有差异时退出码 1")
    args = parser.parse_args(argv)

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")

    try:
        published = load_catalog_records(args.catalog)
    except CheckInputError as exc:
        print(f"diff: {exc}", file=sys.stderr)
        return 2

    roots = _roots_from_args(args.root, published)
    if not roots:
        print("diff: 没有可用的扫描根（catalog 里没有记录根，config 也没配）", file=sys.stderr)
        return 2

    scan = discover_skills(roots)
    tools = [] if args.no_tools else list(TOOL_SEEDS)
    candidate = Candidate(entries=tools + scan.entries, scan=scan)
    report = build_report(published, candidate.entries, scan)

    markdown = render_markdown(report)
    if args.out:
        Path(args.out).write_text(markdown + "\n", encoding="utf-8")
    else:
        print(markdown)
    if args.json_out:
        Path(args.json_out).write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )

    if report["root_error"]:
        offline = "、".join(report["roots"]["offline"])
        print(
            f"diff: 扫描根失联：{offline}；已保护 {len(report['protected'])} 条，禁止批量移除",
            file=sys.stderr,
        )
        return 2

    print(
        "diff: "
        f"added {len(report['added'])} / disappeared {len(report['disappeared'])} / "
        f"moved {len(report['path_moved'])} / metadata {len(report['metadata_changed'])} / "
        f"conflicts {len(report['conflicts'])} / protected {len(report['protected'])}",
        file=sys.stderr,
    )
    if args.check and report["actionable"]:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
