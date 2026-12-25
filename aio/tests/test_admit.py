"""A28 目录准入：三档判定与「一条都不删」的回归测试。

用临时目录造假 skill 实体，覆盖真实目录里目前没有触发的 K2/K3 分支
（真目录 300 条里 quarantine 为 0，只靠真实数据测不到降级路径）。
"""

from __future__ import annotations

import json
from pathlib import Path

from core.models import Entry
from ingest.admit import DROP, KEEP, QUARANTINE, admit, dangling_count, render_markdown, trigger_text


def _skill(root: Path, name: str, body: str = "正文", description: str = "需要把长视频切成短片并配音时用") -> Entry:
    directory = root / name
    directory.mkdir(parents=True, exist_ok=True)
    # YAML 里冒号必须加引号，否则整段 frontmatter 解析失败、name 读成空串（K1 误判）
    front = f'---\nname: {name}\ndescription: "{description}"\n---\n\n{body}\n'
    (directory / "SKILL.md").write_text(front, encoding="utf-8")
    return Entry(
        id=f"skill:{name}",
        kind="skill",
        name=name,
        description=description,
        files=["SKILL.md"],
        exec_ref={"root": str(root), "dir": name},
    )


def test_trigger_text_strips_prefix() -> None:
    assert trigger_text("Use when: 需要把长视频切成短片时") == "需要把长视频切成短片时"
    assert trigger_text("用：需要把长视频切成短片时") == "需要把长视频切成短片时"
    assert trigger_text("需要把长视频切成短片时") == "需要把长视频切成短片时"


def test_three_tiers_keep_one_line_per_skill(tmp_path: Path) -> None:
    keep = _skill(tmp_path / "a", "keep-me")
    keep.tools = ["file.read"]  # 真 tool 名，K3 过
    short = _skill(tmp_path / "b", "short-trigger", description="Use when: 短")
    bad_tool = _skill(tmp_path / "c", "dangling-tool")
    bad_tool.tools = ["files.read"]  # 编造的 tool 名，K3 不过
    ghost = Entry(id="skill:ghost", kind="skill", name="ghost", description="需要把长视频切成短片并配音时用",
                  files=[], exec_ref={"root": str(tmp_path / "d"), "dir": "ghost"})
    ghost.status = "promoted"

    entries, verdicts = admit([keep, short, bad_tool, ghost], tools={"file.read"})
    by_id = {verdict.id: verdict for verdict in verdicts}

    assert by_id["skill:keep-me"].verdict == KEEP
    assert by_id["skill:short-trigger"].verdict == QUARANTINE
    assert by_id["skill:short-trigger"].failed == ["K2"]
    assert by_id["skill:dangling-tool"].verdict == QUARANTINE
    assert by_id["skill:dangling-tool"].failed == ["K3"]
    assert by_id["skill:ghost"].verdict == DROP
    assert by_id["skill:ghost"].failed == ["K1"]

    # 一条都不删：四条仍然在返回的 catalog 里，只是 status 降级 + 带理由
    assert len(entries) == 4
    status = {entry.id: entry.status for entry in entries}
    assert status == {
        "skill:keep-me": "promoted",
        "skill:short-trigger": "quarantined",
        "skill:dangling-tool": "quarantined",
        "skill:ghost": "dropped",
    }
    reasons = {entry.id: entry.status_reason for entry in entries}
    assert reasons["skill:keep-me"] == ""
    assert reasons["skill:short-trigger"].startswith("K2 ")
    assert reasons["skill:ghost"].startswith("K1 SKILL.md 不存在")

    # 降级理由随 catalog 往返不丢，且 keep 不写空字段
    assert "status_reason" not in json.loads(json.dumps(keep.to_dict()))
    assert Entry.from_dict(ghost.to_dict()).status_reason.startswith("K1 ")


def test_published_skill_missing_from_disk_is_retained_not_removed(tmp_path: Path) -> None:
    """已发布但已被归档（扫描不到）的 skill 不许静默消失，只降级为 dropped。"""

    gone = Entry(id="skill:gone", kind="skill", name="gone", description="需要把长视频切成短片并配音时用",
                 tools=["files.read", "file.read"], files=[])
    gone.exec_ref = {"root": str(tmp_path / "gone"), "dir": "gone"}
    records = [gone.to_dict()]

    entries, verdicts = admit([], published_records=records, tools={"file.read"})

    assert [entry.id for entry in entries] == ["skill:gone"]
    assert entries[0].status == "dropped"
    assert entries[0].tools == ["file.read"]  # 悬空引用被剥掉
    assert verdicts[0].failed == ["K1"]


def test_render_markdown_has_one_row_per_skill() -> None:
    verdicts = [
        {"id": "skill:a", "name": "a", "verdict": KEEP, "failed": [], "reason": "K1–K4 全过"},
    ]
    from ingest.admit import Verdict

    rows = [Verdict(**item) for item in verdicts]
    markdown = render_markdown(rows, skill_count=1, before_dangling=428, after_dangling=0, catalog="data/catalog.jsonl")
    assert markdown.count("| `skill:a` |") == 1
    assert "| dangling（重发布前） | 428 |" in markdown
    assert "| dangling（重发布后） | 0 |" in markdown


def test_dangling_count_ignores_real_tools() -> None:
    records = [
        {"kind": "tool", "name": "file.read"},
        {"kind": "skill", "id": "skill:a", "tools": ["file.read", "files.read"]},
    ]
    assert dangling_count(records) == 1
    assert dangling_count([{"kind": "skill", "id": "skill:a", "tools": []}]) == 0
