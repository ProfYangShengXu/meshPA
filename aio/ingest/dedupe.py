"""入库去重：use_when 相似度 > 0.9 时合并或标 alias。"""

from __future__ import annotations

from dataclasses import dataclass, field
from difflib import SequenceMatcher

from core.models import Entry


@dataclass
class DedupeResult:
    kept: list[Entry] = field(default_factory=list)
    aliases: dict[str, str] = field(default_factory=dict)


def similarity(a: str, b: str) -> float:
    return SequenceMatcher(None, a or "", b or "").ratio()


def dedupe_entries(entries: list[Entry], threshold: float = 0.9) -> DedupeResult:
    """同 kind 内比较；skill 与 tool 同名不合并（call 语义不同）。"""

    result = DedupeResult()
    for entry in entries:
        merged = False
        for kept in result.kept:
            if kept.kind != entry.kind:
                continue
            if similarity(kept.use_when, entry.use_when) > threshold:
                result.aliases[entry.id] = kept.id
                if kept.is_skill and entry.files:
                    for f in entry.files:
                        if f not in kept.files:
                            kept.files.append(f)
                merged = True
                break
        if not merged:
            result.kept.append(entry)
    return result
