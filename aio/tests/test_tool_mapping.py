"""CU-01 D2：映射干净——skill 引用的 tool 必须是 catalog 真有的 tool。

四条门：
a) 正文只有 np.asarray / np.convolve 这类代码 token 时，抽出来必须是空列表；
b) 真实 SKILL.md（screenshot-to-notes）扫出的 tools 是 TOOL_SEEDS 名字的子集；
c) 全库 catalog 收录的 skill 条目逐个扫（当前热冷两个 root 共 300 条），0 例外；
d) Candidate 回包里不再出现 "见 search" 占位签名。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from core.models import Candidate, register_tool_sig, Sig
from ingest.skills import TOOL_SEEDS, _split_frontmatter, extract_tool_refs, known_tool_names, scan_skills

ROOT = Path(__file__).resolve().parent.parent
CATALOG = ROOT / "data" / "catalog.jsonl"


NAMES = known_tool_names()


def _catalog_skills() -> list[dict]:
    rows = [json.loads(line) for line in CATALOG.read_text(encoding="utf-8").splitlines() if line.strip()]
    return [row for row in rows if row["kind"] == "skill"]


def test_code_tokens_are_not_tools() -> None:
    body = "先 import numpy as np 再 np.asarray(rows)，最后 np.convolve(x, y) 与 github.com/x、python.exe"
    assert extract_tool_refs(body, "whatever") == []
    # 同一段正文里出现真 tool 名时，只保留真 tool 名
    assert extract_tool_refs(body + " 然后 shell.run 收尾", "whatever") == ["shell.run"]


def _skill_md(name: str) -> Path:
    """按 catalog 记录定位 SKILL.md，不写死本机路径。"""
    for row in _catalog_skills():
        if row["name"] == name:
            return Path(row["exec_ref"]["root"]) / row["exec_ref"]["dir"] / "SKILL.md"
    raise AssertionError(f"catalog 里没有 {name}")


def test_real_skill_md_refs_are_catalog_tools() -> None:
    path = _skill_md("screenshot-to-notes")
    _, body = _split_frontmatter(path.read_text(encoding="utf-8"))
    refs = extract_tool_refs(body, path.parent.name)
    assert set(refs) <= NAMES, refs
    assert refs == []


def _catalog_roots(skills: list[dict]) -> list[Path]:
    """catalog 里出现过的全部 skills 根（热池 + 冷池，当前两个）。

    不能只取第一条：热冷分池后条目分散在多个 root 下，取 `skills[0]`
    只能看见其中一个池子。
    """
    return sorted({Path(row["exec_ref"]["root"]) for row in skills}, key=str)


def _find_skill_md(row: dict, roots: list[Path]) -> Path | None:
    """在 root 集合内找该条目：先按自己记录的 root/dir，再退到集合内同 dir。"""
    own = Path(row["exec_ref"]["root"])
    dir_ = row["exec_ref"]["dir"]
    ordered = [own] + [root for root in roots if root != own]
    for root in ordered:
        path = root / dir_ / "SKILL.md"
        if path.is_file():
            return path
    return None


def test_every_catalog_skill_md_maps_cleanly() -> None:
    skills = _catalog_skills()
    assert len(skills) >= 280, len(skills)  # 只防目录塌陷，不锁死条目数
    roots = _catalog_roots(skills)
    assert len(roots) >= 2, roots  # 热冷分池：catalog 至少两个根，取第一条的写法会漏

    scanned = 0
    dirty: list[tuple[str, list[str]]] = []
    missing: list[tuple[str, list[str]]] = []
    archived_missing: list[tuple[str, str]] = []
    for row in skills:
        if row.get("status") == "dropped":
            # 已归档条目单独判：文件必须在自己的根下 .archive/<name>/SKILL.md，
            # 不与活跃条目混判，也不当成"目录里找不到"来跳过。
            archived = Path(row["exec_ref"]["root"]) / ".archive" / row["name"] / "SKILL.md"
            if not archived.is_file():
                archived_missing.append((row["name"], str(archived)))
                continue
            path = archived
        else:
            found = _find_skill_md(row, roots)
            if found is None:
                missing.append((row["name"], [str(root) for root in roots]))
                continue
            path = found
        scanned += 1
        _, body = _split_frontmatter(path.read_text(encoding="utf-8"))
        refs = extract_tool_refs(body, row["name"], NAMES)
        if not set(refs) <= NAMES:
            dirty.append((row["name"], refs))

    # 硬断言：找不到就是红，不 skip；报错要能直接看出 name + 期望的 root 集合。
    assert missing == [], f"{len(missing)} 条在 root 集合内找不到 SKILL.md（name, roots）: {missing}"
    assert archived_missing == [], f"dropped 条目缺 .archive 文件（name, path）: {archived_missing}"
    assert scanned == len(skills), (scanned, len(skills))
    assert dirty == [], dirty


def test_live_scan_skills_output_is_clean() -> None:
    roots = _catalog_roots(_catalog_skills())
    entries = scan_skills([str(root) for root in roots])
    assert entries
    assert [entry.name for entry in entries if not set(entry.tools) <= NAMES] == []


def test_candidate_drops_unknown_tool_and_never_says_search() -> None:
    unknown = Candidate(id="skill:x", kind="skill", name="x", use_when="需要测试时", tools=["np.asarray"])
    payload = unknown.to_dict()
    assert "tools" not in payload
    assert "见 search" not in json.dumps(payload, ensure_ascii=False)

    register_tool_sig("cu01.known", [Sig(p="path", t="string", req=True)])
    known = Candidate(id="skill:y", kind="skill", name="y", use_when="需要测试时", tools=["cu01.known", "np.convolve"])
    payload = known.to_dict()
    assert [item["name"] for item in payload["tools"]] == ["cu01.known"]
    assert payload["tools"][0]["sig"] == "path:string"
    assert "见 search" not in json.dumps(payload, ensure_ascii=False)


def test_whole_repo_has_no_placeholder_signature() -> None:
    hits: list[str] = []
    for package in ("core", "app", "search", "adapters", "ingest", "server", "servers"):
        for path in sorted((ROOT / package).glob("*.py")):
            if "见 search" in path.read_text(encoding="utf-8", errors="replace"):
                hits.append(str(path.relative_to(ROOT)))
    assert hits == [], hits


def test_tool_seed_names_are_unique() -> None:
    names = [entry.name for entry in TOOL_SEEDS]
    assert len(names) == len(set(names)), "TOOL_SEEDS 有重名，交集兜底会失真"
