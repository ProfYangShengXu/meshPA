"""CU-31：把拉到的 reserve skill 正文转正进 data/catalog.jsonl。

规则见 ``CU-31.md`` B 段：
* 只处理 fetch_state 里 status=ok 的条目；失败条目记录 reason，不猜、不转正；
* id = ``skill:<frontmatter name or slug>``，与现有 300 条撞名跳过、不加后缀、不覆盖；
* 新条目 root 指向 ``...\\hermes\\skills-reserve``，带真实 stars 与 ``stars_source=registry``；
* 本地原有 skill 条目统一补 ``stars=100`` / ``stars_source=local``；
* 生成 ``data/reserve/promote_report_cu31.json`` 记录 ok/失败/撞名明细。
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ingest.skills import _split_frontmatter, derive_use_when, extract_tool_refs, known_tool_names

CATALOG = ROOT / "data" / "catalog.jsonl"
RESERVE_INDEX = ROOT / "data" / "reserve" / "index.jsonl"
FETCH_STATE = ROOT / "data" / "reserve" / "fetch_state_cu31.json"
REPORT = ROOT / "data" / "reserve" / "promote_report_cu31.json"
WINDOWS_RESERVE_ROOT = r"C:\Users\45140\AppData\Local\hermes\skills-reserve"
WINDOWS_RESERVE_ROOT_FS = Path("/mnt/c/Users/45140/AppData/Local/hermes/skills-reserve")
LOCAL_SKILL_STARS = 100


def _read_jsonl(path: Path) -> list[dict]:
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.write_text(
        "".join(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n" for row in rows),
        encoding="utf-8",
    )


def _reserve_root() -> Path:
    if WINDOWS_RESERVE_ROOT_FS.is_dir():
        return WINDOWS_RESERVE_ROOT_FS
    direct = Path(WINDOWS_RESERVE_ROOT)
    if direct.is_dir():
        return direct
    raise SystemExit(f"找不到 skills-reserve 目录: {WINDOWS_RESERVE_ROOT}")


def promote() -> dict:
    catalog_rows = _read_jsonl(CATALOG)
    reserve_rows = {
        (row["id"][len("skill.") :] if row["id"].startswith("skill.") else row["id"]): row
        for row in _read_jsonl(RESERVE_INDEX)
        if str(row.get("id", "")).startswith("skill.")
    }
    state = json.loads(FETCH_STATE.read_text(encoding="utf-8"))
    items = state.get("items") or {}
    reserve_root = _reserve_root()
    known = known_tool_names()

    # 本地原有 skill（含 dropped）补 stars；其余字段一条不动。
    local_updated = 0
    local_promoted_updated = 0
    for row in catalog_rows:
        if row.get("kind") != "skill":
            continue
        row["stars"] = LOCAL_SKILL_STARS
        row["stars_source"] = "local"
        local_updated += 1
        if row.get("status") == "promoted":
            local_promoted_updated += 1

    original_skill_names = {
        str(row.get("name", "")).strip()
        for row in catalog_rows
        if row.get("kind") == "skill"
    }

    promoted_rows: list[dict] = []
    promoted_ids: list[str] = []
    skipped_conflicts: list[dict] = []
    failed_records: list[dict] = []
    promoted_by_name: dict[str, str] = {}

    # 保持 reserve/index.jsonl 的原始顺序，结果确定可复现。
    for slug, reserve_row in reserve_rows.items():
        record = items.get(slug)
        if not record or record.get("status") != "ok":
            reason = (record or {}).get("reason") or "fetch_state 中无记录"
            failed_records.append(
                {
                    "slug": slug,
                    "reserve_id": reserve_row.get("id"),
                    "url": reserve_row.get("url", ""),
                    "http_status": (record or {}).get("http_status"),
                    "reason": reason,
                }
            )
            if slug in original_skill_names:
                skipped_conflicts.append(
                    {
                        "slug": slug,
                        "reserve_id": reserve_row.get("id"),
                        "name": slug,
                        "id": f"skill:{slug}",
                        "reason": f"未拉到正文（{reason}），且 slug 与现有 catalog skill 撞名，跳过（不加后缀、不覆盖）",
                        "existing_status": next(
                            (
                                row.get("status")
                                for row in catalog_rows
                                if row.get("kind") == "skill" and row.get("name") == slug
                            ),
                            "",
                        ),
                        "stars": reserve_row.get("stars"),
                    }
                )
            continue

        skill_dir = reserve_root / slug
        skill_md = skill_dir / "SKILL.md"
        raw_bytes = skill_md.read_bytes()
        text = raw_bytes.decode("utf-8")
        meta, body = _split_frontmatter(text)
        name = str(meta.get("name") or slug).strip()
        ident = f"skill:{name}"
        if name in original_skill_names:
            skipped_conflicts.append(
                {
                    "slug": slug,
                    "reserve_id": reserve_row.get("id"),
                    "name": name,
                    "id": ident,
                    "reason": "与现有 catalog skill 撞名，跳过（不加后缀、不覆盖）",
                    "existing_status": next(
                        (
                            row.get("status")
                            for row in catalog_rows
                            if row.get("kind") == "skill" and row.get("name") == name
                        ),
                        "",
                    ),
                    "stars": reserve_row.get("stars"),
                }
            )
            continue
        if name in promoted_by_name:
            skipped_conflicts.append(
                {
                    "slug": slug,
                    "reserve_id": reserve_row.get("id"),
                    "name": name,
                    "id": ident,
                    "reason": "与本次已转正条目撞名（重复 name），跳过（不加后缀、不覆盖）",
                    "conflicts_with": promoted_by_name[name],
                    "stars": reserve_row.get("stars"),
                }
            )
            continue

        description = str(meta.get("description") or "").strip()
        raw_use_when = str(meta.get("use_when") or "").strip()
        use_when = raw_use_when or derive_use_when(description, name)
        version = str(meta.get("version") or "").strip()
        if not version:
            version = "cu31:" + hashlib.sha256(raw_bytes).hexdigest()[:8]
        stars = int(reserve_row["stars"])
        stars_source = str(reserve_row.get("stars_source") or "registry")
        new_row = {
            "id": ident,
            "kind": "skill",
            "name": name,
            "version": version,
            "status": "promoted",
            "use_when": use_when,
            "not_for": [],
            "description": description,
            "files": [],
            "tools": extract_tool_refs(body, name, known),
            "exec_ref": {
                "adapter": "skill_dir",
                "root": WINDOWS_RESERVE_ROOT,
                "dir": slug,
            },
            "stars": stars,
            "stars_source": stars_source,
        }
        promoted_rows.append(new_row)
        promoted_ids.append(ident)
        promoted_by_name[name] = slug

    # 追加在原有条目后，不改动原 300 条顺序与内容（仅补 stars 字段）。
    output_rows = catalog_rows + promoted_rows
    _write_jsonl(CATALOG, output_rows)

    report = {
        "cu": "CU-31",
        "reserve_total": len(reserve_rows),
        "fetched_ok": sum(1 for item in items.values() if item.get("status") == "ok"),
        "fetch_failed": sum(1 for item in items.values() if item.get("status") != "ok"),
        "promoted_count": len(promoted_ids),
        "promoted_ids": promoted_ids,
        "skipped_conflicts": skipped_conflicts,
        "failed_fetch": failed_records,
        "local_skill_rows_updated": local_updated,
        "local_promoted_skill_rows_updated": local_promoted_updated,
        "catalog_skill_total": sum(1 for row in output_rows if row.get("kind") == "skill"),
        "catalog_skill_promoted": sum(
            1 for row in output_rows if row.get("kind") == "skill" and row.get("status") == "promoted"
        ),
        "catalog_total": len(output_rows),
    }
    REPORT.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return report


def main() -> int:
    report = promote()
    print(
        f"CU-31 转正完成：ok={report['fetched_ok']} failed={report['fetch_failed']} "
        f"promoted={report['promoted_count']} conflicts={len(report['skipped_conflicts'])} "
        f"skill_total={report['catalog_skill_total']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
