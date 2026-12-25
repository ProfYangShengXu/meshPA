"""CU-31：按「关键词 + 星标」重挑 8 个非 hermes 身份的 skill 列表。

打分（确定性、可复算）：
* 文本字段分开计分：``kw = name 命中词数 * 3 + use_when 命中词数 * 2
  + description 命中词数 * 1``；
* ASCII 关键词按「词首前缀」计数（前面不能紧跟 [a-z0-9]），中文按子串计数；
* ``star_term = min(5.0, log10(1 + stars))``；
* ``score = kw + star_term``，``kw == 0`` 一律不收；
* 负向词命中 name/use_when/description 任一字段即整条排除；
* 跨身份同一 skill 最多进入 2 个身份：同一 skill 在多个身份候选里时，
  按 score 从高到低占位，只保留前 2 个身份；
* 每身份按 score 降序、id 升序取前 25 条，要求至少 15 条。

输入 ``data/catalog.jsonl`` 与 ``tools/role_skill_keywords_cu31.json``；
输出 ``tools/role_skills_cu31.json``：``{role: [{"id":..., "score":...}]}``。
"""

from __future__ import annotations

import json
import math
import re
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CATALOG = ROOT / "data" / "catalog.jsonl"
KEYWORDS = ROOT / "tools" / "role_skill_keywords_cu31.json"
OUTPUT = ROOT / "tools" / "role_skills_cu31.json"
TOP_N = 25
MIN_N = 15
MAX_ROLES_PER_SKILL = 2
ROLE_ORDER = [
    "coder",
    "reviewer",
    "designer",
    "writer",
    "researcher",
    "crawler",
    "analyst",
    "ops",
]


def _count(text: str, keyword: str) -> int:
    key = keyword.lower()
    if not key:
        return 0
    if key.isascii():
        pattern = r"(?<![a-z0-9])" + re.escape(key)
        return len(re.findall(pattern, text))
    return text.count(key)


def load_keywords(path: Path = KEYWORDS) -> dict:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if "keywords" in raw and "negative_keywords" in raw:
        return {
            "keywords": raw["keywords"],
            "negative_keywords": raw["negative_keywords"],
        }
    # 兼容纯 {role: [...]} 形式：无负向词。
    return {"keywords": raw, "negative_keywords": {role: [] for role in raw}}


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


def _fields(row: dict) -> tuple[str, str, str]:
    return (
        str(row.get("name", "")).lower(),
        str(row.get("use_when", "")).lower(),
        str(row.get("description", "")).lower(),
    )


def score_skill(row: dict, positive: list[str], negative: list[str]) -> float | None:
    name_text, use_when_text, description_text = _fields(row)
    for word in negative:
        if (
            _count(name_text, word)
            or _count(use_when_text, word)
            or _count(description_text, word)
        ):
            return None
    kw = (
        3 * sum(_count(name_text, word) for word in positive)
        + 2 * sum(_count(use_when_text, word) for word in positive)
        + sum(_count(description_text, word) for word in positive)
    )
    if kw <= 0:
        return None
    stars = row.get("stars")
    stars_value = int(stars) if isinstance(stars, int) and stars >= 0 else 0
    star_term = min(5.0, math.log10(1 + stars_value))
    return kw + star_term


def select_role_skills(
    keywords: dict | None = None,
    skills: list[dict] | None = None,
) -> dict[str, list[dict]]:
    if keywords is None:
        keywords = load_keywords()
    if skills is None:
        skills = load_promoted_skills()
    if "keywords" in keywords and "negative_keywords" in keywords:
        positive_map = keywords["keywords"]
        negative_map = keywords.get("negative_keywords") or {}
    else:
        positive_map = keywords
        negative_map = {
            role: ["course", "poster", "deck", "pixel", "shader", "experiment",
                   "retrieval", "schema", "exam", "stm32", "game", "print",
                   "drawing", "email", "power", "oil-", "android-malware",
                   "statistical", "webgl"]
            for role in positive_map
        }

    roles = [role for role in ROLE_ORDER if role in positive_map]
    roles.extend(role for role in positive_map if role not in roles)

    # 先按身份算候选分数；再对同一 skill 跨身份限制最多 2 个身份（高分先占位）。
    role_scores: dict[str, dict[str, float]] = {role: {} for role in roles}
    for role in roles:
        words = positive_map.get(role) or []
        neg = negative_map.get(role) or []
        for row in skills:
            score = score_skill(row, words, neg)
            if score is not None:
                role_scores[role][str(row["id"])] = score

    skill_roles: dict[str, list[tuple[float, str]]] = defaultdict(list)
    for role in roles:
        for ident, score in role_scores[role].items():
            skill_roles[ident].append((score, role))
    allowed_roles: dict[str, set[str]] = {}
    for ident, pairs in skill_roles.items():
        pairs.sort(key=lambda item: (-item[0], roles.index(item[1])))
        allowed_roles[ident] = {role for _, role in pairs[:MAX_ROLES_PER_SKILL]}

    result: dict[str, list[dict]] = {}
    for role in roles:
        scored = [
            (score, ident)
            for ident, score in role_scores[role].items()
            if role in allowed_roles.get(ident, set())
        ]
        scored.sort(key=lambda item: (-item[0], item[1]))
        picked = [
            {"id": ident, "score": round(score, 6)}
            for score, ident in scored[:TOP_N]
        ]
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
