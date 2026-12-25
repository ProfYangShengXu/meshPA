from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EVAL = ROOT / "tests" / "eval" / "50.jsonl"


def _top3(gateway, descriptions):
    outcome = gateway.search(descriptions, k=3)
    assert outcome.failure is None, outcome.failure
    return outcome.data


def test_recall_50(gateway):
    rows = [json.loads(line) for line in EVAL.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(rows) == 50
    stats: dict[str, list[bool]] = {}
    for row in rows:
        kind = row["kind"]
        data = _top3(gateway, row["descriptions"])
        names = [c["name"] for c in data["candidates"]]
        target = [t.split(":", 1)[-1] for t in row["target"]]
        if kind == "absent":
            ok = data["match"] == "none"
        elif kind == "easy":
            ok = bool(names) and names[0] == target[0]
        elif kind == "synonym":
            ok = bool(set(target) & set(names))
        elif kind == "multi":
            ok = all(t in names for t in target)
        elif kind == "skill_vs_tool":
            ok = bool(data["candidates"]) and data["candidates"][0]["kind"] == "skill" and names[0] == target[0]
        else:
            ok = False
        stats.setdefault(kind, []).append(ok)

    easy = sum(stats["easy"]) / len(stats["easy"])
    synonym = sum(stats["synonym"]) / len(stats["synonym"])
    multi = sum(stats["multi"]) / len(stats["multi"])
    absent = sum(stats["absent"]) / len(stats["absent"])
    sk = sum(stats["skill_vs_tool"]) / len(stats["skill_vs_tool"])
    overall = sum(sum(v) for v in stats.values()) / len(rows)

    assert easy >= 0.90, easy
    assert synonym >= 0.85, synonym
    assert multi >= 0.80, multi
    assert absent >= 0.90, absent
    assert sk >= 0.80, sk
    assert overall >= 0.85, overall
