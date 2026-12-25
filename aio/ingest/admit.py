"""目录准入：K1–K4 逐条机器判定，三档 keep / quarantine / drop。

判据（都不许用「感觉重要」）：

* **K1 有真实体**：SKILL.md 存在且非空；frontmatter 的 ``name`` == 目录名。
* **K2 有触发词**：description 非空，且去掉开头的 ``Use when`` / ``用`` 之后 ≥ 12 字。
* **K3 引用可解析**：``tools`` ⊆ catalog 真 tool 名；``files`` 每个路径在 skill 目录内真实存在。
* **K4 id 唯一**：直接复用 ``ingest.check_ids.duplicate_catalog_ids``（同一断言，不另写）。

三档：

* ``keep``（status 保持 promoted）四条全过；
* ``quarantine``（status=quarantined）K2/K3/K4 不过，条目保留在 catalog 并写 ``status_reason``；
* ``drop``（status=dropped）只给 K1 不过的条目，同样**不删除**，只降级并写理由
  （红线「不删任何 skill 条目」，且 D2 要求清单行数 == catalog skill 数）。

本模块只读文件系统与 catalog，不改正文、不写 catalog；真正落盘走
``python -m ingest.switch --admit --apply``（仓库既有发布入口）。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from core.models import KIND_SKILL, Entry
from ingest.check_ids import CheckInputError, duplicate_catalog_ids, load_catalog_records
from ingest.skills import _split_frontmatter, known_tool_names

KEEP = "keep"
QUARANTINE = "quarantine"
DROP = "drop"
STATUS_OF = {KEEP: "promoted", QUARANTINE: "quarantined", DROP: "dropped"}
TRIGGER_MIN = 12

_USE_WHEN_PREFIX = re.compile(r"(?i)^use\s+when\b[\s:：,\-]*")
_LEADING_PUNCT = "：:，,、。.;； \t"


def trigger_text(description: str) -> str:
    """去掉开头的 ``Use when`` / ``用``；剩下的字数算触发词密度。"""

    text = (description or "").strip().replace("\n", " ")
    match = _USE_WHEN_PREFIX.match(text)
    if match:
        return text[match.end():].strip()
    if text.startswith("用"):
        return text[1:].lstrip(_LEADING_PUNCT).strip()
    return text


def skill_dir(entry: Entry) -> Path:
    ref = entry.exec_ref or {}
    return Path(str(ref.get("root") or "")) / str(ref.get("dir") or Path(entry.name))


def real_tools() -> set[str]:
    """catalog 里真存在的 tool 名：就取 TOOL_SEEDS，不另立常量。"""

    return known_tool_names()


@dataclass
class Verdict:
    """一条 skill 的准入判定；``reason`` 是写进 catalog 的 ``status_reason``。"""

    id: str
    name: str
    verdict: str
    failed: list[str] = field(default_factory=list)
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "verdict": self.verdict,
            "status": STATUS_OF[self.verdict],
            "failed": list(self.failed),
            "reason": self.reason,
        }


def _k1(entry: Entry) -> tuple[str, str]:
    """返回 (失败理由, 通过事实)；失败理由为空表示通过。"""

    skill_md = skill_dir(entry) / "SKILL.md"
    if not skill_md.is_file():
        return f"SKILL.md 不存在（{skill_md}）", ""
    try:
        text = skill_md.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return f"SKILL.md 读不出来（{type(exc).__name__}）", ""
    if not text.strip():
        return "SKILL.md 为空", ""
    meta, _ = _split_frontmatter(text)
    name = str(meta.get("name") or "").strip()
    dirname = skill_md.parent.name
    if name != dirname:
        return f"frontmatter name={name!r} != 目录名 {dirname!r}", ""
    return "", f"name={name} 与目录一致"


def _k2(entry: Entry) -> tuple[str, str]:
    text = trigger_text(entry.description)
    if not entry.description.strip():
        return "description 为空", ""
    if len(text) < TRIGGER_MIN:
        return f"触发词 {len(text)} 字 < {TRIGGER_MIN}", ""
    return "", f"触发词 {len(text)} 字 ≥ {TRIGGER_MIN}"


def _k3(entry: Entry, tools: set[str]) -> tuple[str, str]:
    problems: list[str] = []
    dangling = [name for name in entry.tools if name not in tools]
    if dangling:
        problems.append(f"tools 不在 catalog：{dangling[:3]}")
    base = skill_dir(entry)
    missing = [path for path in entry.files if not (base / path).is_file()]
    if missing:
        problems.append(f"files 缺失：{missing[:3]}")
    if problems:
        return "；".join(problems), ""
    return "", f"tools {len(entry.tools)} 个全命中、files {len(entry.files)} 个存在"


def _k4(entry: Entry, duplicates: set[str]) -> tuple[str, str]:
    if entry.id in duplicates:
        return f"catalog 里 id 重复 {entry.id}", ""
    return "", "id 唯一"


def evaluate(entry: Entry, tools: set[str], duplicates: set[str]) -> Verdict:
    """逐条判定：K1 不过 → drop；K2/K3/K4 不过 → quarantine；全过 → keep。"""

    checks = (
        ("K1", _k1(entry)),
        ("K2", _k2(entry)),
        ("K3", _k3(entry, tools)),
        ("K4", _k4(entry, duplicates)),
    )
    failed = [(code, why) for code, (why, _) in checks if why]
    facts = [ok for _, (why, ok) in checks if not why and ok]
    verdict = DROP if any(code == "K1" for code, _ in failed) else (QUARANTINE if failed else KEEP)
    if failed:
        reason = "；".join(f"{code} {why}" for code, why in failed)
    else:
        reason = "K1–K4 全过：" + "；".join(facts)
    return Verdict(id=entry.id, name=entry.name, verdict=verdict, failed=[c for c, _ in failed], reason=reason)


def admit(
    entries: Iterable[Entry],
    published_records: Iterable[dict[str, Any]] | None = None,
    tools: set[str] | None = None,
) -> tuple[list[Entry], list[Verdict]]:
    """对候选条目跑准入，并把「已发布但已不在扫描根里」的 skill 原样保留（降级 drop）。

    保留这一步是红线「不删任何 skill 条目」的落点：归档到 ``.archive`` 的 skill
    不再被扫描到，但已发布 id 也不许静默消失，所以补回 catalog 并降级。
    """

    tool_names = real_tools() if tools is None else {str(name) for name in tools}
    candidates = list(entries)
    known = {entry.id for entry in candidates}
    for record in published_records or []:
        ident = str(record.get("id", ""))
        if record.get("kind") != KIND_SKILL or ident in known:
            continue
        retained = Entry.from_dict(record)
        retained.tools = [name for name in retained.tools if name in tool_names]
        candidates.append(retained)
        known.add(ident)

    duplicates = set(duplicate_catalog_ids(entry.id for entry in candidates))
    verdicts: list[Verdict] = []
    for entry in candidates:
        if not entry.is_skill:
            continue
        verdict = evaluate(entry, tool_names, duplicates)
        entry.status = STATUS_OF[verdict.verdict]
        entry.status_reason = verdict.reason if verdict.verdict != KEEP else ""
        verdicts.append(verdict)

    ordered = [entry for entry in candidates if not entry.is_skill] + sorted(
        (entry for entry in candidates if entry.is_skill), key=lambda item: item.id
    )
    return ordered, sorted(verdicts, key=lambda item: item.id)


def dangling_count(records: Iterable[dict[str, Any]]) -> int:
    """skill.tools 里指向 catalog 不存在 tool 的引用条数。"""

    rows = list(records)
    tool_names = {str(row.get("name", "")) for row in rows if row.get("kind") == "tool"}
    refs = [
        name
        for row in rows
        if row.get("kind") == KIND_SKILL
        for name in (row.get("tools") or [])
    ]
    return sum(1 for name in refs if name not in tool_names)


def _counts(verdicts: Iterable[Verdict]) -> dict[str, int]:
    counts = {KEEP: 0, QUARANTINE: 0, DROP: 0}
    for verdict in verdicts:
        counts[verdict.verdict] += 1
    return counts


def render_markdown(
    verdicts: list[Verdict],
    *,
    skill_count: int,
    before_dangling: int,
    after_dangling: int,
    catalog: str,
) -> str:
    """每条一行：id | 判定 | 不过的 K | 一句理由；另附汇总。"""

    counts = _counts(verdicts)
    lines = [
        "# A28 · 目录准入清单",
        "",
        f"> 生成入口：`python -m ingest.admit --catalog {catalog}`（只读判定，落盘走 `python -m ingest.switch --admit --apply`）",
        ">",
        "> 判据：K1 有真实体（SKILL.md 存在且非空，frontmatter name == 目录名）；"
        "K2 有触发词（去掉开头 Use when/用 后 ≥ 12 字）；"
        "K3 引用可解析（tools ⊆ catalog 真 tool 名，files 逐个存在）；"
        "K4 id 唯一（与 `ingest/check_ids.py` 同一断言）。",
        ">",
        "> 三档：keep = 四条全过；quarantine = K2/K3/K4 不过，条目保留、status 降级为 quarantined；"
        "drop = 只给 K1 不过的，条目保留、status 降级为 dropped（不删除任何条目）。",
        "",
        "## 汇总",
        "",
        "| 项 | 数值 |",
        "| --- | --- |",
        f"| catalog 里 skill 条数 | {skill_count} |",
        f"| keep | {counts[KEEP]} |",
        f"| quarantine | {counts[QUARANTINE]} |",
        f"| drop | {counts[DROP]} |",
        f"| 清单行数（keep+quarantine+drop） | {sum(counts.values())} |",
        f"| dangling（重发布前） | {before_dangling} |",
        f"| dangling（重发布后） | {after_dangling} |",
        "",
        "## 逐条判定",
        "",
        "| id | 判定 | 不过的 K | 理由 |",
        "| --- | --- | --- | --- |",
    ]
    for verdict in verdicts:
        failed = "、".join(verdict.failed) if verdict.failed else "—"
        lines.append(f"| `{verdict.id}` | {verdict.verdict} | {failed} | {verdict.reason} |")
    lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="目录准入：K1–K4 逐条判定 + 生成 A28 清单（只读）")
    parser.add_argument("--catalog", default=str(Path(__file__).resolve().parent.parent / "data" / "catalog.jsonl"))
    parser.add_argument("--previous", default="", help="重发布前的 catalog 快照；用于报告 dangling 前后值")
    parser.add_argument("--out", default="", help="把 Markdown 清单写到该路径（默认只打印 JSON）")
    args = parser.parse_args(argv)

    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")

    try:
        records = load_catalog_records(args.catalog)
        previous = load_catalog_records(args.previous) if args.previous else []
    except CheckInputError as exc:
        print(f"admit: {exc}", file=sys.stderr)
        return 2

    entries = [Entry.from_dict(record) for record in records]
    _, verdicts = admit(entries)
    counts = _counts(verdicts)
    skill_count = sum(1 for record in records if record.get("kind") == KIND_SKILL)
    summary = {
        "catalog": args.catalog,
        "skills": skill_count,
        "keep": counts[KEEP],
        "quarantine": counts[QUARANTINE],
        "drop": counts[DROP],
        "verdicts": len(verdicts),
        "dangling_before": dangling_count(previous),
        "dangling_after": dangling_count(records),
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    if args.out:
        markdown = render_markdown(
            verdicts,
            skill_count=skill_count,
            before_dangling=summary["dangling_before"],
            after_dangling=summary["dangling_after"],
            catalog=args.catalog,
        )
        Path(args.out).write_text(markdown, encoding="utf-8")
        print(f"wrote {len(verdicts)} rows -> {args.out}", file=sys.stderr)
    return 0 if skill_count == len(verdicts) else 1


if __name__ == "__main__":
    raise SystemExit(main())
