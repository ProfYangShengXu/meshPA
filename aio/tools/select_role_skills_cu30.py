"""CU-30：按角色关键词确定性地挑选每个身份的 skill 列表。

输入：
* ``data/catalog.jsonl``：只取 ``kind == "skill"`` 且 ``status == "promoted"``；
* ``tools/role_skill_keywords_cu30.json``：角色 -> 关键词数组（可审阅、可改）。

打分规则（确定性可复算）：
* 文本 = ``name`` + ``use_when`` + ``description``，统一转小写；
* ASCII 关键词按「词首前缀」计数（大小写不敏感）：前面不能紧跟 [a-z0-9]，
  这样 ``code`` 不会命中 ``decode``，``statistic`` 能命中 ``statistical``；
* 非 ASCII（中文）关键词按子串出现次数计数；
* 分数 = 所有关键词出现次数之和；
* 过滤掉 0 分项，按分数降序、id 升序排序，取前 25 条（必须 >=10 条）。

输出 ``tools/role_skills_cu30.json``，形如
``{role: [{"id": "skill:...", "score": 3}, ...]}``。
hermes 不在本表内：它保持 ``skill:*`` 不动。
"""

from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CATALOG = ROOT / "data" / "catalog.jsonl"
KEYWORDS = ROOT / "tools" / "role_skill_keywords_cu30.json"
OUTPUT = ROOT / "tools" / "role_skills_cu30.json"
TOP_N = 25
MIN_N = 10


def _count(text: str, keyword: str) -> int:
    key = keyword.lower()
    if key.isascii():
        pattern = r"(?<![a-z0-9])" + re.escape(key)
        return len(re.findall(pattern, text))
    return text.count(key)


def load_promoted_skills(path: Path = CATALOG) -> list[dict]:
    rows = [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    return [
        row
        for row in rows
        if row.get("kind") == "skill" and row.get("status") == "promoted"
    ]


def select_role_skills(
    keywords: dict[str, list[str]] | None = None,
    skills: list[dict] | None = None,
) -> dict[str, list[dict]]:
    if keywords is None:
        keywords = json.loads(KEYWORDS.read_text(encoding="utf-8"))
    if skills is None:
        skills = load_promoted_skills()
    result: dict[str, list[dict]] = {}
    for role, words in keywords.items():
        scored: list[tuple[int, str]] = []
        for row in skills:
            text = " ".join(
                [
                    str(row.get("name", "")),
                    str(row.get("use_when", "")),
                    str(row.get("description", "")),
                ]
            ).lower()
            score = sum(_count(text, word) for word in words)
            if score > 0:
                scored.append((score, str(row["id"])))
        scored.sort(key=lambda item: (-item[0], item[1]))
        picked = [{"id": ident, "score": score} for score, ident in scored[:TOP_N]]
        if len(picked) < MIN_N:
            raise ValueError(
                f"角色 {role!r} 只选到 {len(picked)} 条 skill（要求 >= {MIN_N}）"
            )
        result[role] = picked
    return result


def main() -> int:
    selected = select_role_skills()
    OUTPUT.write_text(
        json.dumps(selected, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    for role, items in selected.items():
        print(f"{role}: {len(items)} 条；前 5：{', '.join(item['id'] for item in items[:5])}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
