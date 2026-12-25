"""发布快照适配器：只从不可变目录读，读前重算清单摘要。

与 ``skill_dir`` 的区别只有一个：路径来自发布索引，正文与二级文件必须与
发布时记录的清单一致；不一致就报 ``version`` 阶段失败，绝不把改过的内容
当成原版本交出去。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from adapters.skill_dir import SkillAdapter
from core import digest as digests
from core.models import Entry, ExecutionResult


class SnapshotSkillAdapter(SkillAdapter):
    def _base(self, entry: Entry) -> Path:
        ref = entry.exec_ref or {}
        root = str(ref.get("root", ""))
        rel = str(ref.get("dir", ""))
        if not root:
            raise ValueError("快照条目缺少 root")
        base = Path(root)
        if rel:
            base = base / rel
        return base

    def invoke(self, entry: Entry, arguments: dict[str, Any], file_path: str | None = None) -> ExecutionResult:
        ref = entry.exec_ref or {}
        digest = str(ref.get("digest", ""))
        try:
            base = self._base(entry).resolve()
        except Exception as exc:
            return ExecutionResult(False, stage="version", stderr=f"快照目录无效: {exc}")
        manifest_path = Path(str(ref.get("manifest", "")))
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            return ExecutionResult(
                False,
                stage="version",
                stderr=f"缺少发布清单 {manifest_path}: {exc}",
            )
        problems = digests.verify_manifest(base, manifest)
        if problems:
            head = ", ".join(f"{item['path']}:{item['problem']}" for item in problems[:5])
            return ExecutionResult(
                False,
                stage="version",
                stderr=f"快照 {digest} 与清单不一致（{head}）",
            )
        return super().invoke(entry, arguments, file_path=file_path)
