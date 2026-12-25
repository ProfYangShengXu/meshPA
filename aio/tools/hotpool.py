#!/usr/bin/env python3
"""Hermes 技能热池：热池 40 条留在提示里，其余 257 条移到同级 skills-cold（Hermes 看不见、AIO 仍检得到）。

用法::

    python -m tools.hotpool plan    --hot 40 [--write-list PATH]   # 只读：算「留 / 移」，打印表格，不落盘
    python -m tools.hotpool apply   [--dry-run]                    # 按名单移动目录 hot -> cold
    python -m tools.hotpool restore [--dry-run]                    # 反向移动 cold -> hot，冷池清空
    python -m tools.hotpool verify  [--dry-run] [--check-names]    # 计数 + 抽样 + 名单校验

落点::

    <hermes>/skills/          热池（Hermes 扫描根）
    <hermes>/skills-cold/     冷池（同级目录，保留 <cat>/<name> 相对路径）
    <hermes>/skills-hot.txt   名单：一行一个技能名，# 开头为注释

规则：幂等 / 目标已存在则停（不覆盖）/ 名单有磁盘无则报 missing /
只移动含 SKILL.md 的目录 / 不删文件、不改 SKILL.md、不碰 .archive。
纯标准库。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import sys
import time
from pathlib import Path
from typing import Iterable, Sequence

DEFAULT_HOT_N = 40
DEFAULT_DAYS = 90

# 常驻必备：使用次数不足以进前 N 时也应常驻的 10 条（CU-09 §3）。
REQUIRED: tuple[str, ...] = (
    "hermes-agent",
    "coding-agent-task-specs",
    "agent-orchestration-layer-design",
    "coursework-deliverables",
    "study-material-production",
    "printable-exam-paper",
    "presentation-deck-authoring",
    "cuhk-course-planning",
    "windows-file-write",
    "chinese-docx-deliverables",
)

TOP_LEVEL_LABEL = "(top-level)"


# ---------------------------------------------------------------------------
# 路径
# ---------------------------------------------------------------------------


def hermes_home() -> Path:
    env = os.environ.get("HERMES_HOME")
    if env:
        return Path(env)
    candidates = [
        Path(r"C:/Users/45140/AppData/Local/hermes"),
        Path("/mnt/c/Users/45140/AppData/Local/hermes"),
        Path.home() / "AppData" / "Local" / "hermes",
        Path.home() / ".hermes",
    ]
    for cand in candidates:
        if cand.is_dir():
            return cand
    return candidates[0]


class Paths:
    def __init__(self, home: Path | None = None, hot_list: str | None = None) -> None:
        self.home = Path(home) if home else hermes_home()
        self.hot_root = self.home / "skills"
        self.cold_root = self.home / "skills-cold"
        self.hot_list = Path(hot_list) if hot_list else self.home / "skills-hot.txt"
        self.db = self.home / "state.db"


# ---------------------------------------------------------------------------
# 磁盘事实
# ---------------------------------------------------------------------------


def scan_root(root: Path) -> dict[str, tuple[str, ...]]:
    """扫描一个池根：返回 {技能名: 相对路径 parts}。

    只收含 SKILL.md 的目录；跳过 .archive / .git 等点目录（与 ingest.skills 同口径）。
    技能名取目录名（当前 297 条与 SKILL.md frontmatter 的 name 完全一致）。
    """
    found: dict[str, tuple[str, ...]] = {}
    if not root.is_dir():
        return found
    for skill_md in sorted(root.rglob("SKILL.md")):
        rel_parts = skill_md.relative_to(root).parts
        if any(part.startswith(".") for part in rel_parts):
            continue
        name = skill_md.parent.name
        found.setdefault(name, rel_parts[:-1])
    return found


def category_of(rel_parts: Sequence[str]) -> str:
    """相对路径（不含 SKILL.md）的第一段 = 类别；直接躺在池根下的技能算 top-level。"""
    return rel_parts[0] if len(rel_parts) > 1 else TOP_LEVEL_LABEL


def dir_of(root: Path, rel_parts: Sequence[str]) -> Path:
    return root.joinpath(*rel_parts)


# ---------------------------------------------------------------------------
# 使用统计（state.db）
# ---------------------------------------------------------------------------


def usage_stats(db: Path, days: int = DEFAULT_DAYS, now: float | None = None) -> dict[str, dict]:
    """近 N 天 skill_view 调用统计：{name: {count, last}}。只读打开 state.db。"""
    stats: dict[str, dict] = {}
    if not db.is_file():
        return stats
    now = time.time() if now is None else now
    cutoff = now - days * 86400
    uri = f"file:{Path(db).as_posix()}?mode=ro"
    con = sqlite3.connect(uri, uri=True)
    try:
        rows = con.execute(
            "SELECT timestamp, tool_calls FROM messages "
            "WHERE timestamp >= ? AND tool_calls LIKE '%skill_view%'",
            (cutoff,),
        )
        for ts, raw in rows:
            try:
                calls = json.loads(raw)
            except (TypeError, ValueError):
                continue
            if not isinstance(calls, list):
                continue
            for call in calls:
                fn = (call or {}).get("function") or {}
                if fn.get("name") != "skill_view":
                    continue
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                except (TypeError, ValueError):
                    continue
                name = args.get("name") or args.get("skill")
                if not name:
                    continue
                rec = stats.setdefault(str(name), {"count": 0, "last": 0.0})
                rec["count"] += 1
                rec["last"] = max(rec["last"], float(ts or 0))
    finally:
        con.close()
    return stats


def rank(stats: dict[str, dict]) -> list[str]:
    """次数降序；同次数按最近使用时间降序；再按名字。"""
    return sorted(stats, key=lambda n: (-stats[n]["count"], -stats[n]["last"], n))


# ---------------------------------------------------------------------------
# 名单
# ---------------------------------------------------------------------------


def read_list(path: Path) -> list[str]:
    names: list[str] = []
    seen: set[str] = set()
    if not path.is_file():
        return names
    for line in path.read_text(encoding="utf-8").splitlines():
        name = line.strip()
        if not name or name.startswith("#") or name in seen:
            continue
        seen.add(name)
        names.append(name)
    return names


def write_list(path: Path, names: Sequence[str], header: Sequence[str] = ()) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    body = [f"# {line}" for line in header]
    body += list(names)
    path.write_text("\n".join(body) + "\n", encoding="utf-8", newline="\n")


# ---------------------------------------------------------------------------
# 候选 / 名单推导
# ---------------------------------------------------------------------------


def build_hot_names(
    stats: dict[str, dict],
    disk: dict[str, tuple[str, ...]],
    hot_n: int = DEFAULT_HOT_N,
    required: Sequence[str] = REQUIRED,
    strict_rank: bool = False,
) -> tuple[list[str], dict]:
    """候选池 = 近 N 天 skill_view 次数；取前 hot_n；不足用常驻必备补。

    默认（非 strict_rank）：常驻必备「强入」——先占位，余量按使用次数补，保持 hot_n 条。
    strict_rank=True 时退化为字面规则「只在前 hot_n 不足 hot_n 条时才补必备」。
    """
    ranked = [n for n in rank(stats) if n in disk]
    dropped_unknown = [n for n in rank(stats) if n not in disk]

    if strict_rank:
        hot = ranked[:hot_n]
    else:
        forced = [n for n in required if n in disk]
        rest = [n for n in ranked if n not in set(forced)]
        hot = forced + rest[: max(0, hot_n - len(forced))]
    if len(hot) < hot_n:
        for name in required:  # 必备补足（候选不足时）
            if len(hot) >= hot_n:
                break
            if name in disk and name not in hot:
                hot.append(name)
    hot = hot[:hot_n]

    meta = {
        "ranked": ranked,
        "dropped_unknown": dropped_unknown,
        "rank_of": {n: i for i, n in enumerate(rank(stats), 1)},
    }
    return hot, meta


def sort_for_display(names: Iterable[str], stats: dict[str, dict]) -> list[str]:
    return sorted(
        names,
        key=lambda n: (-stats.get(n, {}).get("count", 0), -stats.get(n, {}).get("last", 0.0), n),
    )


def rows_for(names: Iterable[str], stats: dict[str, dict], conclusion: str,
             required: Sequence[str] = REQUIRED) -> list[dict]:
    req = set(required)
    out = []
    for name in names:
        rec = stats.get(name, {})
        out.append(
            {
                "name": name,
                "count": rec.get("count", 0),
                "last": rec.get("last", 0.0),
                "required": name in req,
                "conclusion": conclusion,
            }
        )
    return out


# ---------------------------------------------------------------------------
# 计划
# ---------------------------------------------------------------------------


def make_plan(
    paths: Paths,
    hot_names: Sequence[str],
    disk: dict[str, tuple[str, ...]],
    cold: dict[str, tuple[str, ...]],
) -> dict:
    hot_set = set(hot_names)
    keep = [n for n in hot_names if n in disk]
    missing = [n for n in hot_names if n not in disk]
    move = [n for n in disk if n not in hot_set]
    stranded = [n for n in hot_names if n in cold]  # 在冷池、但名单要求留 → 要 restore
    conflicts = []
    for name in move:
        dst = dir_of(paths.cold_root, disk[name])
        if dst.exists():
            conflicts.append(name)
    return {
        "keep": keep,
        "move": move,
        "missing": missing,
        "stranded": stranded,
        "conflicts": conflicts,
        "already_cold": [n for n in cold if n not in hot_set],
    }


def fmt_last(ts: float) -> str:
    if not ts:
        return "-"
    return time.strftime("%Y-%m-%d", time.localtime(ts))


def print_table(rows: list[dict]) -> None:
    width = max([len("名字")] + [len(r["name"]) for r in rows]) if rows else 4
    print(f"{'#':>3}  {'名字'.ljust(width)}  {'次数':>4}  {'上次使用':<10}  {'必备':<4}  结论")
    for i, r in enumerate(rows, 1):
        flag = "是" if r["required"] else ""
        print(
            f"{i:>3}  {r['name'].ljust(width)}  {r['count']:>4}  {fmt_last(r['last']):<10}  {flag:<4}  {r['conclusion']}"
        )


def cat_summary(names: Iterable[str], index: dict[str, tuple[str, ...]]) -> list[tuple[str, int]]:
    tally: dict[str, int] = {}
    for name in names:
        cat = category_of(index[name])
        tally[cat] = tally.get(cat, 0) + 1
    return sorted(tally.items(), key=lambda kv: (-kv[1], kv[0]))


def cmd_plan(args: argparse.Namespace, paths: Paths) -> int:
    disk = scan_root(paths.hot_root)
    cold = scan_root(paths.cold_root)
    stats = usage_stats(paths.db, days=args.days)
    names = read_list(paths.hot_list)
    source = str(paths.hot_list)
    if not names:
        hot, meta = build_hot_names(stats, disk, hot_n=args.hot, strict_rank=args.strict_rank)
        names = sort_for_display(hot, stats)
        source = f"state.db 推导（{args.days} 天内 skill_view，--hot {args.hot}）"
    else:
        meta = {
            "ranked": [n for n in rank(stats) if n in disk],
            "dropped_unknown": [n for n in rank(stats) if n not in disk],
            "rank_of": {n: i for i, n in enumerate(rank(stats), 1)},
        }

    plan = make_plan(paths, names, disk, cold)
    keep_rows = rows_for(plan["keep"], stats, "留（热池）")
    move_rows = rows_for(sort_for_display(plan["move"], stats), stats, "移（冷池）")

    print(f"名单来源: {source}")
    print(f"热池根  : {paths.hot_root}")
    print(f"冷池根  : {paths.cold_root}")
    print(f"磁盘    : 热池 {len(disk)} 条 / 冷池 {len(cold)} 条 / 合计 {len(disk) + len(cold)} 条")
    print(f"计划    : 留 {len(plan['keep'])} / 移 {len(plan['move'])} / missing {len(plan['missing'])} "
          f"/ 冲突 {len(plan['conflicts'])}")
    print()
    print("== 留（热池）==")
    print_table(keep_rows)
    print()
    print("== 移（冷池，按类别汇总）==")
    for cat, n in cat_summary(plan["move"], disk):
        print(f"  {cat:<24} {n}")
    print()
    print("== 移（明细）==")
    print_table(move_rows)

    if plan["missing"]:
        print()
        print("!! missing（名单有、磁盘没有）:")
        for name in plan["missing"]:
            print(f"  - {name}")
    if plan["conflicts"]:
        print()
        print("!! 冲突（冷池目标已存在，apply 会停）:")
        for name in plan["conflicts"]:
            print(f"  - {name}")
    if plan["stranded"]:
        print()
        print("!! 在冷池但名单要求留（需 restore）:")
        for name in plan["stranded"]:
            print(f"  - {name}")
    if meta.get("dropped_unknown"):
        print()
        print("（使用记录里出现但磁盘上没有、已从候选剔除）:")
        for name in meta["dropped_unknown"]:
            print(f"  - {name}")

    if args.write_list:
        target = Path(args.write_list)
        if target.resolve() == paths.hot_list.resolve():
            print("拒绝写入 Hermes 名单（本工具默认只写草稿路径）", file=sys.stderr)
            return 2
        header = [
            "CU-09 · Hermes 技能热池名单草稿（一行一个技能名，# 为注释）",
            f"生成: {time.strftime('%Y-%m-%d %H:%M')} 来源: {source}",
            f"计划: 留 {len(plan['keep'])} / 移 {len(plan['move'])} / 合计 {len(disk) + len(cold)}",
            f"apply: python -m tools.hotpool apply    回退: python -m tools.hotpool restore",
        ]
        write_list(target, names, header=header)
        print()
        print(f"草稿已写入: {target}")

    total = len(disk) + len(cold)
    print()
    print(f"hot={len(plan['keep'])} cold={len(plan['move'])} total={total} "
          f"missing={len(plan['missing'])} conflict={len(plan['conflicts'])}")
    return 0 if not plan["conflicts"] else 1


# ---------------------------------------------------------------------------
# 移动
# ---------------------------------------------------------------------------


def _move_dir(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.rename(src, dst)
    except OSError:
        shutil.move(str(src), str(dst))


def cmd_apply(args: argparse.Namespace, paths: Paths) -> int:
    disk = scan_root(paths.hot_root)
    cold = scan_root(paths.cold_root)
    names = read_list(paths.hot_list)
    if not names:
        print(f"名单为空或不存在: {paths.hot_list}", file=sys.stderr)
        return 2
    plan = make_plan(paths, names, disk, cold)
    if plan["conflicts"]:
        print("冲突：冷池目标已存在，拒绝覆盖", file=sys.stderr)
        for name in plan["conflicts"]:
            print(f"  - {name}", file=sys.stderr)
        return 1
    if plan["missing"]:
        print("missing：名单有、磁盘没有（不静默）", file=sys.stderr)
        for name in plan["missing"]:
            print(f"  - {name}", file=sys.stderr)
    if plan["stranded"]:
        print("注意：以下技能在冷池、但名单要求留，请先 restore", file=sys.stderr)
        for name in plan["stranded"]:
            print(f"  - {name}", file=sys.stderr)
        return 1
    if not plan["move"]:
        print("幂等：没有需要移动的目录")
        return 0
    for name in plan["move"]:
        src = dir_of(paths.hot_root, disk[name])
        dst = dir_of(paths.cold_root, disk[name])
        if not (src / "SKILL.md").is_file():
            print(f"跳过（无 SKILL.md）: {name}", file=sys.stderr)
            continue
        print(f"{'[dry-run] ' if args.dry_run else ''}move {src} -> {dst}")
        if not args.dry_run:
            _move_dir(src, dst)
    print(f"{'[dry-run] ' if args.dry_run else ''}moved={len(plan['move'])}")
    return 0


def cmd_restore(args: argparse.Namespace, paths: Paths) -> int:
    cold = scan_root(paths.cold_root)
    if not cold:
        print("冷池为空，无需回退")
        return 0
    conflicts = [n for n, rel in cold.items() if dir_of(paths.hot_root, rel).exists()]
    if conflicts:
        print("冲突：热池目标已存在，拒绝覆盖", file=sys.stderr)
        for name in conflicts:
            print(f"  - {name}", file=sys.stderr)
        return 1
    moved = 0
    for name in sorted(cold):
        src = dir_of(paths.cold_root, cold[name])
        dst = dir_of(paths.hot_root, cold[name])
        print(f"{'[dry-run] ' if args.dry_run else ''}restore {src} -> {dst}")
        if not args.dry_run:
            _move_dir(src, dst)
        moved += 1
    if not args.dry_run:
        _prune_empty(paths.cold_root)
    print(f"{'[dry-run] ' if args.dry_run else ''}restored={moved}")
    return 0


def _prune_empty(root: Path) -> None:
    if not root.is_dir():
        return
    for path in sorted(root.rglob("*"), key=lambda p: -len(p.parts)):
        if path.is_dir() and not any(path.iterdir()):
            path.rmdir()
    if not any(root.iterdir()):
        root.rmdir()


# ---------------------------------------------------------------------------
# 校验
# ---------------------------------------------------------------------------


def cmd_verify(args: argparse.Namespace, paths: Paths) -> int:
    disk = scan_root(paths.hot_root)
    cold = scan_root(paths.cold_root)
    names = read_list(paths.hot_list)
    if not names:
        hot, _ = build_hot_names(usage_stats(paths.db, days=args.days), disk, hot_n=args.hot,
                                 strict_rank=args.strict_rank)
        names = sort_for_display(hot, usage_stats(paths.db, days=args.days))
        print(f"# 名单不存在，改用 state.db 推导（{len(names)} 条）", file=sys.stderr)

    if args.dry_run:
        plan = make_plan(paths, names, disk, cold)
        hot_n, cold_n = len(plan["keep"]), len(disk) + len(cold) - len(plan["keep"])
    else:
        plan = {
            "keep": [n for n in names if n in disk],
            "move": [n for n in disk if n not in set(names)],
            "missing": [n for n in names if n not in disk and n not in cold],
            "conflicts": [],
            "stranded": [],
        }
        hot_n, cold_n = len(disk), len(cold)

    total = hot_n + cold_n
    ok = total == len(disk) + len(cold) and hot_n == len(plan["keep"]) and not plan["stranded"]

    sample = []
    if args.sample:
        sample = names[: args.sample]

    print(f"# 名单 {len(names)} 条 / 磁盘热池 {len(disk)} 条 / 磁盘冷池 {len(cold)} 条")
    if args.dry_run:
        print(f"# 干跑：按「若移动」模拟，不落盘。keep={len(plan['keep'])} move={len(plan['move'])} "
              f"missing={len(plan['missing'])} conflict={len(plan['conflicts'])}")
    if sample:
        print("# 抽样：")
        for name in sample:
            where = "hot" if name in disk else ("cold" if name in cold else "MISSING")
            print(f"  {name:<40} {where}")
    print(f"hot={hot_n} cold={cold_n} total={total} ({'守恒' if ok else '不守恒'})")

    if args.check_names:
        missing = [n for n in names if n not in disk and n not in cold]
        for name in missing:
            print(f"missing: {name}", file=sys.stderr)
        print(f"missing {len(missing)}")
        return 1 if missing else 0
    return 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


# 子命令前后都能写公共参数（--hot 40 既可在 plan 前也可在 plan 后）。
_COMMON = (
    (("--home",), dict(default=None, help="Hermes 状态目录（默认自动探测，或 HERMES_HOME）")),
    (("--list",), dict(dest="hot_list", default=None, help="热池名单路径（默认 <home>/skills-hot.txt）")),
    (("--days",), dict(type=int, default=DEFAULT_DAYS, help=f"使用统计窗口天数（默认 {DEFAULT_DAYS}）")),
    (("--hot",), dict(type=int, default=DEFAULT_HOT_N, help=f"热池目标条数（默认 {DEFAULT_HOT_N}）")),
    (("--strict-rank",), dict(action="store_true", default=False,
                             help="严格按次数取前 N，必备名单只在不足 N 时补（默认必备强入）")),
)


def _add_common(p: argparse.ArgumentParser, suppress: bool) -> None:
    for flags, kw in _COMMON:
        kw = dict(kw)
        if suppress:  # 子解析器不下发默认值，避免覆盖主解析器已解析的值
            kw["default"] = argparse.SUPPRESS
        p.add_argument(*flags, **kw)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m tools.hotpool", description="Hermes 技能热池/冷池搬运工具")
    _add_common(p, suppress=False)
    sub = p.add_subparsers(dest="cmd", required=True)

    def sub_parser(name: str, help_text: str) -> argparse.ArgumentParser:
        sp = sub.add_parser(name, help=help_text, description=help_text)
        _add_common(sp, suppress=True)
        return sp

    sp = sub_parser("plan", "只读：算出留/移并打印表格，不落盘")
    sp.add_argument("--write-list", default=None, help="把推导出的名单写成草稿文件（拒绝写 Hermes 名单）")

    ap = sub_parser("apply", "按名单移动目录 hot -> cold")
    ap.add_argument("--dry-run", action="store_true")

    rp = sub_parser("restore", "反向移动 cold -> hot，冷池清空")
    rp.add_argument("--dry-run", action="store_true")

    vp = sub_parser("verify", "计数 + 抽样 + 名单校验")
    vp.add_argument("--dry-run", action="store_true", help="用「若移动」的模拟数验证守恒")
    vp.add_argument("--check-names", action="store_true", help="逐条校验名单名字在磁盘上存在")
    vp.add_argument("--sample", type=int, default=0, help="抽样打印前 N 条")
    return p


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except (AttributeError, ValueError):
            pass
    args = build_parser().parse_args(argv)
    paths = Paths(home=args.home, hot_list=args.hot_list)
    handler = {"plan": cmd_plan, "apply": cmd_apply, "restore": cmd_restore, "verify": cmd_verify}[args.cmd]
    return handler(args, paths)


if __name__ == "__main__":
    raise SystemExit(main())
