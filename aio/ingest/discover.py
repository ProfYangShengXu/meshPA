"""扫描 skill 根目录，产出「候选目录」以及扫描过程本身的事实。

和 ``ingest.skills.scan_skills`` 的区别：

* 根目录失联会记进 ``roots``，而不是静默 ``continue``；
* 同名冲突会把所有路径列出来，**不按先扫到的归属**；冲突条目不进候选；
* 每个 skill 的 ``SKILL.md`` 正文摘要（sha256）与来源路径一并返回，
  供差异报告判断正文是否变化。

这里只读文件系统，不写 catalog。
"""

from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

from core.models import KIND_SKILL, Entry
from ingest.skills import (
    TOOL_SEEDS,
    _files,
    _split_frontmatter,
    _version,
    derive_use_when,
    extract_tool_refs,
)

ROOT_ONLINE = "online"
ROOT_OFFLINE = "offline"

_DRIVE_RE = re.compile(r"^([A-Za-z]):/(.*)$")
_MNT_RE = re.compile(r"^/mnt/([A-Za-z])/(.*)$")


def canonical_root(path: str | Path) -> str:
    """把 ``C:\\Users\\...`` 与 ``/mnt/c/Users/...`` 归一成同一个比较键。

    只用于比较，不用于实际读盘；这样同一条路径在 WSL / Windows 两种写法下
    不会被误判成「路径迁移」。
    """

    text = str(path).strip().replace("\\", "/")
    m = _DRIVE_RE.match(text)
    if m:
        text = f"{m.group(1).lower()}:/{m.group(2)}"
    else:
        m = _MNT_RE.match(text)
        if m:
            text = f"{m.group(1).lower()}:/{m.group(2)}"
    text = os.path.normpath(text).replace("\\", "/")
    return text.rstrip("/").lower()


def _dedupe_roots(roots: Iterable[str | Path]) -> list[Path]:
    out: list[Path] = []
    seen: set[str] = set()
    for root in roots:
        key = canonical_root(root)
        if key in seen:
            continue
        seen.add(key)
        out.append(Path(root))
    return out


def resolve_root_for_os(root: str | Path) -> Path:
    """把发布时记录的根映射到当前 OS 真正能读的路径。

    发布快照可能是在 Windows 上生成的（``C:\\...``），也可能是在 WSL 上
    （``/mnt/c/...``）。若原样路径不存在，尝试另一平台写法；都不存在就
    保持原样，交给调用方报「根失联」。
    """

    path = Path(str(root))
    if path.exists():
        return path
    text = str(root).replace("\\", "/")
    m = _DRIVE_RE.match(text)
    if m:
        alt = Path(f"/mnt/{m.group(1).lower()}/{m.group(2)}")
        if alt.exists():
            return alt
    else:
        m = _MNT_RE.match(text)
        if m:
            alt = Path(f"{m.group(1).upper()}:/{m.group(2)}")
            if alt.exists():
                return alt
    return path


@dataclass
class Conflict:
    """同名 skill 出现在多个文件里。"""

    name: str
    skill_id: str
    paths: list[str]

    def to_dict(self) -> dict[str, object]:
        return {"name": self.name, "id": self.skill_id, "paths": list(self.paths)}


@dataclass
class DiscoveredSkill:
    entry: Entry
    source: str
    digest: str


@dataclass
class DiscoverResult:
    entries: list[Entry] = field(default_factory=list)
    sources: dict[str, str] = field(default_factory=dict)
    digests: dict[str, str] = field(default_factory=dict)
    conflicts: list[Conflict] = field(default_factory=list)
    roots: dict[str, str] = field(default_factory=dict)

    @property
    def offline_roots(self) -> list[str]:
        return [root for root, state in self.roots.items() if state == ROOT_OFFLINE]


def discover_skills(roots: Iterable[str | Path]) -> DiscoverResult:
    """扫描根目录；返回候选 skill、来源、正文摘要、冲突与根状态。"""

    result = DiscoverResult()
    # name -> [DiscoveredSkill]，先全收再判冲突，避免先扫到的赢。
    by_name: dict[str, list[DiscoveredSkill]] = {}
    known = {entry.name for entry in TOOL_SEEDS}

    for root_path in _dedupe_roots(roots):
        root_key = str(root_path)
        if not root_path.exists():
            result.roots[root_key] = ROOT_OFFLINE
            continue
        result.roots[root_key] = ROOT_ONLINE

        for path in sorted(root_path.rglob("SKILL.md")):
            rel_parts = path.relative_to(root_path).parts
            if any(part.startswith(".") for part in rel_parts):
                continue  # .archive / .git 等不进池子
            try:
                text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            meta, body = _split_frontmatter(text)
            name = str(meta.get("name") or path.parent.name).strip()
            if not name:
                continue
            skill_dir = path.parent
            rel_dir = skill_dir.relative_to(root_path).as_posix()
            entry = Entry(
                id=f"skill:{name}",
                kind=KIND_SKILL,
                name=name,
                version=_version(meta, path),
                group=rel_parts[0] if len(rel_parts) > 2 else None,
                status="promoted",
                use_when=derive_use_when(str(meta.get("description") or ""), name),
                not_for=[],
                files=_files(skill_dir),
                tools=extract_tool_refs(body, name, known),
                exec_ref={"adapter": "skill_dir", "root": str(root_path), "dir": rel_dir},
                description=str(meta.get("description") or "").strip(),
            )
            digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
            by_name.setdefault(name, []).append(
                DiscoveredSkill(entry=entry, source=str(path), digest=digest)
            )

    for name in sorted(by_name):
        found = by_name[name]
        if len(found) > 1:
            result.conflicts.append(
                Conflict(
                    name=name,
                    skill_id=f"skill:{name}",
                    paths=sorted(item.source for item in found),
                )
            )
            continue
        item = found[0]
        result.entries.append(item.entry)
        result.sources[item.entry.id] = item.source
        result.digests[item.entry.id] = item.digest

    result.entries.sort(key=lambda entry: entry.id)
    return result


@dataclass
class Candidate:
    """候选目录：15 个手工 tool 种子 + 扫描到的 skill。"""

    entries: list[Entry]
    scan: DiscoverResult


def build_candidate(roots: Iterable[str | Path], include_tools: bool = True) -> Candidate:
    scan = discover_skills(roots)
    tools = list(TOOL_SEEDS) if include_tools else []
    return Candidate(entries=tools + scan.entries, scan=scan)
