"""同源分组与去重。

v0 不做两级路由，只做两件小事：相似条目折叠、同 group 命太多时折叠成组候选。
"""

from __future__ import annotations

from typing import Any

import numpy as np

from core.models import Entry


def dedupe_ranked(
    order: list[int],
    entries: list[Entry],
    vectors: Any,
    threshold: float = 0.92,
) -> list[int]:
    """按相似度折叠重复条目；不同 kind（skill / tool）永不互相折叠。"""

    if threshold >= 1.0 or vectors is None or len(order) <= 1:
        return order
    kept: list[int] = []
    for idx in order:
        dup = False
        for prev in kept:
            if entries[idx].kind != entries[prev].kind:
                continue
            if float(np.dot(vectors[idx], vectors[prev])) > threshold:
                dup = True
                break
        if not dup:
            kept.append(idx)
    return kept


def collapse_groups(
    order: list[int],
    entries: list[Entry],
    min_size: int = 3,
    window: int | None = None,
) -> list[int | tuple[str, str, list[int]]]:
    """窗口内同一 group 命中 >= min_size 时，折叠成 1 条组候选。"""

    if min_size <= 1 or not order:
        return list(order)
    if window is None:
        window = max(6, min_size * 2)
    head = order[:window]
    tail = order[window:]
    counts: dict[str, list[int]] = {}
    for idx in head:
        group = entries[idx].group
        if entries[idx].kind == "tool" and group:
            counts.setdefault(group, []).append(idx)
    collapsed_groups = {g: idxs for g, idxs in counts.items() if len(idxs) >= min_size}
    if not collapsed_groups:
        return list(order)

    out: list[int | tuple[str, str, list[int]]] = []
    emitted: set[str] = set()
    for idx in order:
        group = entries[idx].group
        if group in collapsed_groups:
            if group in emitted:
                continue
            emitted.add(group)
            out.append(("group", group, collapsed_groups[group]))
        else:
            out.append(idx)
    return out
