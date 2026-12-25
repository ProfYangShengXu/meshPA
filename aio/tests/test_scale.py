from __future__ import annotations

import statistics
import time

from core.models import Description, Entry, Sig
from search.index import HashingEncoder, HybridIndex


def _entries(n: int = 1000) -> list[Entry]:
    groups = ["pdf", "data", "media", "nlp", "web", "fs", "shell", "vcs"]
    out: list[Entry] = []
    for i in range(n):
        group = groups[i % len(groups)]
        out.append(
            Entry(
                id=f"tool:synthetic.{i}",
                kind="tool",
                name=f"synthetic.{group}.{i}",
                group=group,
                status="promoted",
                use_when=f"需要处理 {group} 类任务中的第 {i} 个操作时",
                sig=[Sig("path", "string", True), Sig("page", "int", False)],
            )
        )
    return out


def test_scale_1000_build_and_p95():
    entries = _entries(1000)
    started = time.perf_counter()
    index = HybridIndex(entries, HashingEncoder(), {"retrieval": {"token_budget": 400}})
    build_s = time.perf_counter() - started
    assert build_s < 2.0, f"索引 1000 条耗时 {build_s:.2f}s"

    queries = [
        "需要处理 pdf 类任务中的第 3 个操作时",
        "需要处理 data 类任务中的第 11 个操作时",
        "需要处理 media 类任务中的第 7 个操作时",
        "需要处理 web 类任务中的第 9 个操作时",
        "需要处理 shell 类任务中的第 5 个操作时",
    ]
    latencies: list[float] = []
    for _ in range(6):
        for q in queries:
            started = time.perf_counter()
            result = index.search([Description(use_when=q)], k=3)
            latencies.append((time.perf_counter() - started) * 1000)
            assert result.match in {"ok", "partial"}
            assert result.candidates
    p95 = statistics.quantiles(latencies, n=20)[18]
    assert p95 <= 150, f"P95 {p95:.1f}ms"
