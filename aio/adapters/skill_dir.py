"""skill 目录适配器：call 的语义是加载，不是执行。"""

from __future__ import annotations

import re
from pathlib import Path, PurePosixPath
from typing import Any

from adapters.registry import decode_bytes
from core.models import Entry, ExecutionResult


class SkillAdapter:
    def _base(self, entry: Entry) -> Path:
        root = entry.root or str(entry.exec_ref.get("root", ""))
        rel = entry.rel or str(entry.exec_ref.get("dir", ""))
        if not root:
            raise ValueError("skill 条目缺少 root")
        # catalog 可能在 Windows 上生成、在 WSL 里运行：先把反斜杠归一成
        # POSIX 分隔符，否则 ``C:\...`` 在 Linux 上是一个含冒号的相对文件名，
        # 盘符映射永远命中不了。
        base = Path(str(root).replace("\\", "/"))
        if rel:
            base = base / rel
        if not base.exists():
            match = re.match(r"^([A-Za-z]):/(.*)$", str(base))
            if match:
                alt = Path("/mnt") / match.group(1).lower() / match.group(2)
                if alt.exists():
                    return alt
        return base

    def invoke(self, entry: Entry, arguments: dict[str, Any], file_path: str | None = None) -> ExecutionResult:
        try:
            base = self._base(entry).resolve()
        except Exception as exc:
            return ExecutionResult(False, stage="connect", stderr=f"skill 根目录无效: {exc}")

        rel = file_path
        if rel is None:
            rel = arguments.get("file_path") if isinstance(arguments, dict) else None
        if rel is None or str(rel).strip() == "":
            target = base / "SKILL.md"
        else:
            raw = str(rel).strip().replace("\\", "/")
            pure = PurePosixPath(raw)
            if pure.is_absolute() or raw.startswith("/") or (len(raw) > 1 and raw[1] == ":"):
                return ExecutionResult(False, stage="args", stderr=f"file_path 必须是 skill 目录内的相对路径: {raw}")
            if ".." in pure.parts:
                return ExecutionResult(False, stage="args", stderr=f"file_path 越界（包含 ..）: {raw}")
            target = (base / raw).resolve()

        if base != target and base not in target.parents:
            return ExecutionResult(False, stage="args", stderr=f"file_path 越界: {rel}")
        if not target.is_file():
            return ExecutionResult(False, stage="args", stderr=f"skill 文件不存在: {target}")
        try:
            text = decode_bytes(target.read_bytes())
        except OSError as exc:
            return ExecutionResult(False, stage="call", stderr=f"读取失败: {exc}")
        return ExecutionResult(True, output=text)
