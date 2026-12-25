# Thread 视图、恢复与单活跃票

## 定义

Thread 是外部会话边界（`Trigger.thread` / `Ticket.thread`）：同一 thread 上
可以先后有多张 Ticket，但任一时刻最多只有一张活跃票。Ticket 通过
`ticket.thread` 归属 thread；`ticket.key` 是触发事件的幂等键。

## 单活跃票不变量

- “活跃” = `not ticket.done`，包括 working、queued、waiting_answer 等阶段。
- 同一 thread 活跃票数 ≤ 1；`Loop._assert_single_active_thread` 在开新票和
  恢复旧票的 promote 路径上断言。
- thread 已有活跃票时，新消息只走 `_answer_context`（回答待答问题或记录
  `context_message`），不新建票、不扩大 Mandate。
- thread 完全没票时，才走 `admit` 开新票。
- 同批多条同 thread 触发：第一条按 admit 建票，后续进入同一循环时已能看到
  活跃票，只作为上下文处理。

## 恢复路径（`ticket_resumed`）

触发条件：`actor_kind == "person"` 在该 thread 说话，无活跃票，最近一张票
`done`，且不是 cancelled / 被叫停。

1. 同一张票原地复活：`done=False`、`stage=QUEUED`、`resume_count += 1`、
   `resumed_at=now`；`rounds` 与 `mandate` 不清零、不重签。
2. 恢复前用当前 Policy 复核原 Mandate：actor 是否仍在允许名单、Mandate scope
   是否仍落在 `allowed_scope_roots` 内、动作是否仍被允许。不通过则拒绝并记录
   `ticket_resume_refused`，reason 写明原因；不建新票。
3. 新消息追加到 `ticket.resume_inputs`，下一轮 `WorkRef.summary` 拼入该输入
   区，使执行者看到新输入。
4. 幂等键沿用上下文键 `context:<trigger_key>`，落一条
   `ticket_resumed`（含 `ticket_id`、`resume_count`、`actor`、`trigger_key`）。
   恢复后的票快照与触发行同一事务提交，重启/重建后状态不丢。

## 与 cancelled / stopped 的边界

- cancelled：保持既有墙，`_answer_context` 记录 `answer_refused`，不复活、
  也不在同一 thread 新开票；重做需另行建票。
- stopped：被叫停的票即使已 `done` 也拒绝恢复，记 `ticket_resume_refused`
  （reason=`stopped`）。
- 机器人/CI 消息不触发恢复。

## 只读 `thread` CLI

`python -m xys_superagent.app.cli thread <thread_id> --config <toml> [--json]`

从账本重建完整 thread 历史：`thread`、`triggers[]`（含被拒 trigger，正文截断
120 字）、`tickets[]`（含 done 票、rounds、resume_count、mandate scope/
strength、last_report 摘要）、`decisions[]`（key/kind/reason）。`--json` 输出
机器可读 JSON，不带 `--json` 输出人读摘要表；命令只读、不产生新记录。
