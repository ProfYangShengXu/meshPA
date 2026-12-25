# 身份映射表（§4.1 身份与幂等）

一句话：把 `ticket / attempt / taskId / run / block+commit / asset / 事件键 /
question / answer` 这八类身份放进**一张独立映射表**，任一 ID 一跳查到全部；
缺关联键时标「未匹配」，绝不按标题合并。

本层**只读**各系统现有库（superagent ledger、contactor `tasks.db`、GPU
`jobs`），不迁移历史、不改它们的写入格式。映射结果落在自己的
`identity_map` SQLite 文件里，可随时从源重建。

## Schema

```sql
-- 1) 一条观察到的关联：八类身份全部可空，只写这条记录真正证明的键。
CREATE TABLE identity_link (
    link_id          INTEGER PRIMARY KEY AUTOINCREMENT,
    source_system    TEXT NOT NULL,   -- ledger | contactor | gpu
    relation         TEXT NOT NULL,   -- ticket | task | task_artifact | gpu_job | gpu_input | gpu_output
    ticket_id        TEXT,
    attempt_id       TEXT,            -- §4.1 的 ticket.id:rN / dispatch_key
    task_id          TEXT,            -- contactor taskId
    bridge_id        TEXT NOT NULL DEFAULT '',  -- 哪个桥实例发出的 taskId
    run_id           TEXT,
    block_id         TEXT,            -- 与 commit_id 必须同时存在
    commit_id        TEXT,
    asset_id         TEXT,            -- 实际字节的 SHA-256
    source_id        TEXT,            -- 入口事件键 source_id + external_id
    external_id      TEXT,
    question_id      TEXT,
    answer_id        TEXT,
    executor_handle  TEXT NOT NULL DEFAULT '',  -- 执行器返回的句柄（taskId 之外的不冒充 taskId）
    dispatched_by    TEXT NOT NULL DEFAULT '',  -- 谁派的
    scope            TEXT NOT NULL DEFAULT '',  -- 什么范围（workspace / context）
    observed_at      REAL,                      -- 什么时候
    acceptance       TEXT,                      -- JSON：阶段/报告/桥状态
    raw_ref          TEXT NOT NULL,             -- 源记录的去重键
    match            TEXT NOT NULL CHECK (match IN ('matched','unmatched')),
    unmatched_reason TEXT NOT NULL DEFAULT '',
    cluster_id       INTEGER
);
CREATE UNIQUE INDEX ux_identity_link_raw ON identity_link (source_system, raw_ref);
CREATE INDEX ix_identity_link_ticket  ON identity_link (ticket_id);
CREATE INDEX ix_identity_link_attempt ON identity_link (attempt_id);
CREATE INDEX ix_identity_link_task    ON identity_link (task_id);
CREATE INDEX ix_identity_link_run     ON identity_link (run_id);
CREATE INDEX ix_identity_link_block   ON identity_link (block_id, commit_id);
CREATE INDEX ix_identity_link_asset   ON identity_link (asset_id);
CREATE INDEX ix_identity_link_event   ON identity_link (source_id, external_id);

-- 2) 连通分量：一组被显式 ID 连起来的身份。
CREATE TABLE identity_cluster (
    cluster_id    INTEGER PRIMARY KEY,
    members       TEXT NOT NULL,   -- JSON: kind -> [value]
    acceptance    TEXT NOT NULL,   -- JSON: 每个来源的验收证据（不合并、不覆盖）
    dispatched_by TEXT NOT NULL,
    scope         TEXT NOT NULL,
    first_seen    REAL,
    unmatched     TEXT NOT NULL,   -- JSON: kind -> 「未匹配（原因）」
    sort_key      TEXT NOT NULL
);

-- 3) 一跳反查的核心：一个身份只属于一个簇。
CREATE TABLE identity_cluster_member (
    cluster_id INTEGER NOT NULL,
    kind       TEXT NOT NULL,
    value      TEXT NOT NULL,
    PRIMARY KEY (kind, value)
);
```

任一 ID 的查询只需：

```sql
SELECT cluster_id FROM identity_cluster_member WHERE kind=? AND value=?;
```

再按主键取 `identity_cluster`，即得到其余全部身份、产物清单与验收证据。

## 三条规则

1. **只按精确 ID 建边。** `ticket_id`、`attempt_id`（`ticket.id:rN`）、`taskId`、
   `run_id`、`block_id+commit`、`asset_id`（实际字节 SHA-256）任一相等才连边。
   `work_summary` / 标题只是元数据，永远不是连接键。
2. **taskId 按「桥实例 + taskId」联合定位。**（原文 §4.1 第 104 行）同一个
   16 位 taskId 出现在两个桥实例时是两个任务：映射拒绝合并，两簇分别以
   `bridge_id::taskId` 可查；裸 taskId 查询返回「未匹配」并提示需要桥实例。
3. **缺键不猜。** `originMessageId` 不是 `ticket_id:rN`（例如
   `wave-all-A17-…`）、只有 `block_id` 没有 `commit`、`rounds=0` 没有
   attempt，都记为 `match='unmatched'` 并写入原因；对应身份在
   `unmatched` 里显示「未匹配（原因）」。
4. **验收证据按来源并列。** ledger 的 `stage`/`last_report` 与 contactor 的
   `state` 各存一条，不互相覆盖。

## 复现

```python
from xys_superagent.adapters.identity_map_sqlite import IdentityMapStore

store = IdentityMapStore("identity_map.db")
store.ingest_ledger("snapshot/superagent.db")     # 只读
store.ingest_contactor("snapshot/tasks.db", bridge_id="contactor-local")  # 只读
store.ingest_gpu("snapshot/jobs.sqlite")           # 只读
store.rebuild()

store.resolve("task", "91cccef253904d5d")
store.resolve("asset", "<sha256>")
```

> 活库若处于 WAL 模式，先复制 `.db` + `-wal` + `-shm` 到快照目录再传入；
> 映射层不会写源库。
