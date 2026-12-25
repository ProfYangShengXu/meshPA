# A23 · 迁移纪律：观察 → 影子计算 → 单项目试点

对应《Agent 系统架构评审与优化方案》§9「迁移与扩展条件」，以及
`工单集-架构A13A27-全覆盖.md` 的 A23。本文只覆盖**观察**与**影子计算**两行；
**单项目试点**（只切一个低风险工作区、回滚前对账在途任务）尚未实施，见文末。

| §9 原文 | 本实现的落点 |
|---|---|
| 记录当前运行版本、实际入口和代表性事件样本 | `scripts/a23_shadow_report.py` 报告第 0 节：仓库 HEAD、脏文件数、`--config` 解析出的 executor/sources、记录种类与首末样本 |
| 只读关联旧票、桥任务和回执 | `xys_superagent/adapters/observer_sqlite.py::correlate`，SQLite `mode=ro` |
| 缺关联键标为未匹配，禁止根据标题强行合并 | 关联只用 `id`/`key`/`(source_id, external_id)`/`assignment`/`ticket_id`；未匹配单独成节，标题从不参与 join |
| 影子：新状态逻辑只计算，不派发，不发通知 | `xys_superagent/core/shadow.py` 是纯函数，输入旧快照 + 账本 + `rebuild()` 结果；不 import `app.loop`，不调 executor |
| 对比旧结果 | `compare()` 逐票比对 `stage`、`pending_question`、`answer_unconfirmed`、`answered_since_report`、`cancelled` 等 |
| 能解释所有取消与待答差异 | 每个差异带 `explanation` + `evidence`（账本记录 key）；这两类中无法解释的差异使 `failed=True` |
| 失败则停用新计算并保留样本 | 退出码 2；写 `failure-sample-*.json`（含未解释差异与相关记录）；可选 `--auto-disable` 一键停用 |
| 关闭观察器不影响原流程 | 观察器是独立进程、只读句柄；Loop 不 import 观察器。开关关闭时在读账本之前退出 |

## 1. 只读约束（机械保证，不是口头约束）

`observer_sqlite.read_ledger()`：

1. 以 `file:<abs>?mode=ro` 打开，并 `PRAGMA query_only=ON`；写语句会被 SQLite 拒绝。
2. 不创建 `<db>.lock`，不占用 Loop 的单写者锁。
3. 打开前后各算一次文件 `sha256`，不一致直接报 `ObserverError`（`read_only_verified`）。
4. 只认已知表；出现未知表报错而不是猜列。

`tests/test_a23_shadow.py` 用「读后哈希不变」「连接上 CREATE TABLE 必须报错」两条测试锁住这些行为。

## 2. 关联键（未匹配的判定）

| 对象 | 关联键 | 缺失时 |
|---|---|---|
| 旧票 → 触发 | `tickets.(source_id, external_id)` + `triggers.ticket_id == tickets.id` | 该票记 `trigger` 缺失 |
| 旧票 → 桥任务 | `tickets.payload.assignment`（桥 `taskId`） | 无 assignment 不硬造 |
| 旧票 → 回执 | `records.payload.ticket_id`，或 `payload.assignment` 反查 | `bridge_receipt` 缺失 / 孤立回执 / 缺键回执 |

标题、`work_summary`、`summary`、正文都不参与匹配。控制样本里两张票刻意用同一
`work_summary`，无键回执仍不会被合并到任何一张（`test_missing_keys_are_unmatched_and_titles_never_merge`）。

## 3. 影子对比语义

* **旧结果** = `tickets` 表里最后一次落盘的票快照（正在运行的旧流程相信的状态）。
* **新逻辑** = `xys_superagent.core.rebuild.rebuild(records)` 对同一账本的重放。
* 两侧都用 `stage_of(ticket.snapshot())` 重算阶段，避免把「旧落盘 stage」直接当答案。
* 分类：`cancel` / `awaiting_answer` / `stage` / `other`。前两类是 §9 的门禁。

取消差异的解释来源（按优先级）：

1. `kind in {cancel, cancel_request, cancelled, cancellation}` 的显式记录（取消粘滞）；
2. 快照里 `cancelled` / `cancel_requested` 标记（旧账本兼容）。

待答差异的解释来源：

1. `answer_forwarding` / `answer_forward_failed`：意图已落账、回执未确认（§4.3 窗口 3）；
2. `context_message(delivered=True)`：确认送达，才允许清空 `pending_question`；
3. 旧版 `context_message` 缺 `had_question` 键：保守视为「可能含未确认回答」。

没有上述证据的取消/待答差异 = 影子失败，不能进入试点。

## 4. 一键停用

```bash
# 停用（写 <out>/shadow.switch，只写控制状态，不写业务状态）
python3 scripts/a23_shadow_report.py --out reports/a23 --disable --reason "manual"

# 确认
python3 scripts/a23_shadow_report.py --out reports/a23 --status

# 启用
python3 scripts/a23_shadow_report.py --out reports/a23 --enable
```

停用后 `--db` 运行会在读账本之前返回 0，且不产生任何报告文件；`A23_SHADOW=off`
可对单次运行覆盖。观察器进程退出不影响 Loop：两者没有共享写句柄，Loop 也不
import 观察器（`test_observer_never_imports_the_loop`）。

## 5. 失败处理

```bash
python3 scripts/a23_shadow_report.py --db <ledger> --out reports/a23 --auto-disable
```

* 门禁差异无法解释 → 退出码 2；
* 写 `reports/a23/failure-sample-<时间>.json`：未解释差异、两侧票 id、相关记录原文；
* `--auto-disable` 同时把开关置 off；
* 账本本身不可读 → 退出码 3，不产生报告。

## 6. 未做 / 边界

* 单项目试点（§9 第三行）未实施：需要「暂停派发 → 对账在途 → 保留取消与去重记录
  → 确认只有一个活跃写者」，本票只交付观察器、影子报告与停用开关。
* 影子只重放账本（`records`）与 `tickets`；MCP 事件、中台导入、GPU 适配不在本票范围。
* 观察器不判断业务对错，只回答「新旧状态差在哪、能否由显式记录解释」。
* 本机（WSL/Linux）干净 HEAD 副本的既有红测试口径与工单写的「16 条」不同，
  见交付报告的基线一节；本票不改任何旧断言。
