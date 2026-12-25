"""适配器路由：id / exec_ref -> 具体适配器。

这里不创建适配器实例；装配在 app/main.py 一处完成。
"""

from __future__ import annotations

import os
import sys
from typing import Any

from core.models import Entry, ExecutionResult


def expand_command(command: str) -> str:
    """把 {python} 展开成当前解释器，避免依赖 PATH 里的同名程序。"""

    if not command:
        return command
    return command.replace("{python}", sys.executable).replace("{cwd}", os.getcwd())


def decode_bytes(data: bytes) -> str:
    """按 UTF-8 解码；无法解码的字节用替代符保留，不做截断。"""

    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("utf-8", errors="replace")


class AdapterRegistry:
    def __init__(self) -> None:
        self._adapters: dict[str, Any] = {}

    def register(self, name: str, adapter: Any) -> None:
        self._adapters[name] = adapter

    def get(self, name: str) -> Any:
        return self._adapters.get(name)

    def resolve(self, entry: Entry) -> Any:
        name = str(entry.exec_ref.get("adapter", ""))
        if not name and entry.is_skill:
            name = "skill_dir"
        adapter = self._adapters.get(name)
        if adapter is None:
            raise KeyError(f"没有注册适配器: {name!r}（条目 {entry.id}）")
        return adapter

    def invoke(self, entry: Entry, arguments: dict[str, Any], file_path: str | None = None) -> ExecutionResult:
        adapter = self.resolve(entry)
        return adapter.invoke(entry, arguments, file_path=file_path)
