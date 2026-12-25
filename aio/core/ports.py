"""稳定层端口。实现依赖这些抽象，反过来不成立。"""

from __future__ import annotations

from typing import Any, Protocol

from core.models import CallOutcome, Description, Entry, ExecutionResult, SearchResult


class CatalogSource(Protocol):
    """提供条目与变更流。v0 用静态文件实现。"""

    def entries(self) -> list[Entry]: ...

    def get(self, name_or_id: str) -> Entry | None: ...


class Retriever(Protocol):
    """只排序、不执行。"""

    def search(self, descriptions: list[Description], k: int = 3) -> SearchResult: ...

    def nearest(self, text: str, k: int = 3) -> list[Entry]: ...


class Executor(Protocol):
    """把一次调用真正送出去。"""

    def invoke(self, entry: Entry, arguments: dict[str, Any], file_path: str | None = None) -> ExecutionResult: ...


class ResultSink(Protocol):
    """只做协议层的 content 包装，不改结果本身。"""

    def wrap(self, outcome: CallOutcome) -> Any: ...


class GapLedger(Protocol):
    """记录查不到的缺口，是池子待补清单的唯一来源。"""

    def record(self, gap: str, match: str, raw: str = "") -> None: ...

    def count(self) -> int: ...
