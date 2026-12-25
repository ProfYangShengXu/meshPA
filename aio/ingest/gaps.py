"""缺口回流台账：搜索未命中之外，再记「选错 / 调用失败 / 验收失败」三类事件。

评审 §5.2「缺口回流」要求按 ``query_id`` 关联事件，并区分
无能力 / 描述不匹配 / 服务离线 / 参数错误 / 产物不合格。

旧表 ``gaps`` 保留（历史数据与现有 ``count()`` 语义不变）；
新表 ``gap_events`` 记录结构化事件。测试流量用 ``traffic='test'``
或单独的临时库，避免污染真实缺口统计。
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import threading
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB = ROOT / "data" / "gaps.db"

# 事件：搜索未命中 / 选错 / 调用失败 / 验收失败
EVENTS = ("search_miss", "wrong_selection", "call_failed", "acceptance_failed")
# 归因：无能力 / 描述不匹配 / 服务离线 / 参数错误 / 产物不合格 / 未知
CATEGORIES = (
    "no_capability",
    "description_mismatch",
    "service_offline",
    "bad_args",
    "bad_artifact",
    "unknown",
)
TRAFFIC = ("real", "test")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS gaps (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    match TEXT NOT NULL,
    gap TEXT NOT NULL,
    raw TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS gap_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    query_id TEXT NOT NULL DEFAULT '',
    event TEXT NOT NULL,
    category TEXT NOT NULL,
    entry_id TEXT NOT NULL DEFAULT '',
    stage TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT '',
    raw TEXT NOT NULL DEFAULT '',
    traffic TEXT NOT NULL DEFAULT 'real'
);
CREATE INDEX IF NOT EXISTS idx_gap_events_event ON gap_events(event);
CREATE INDEX IF NOT EXISTS idx_gap_events_query ON gap_events(query_id);
"""


class GapLedger:
    """SQLite 缺口台账；只有这里写 gaps.db。"""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        with self._connect() as conn:
            conn.executescript(_SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path, timeout=5)

    # -- 旧接口（保持 count() 语义，test_gap_nonempty 仍成立） ---------------

    def record(self, gap: str, match: str, raw: str = "") -> None:
        with self._lock, self._connect() as conn:
            conn.execute("INSERT INTO gaps(match, gap, raw) VALUES (?, ?, ?)", (match, gap, raw))

    def count(self) -> int:
        with self._connect() as conn:
            row = conn.execute("SELECT COUNT(*) FROM gaps").fetchone()
        return int(row[0]) if row else 0

    # -- 结构化事件 -------------------------------------------------------

    def record_event(
        self,
        event: str,
        category: str,
        *,
        query_id: str = "",
        entry_id: str = "",
        stage: str = "",
        detail: str = "",
        raw: str = "",
        traffic: str = "real",
    ) -> int:
        if event not in EVENTS:
            raise ValueError(f"非法 event: {event!r}（可选 {EVENTS}）")
        if category not in CATEGORIES:
            raise ValueError(f"非法 category: {category!r}（可选 {CATEGORIES}）")
        if traffic not in TRAFFIC:
            raise ValueError(f"非法 traffic: {traffic!r}（可选 {TRAFFIC}）")
        with self._lock, self._connect() as conn:
            cursor = conn.execute(
                "INSERT INTO gap_events(query_id, event, category, entry_id, stage, detail, raw, traffic)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (query_id, event, category, entry_id, stage, detail, raw, traffic),
            )
            return int(cursor.lastrowid or 0)

    def count_events(self, event: str | None = None, traffic: str | None = None) -> int:
        query = "SELECT COUNT(*) FROM gap_events"
        clauses: list[str] = []
        params: list[Any] = []
        if event is not None:
            clauses.append("event = ?")
            params.append(event)
        if traffic is not None:
            clauses.append("traffic = ?")
            params.append(traffic)
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        with self._connect() as conn:
            row = conn.execute(query, params).fetchone()
        return int(row[0]) if row else 0

    def stats(self) -> dict[str, Any]:
        with self._connect() as conn:
            by_event = dict(
                conn.execute("SELECT event, COUNT(*) FROM gap_events GROUP BY event ORDER BY event").fetchall()
            )
            by_category = dict(
                conn.execute(
                    "SELECT category, COUNT(*) FROM gap_events GROUP BY category ORDER BY category"
                ).fetchall()
            )
            by_traffic = dict(
                conn.execute(
                    "SELECT traffic, COUNT(*) FROM gap_events GROUP BY traffic ORDER BY traffic"
                ).fetchall()
            )
            legacy = int(conn.execute("SELECT COUNT(*) FROM gaps").fetchone()[0])
        return {
            "legacy_gaps": legacy,
            "events_total": sum(by_event.values()),
            "by_event": by_event,
            "by_category": by_category,
            "by_traffic": by_traffic,
        }

    def list_events(self, event: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        query = (
            "SELECT id, created_at, query_id, event, category, entry_id, stage, detail, traffic"
            " FROM gap_events"
        )
        params: list[Any] = []
        if event is not None:
            query += " WHERE event = ?"
            params.append(event)
        query += " ORDER BY id DESC LIMIT ?"
        params.append(int(limit))
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(query, params).fetchall()
        return [dict(row) for row in rows]


def classify_call_failure(failure: Any) -> tuple[str, str]:
    """把一次 call 失败映射成 (event, category)。

    * ``INVALID_ARGS`` → 参数错误；
    * ``EXEC_FAILED`` 的 connect/timeout 阶段 → 服务离线；
    * 其余执行失败 → 产物不合格（工具返回错误 / 无有效产物）。
    * 调用前就因 unavailable 被拒 → 服务离线。
    """

    code = getattr(failure, "code", "")
    detail = getattr(failure, "detail", {}) or {}
    if code == "INVALID_ARGS":
        return "call_failed", "bad_args"
    if code in {"NOT_AVAILABLE", "SERVICE_UNAVAILABLE"}:
        return "call_failed", "service_offline"
    if code == "EXEC_FAILED":
        stage = str(detail.get("stage", "call"))
        if stage in {"connect", "timeout"}:
            return "call_failed", "service_offline"
        return "call_failed", "bad_artifact"
    return "call_failed", "unknown"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="缺口事件台账（选错 / 调用失败 / 验收失败）")
    parser.add_argument("--db", default=str(DEFAULT_DB))
    sub = parser.add_subparsers(dest="command", required=True)

    record = sub.add_parser("record", help="写一条事件")
    record.add_argument("--event", required=True, choices=EVENTS)
    record.add_argument("--category", required=True, choices=CATEGORIES)
    record.add_argument("--query-id", default="")
    record.add_argument("--entry", dest="entry_id", default="")
    record.add_argument("--stage", default="")
    record.add_argument("--detail", default="")
    record.add_argument("--raw", default="")
    record.add_argument("--traffic", default="real", choices=TRAFFIC)

    stats = sub.add_parser("stats", help="按事件/归因/流量统计")
    sub.add_parser("list", help="列出最近事件").add_argument("--event", default=None, choices=EVENTS)

    args = parser.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    ledger = GapLedger(args.db)
    if args.command == "record":
        ident = ledger.record_event(
            args.event,
            args.category,
            query_id=args.query_id,
            entry_id=args.entry_id,
            stage=args.stage,
            detail=args.detail,
            raw=args.raw,
            traffic=args.traffic,
        )
        print(f"recorded gap_event #{ident}")
        return 0
    if args.command == "stats":
        print(json.dumps(ledger.stats(), ensure_ascii=False, indent=2))
        return 0
    print(json.dumps(ledger.list_events(args.event), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
