"""调用事实账（§18.2 Invocation）。

默认与缺口事件共用同一个 SQLite 文件（``data/gaps.db``），只是多一张
``invocations`` 表——这不是新的任务账本，更不是新的控制器：网关在调用结束
时追加一行事实，宿主以后可以据此补采用情况与验收。

记录内容严格按 §18.2：``invocation_id / binding_id / 能力版本 / provider_id /
结果 / 耗时 / 费用 / 证据引用``。
"""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path
from typing import Any

from core.capability_objects import Invocation

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB = ROOT / "data" / "gaps.db"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS invocations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    invocation_id TEXT NOT NULL UNIQUE,
    created_at REAL NOT NULL DEFAULT 0,
    binding_id TEXT NOT NULL DEFAULT '',
    capability_id TEXT NOT NULL DEFAULT '',
    capability_version TEXT NOT NULL DEFAULT '',
    provider_id TEXT NOT NULL DEFAULT '',
    result TEXT NOT NULL DEFAULT '',
    duration_ms INTEGER NOT NULL DEFAULT 0,
    cost_micros INTEGER NOT NULL DEFAULT 0,
    evidence_ref TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_invocations_binding ON invocations(binding_id);
CREATE INDEX IF NOT EXISTS idx_invocations_capability ON invocations(capability_id);
"""


class InvocationLedger:
    """只追加的调用事实表；与 GapLedger 共用文件、各管各的表。"""

    def __init__(self, path: str | Path = DEFAULT_DB) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        with self._connect() as conn:
            conn.executescript(_SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path, timeout=5)

    def record(self, invocation: Invocation) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO invocations("
                "invocation_id, created_at, binding_id, capability_id, capability_version,"
                " provider_id, result, duration_ms, cost_micros, evidence_ref) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    invocation.invocation_id,
                    invocation.created_at,
                    invocation.binding_id,
                    invocation.capability_id,
                    invocation.capability_version,
                    invocation.provider_id,
                    invocation.result,
                    int(invocation.duration_ms),
                    int(invocation.cost_micros),
                    invocation.evidence_ref,
                ),
            )

    def list(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT invocation_id, created_at, binding_id, capability_id, capability_version,"
                " provider_id, result, duration_ms, cost_micros, evidence_ref"
                " FROM invocations ORDER BY id DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
        return [dict(row) for row in rows]

    def count(self) -> int:
        with self._connect() as conn:
            row = conn.execute("SELECT COUNT(*) FROM invocations").fetchone()
        return int(row[0]) if row else 0


__all__ = ["DEFAULT_DB", "InvocationLedger"]
