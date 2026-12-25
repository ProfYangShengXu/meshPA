# Workflow 定义、运行与只读视图

## 三级对象

Workflow 是「系列任务的定义」，与 Thread（外部会话边界）不是一回事：

- **Thread**：外部会话边界（`Trigger.thread` / `Ticket.thread`）。同一 thread
  可以先后有多张 Ticket，但任一时刻最多只有一张活跃票；恢复路径见
  `docs/thread.md`。Thread 回答「谁在哪里说话、哪张票还活着」。
- **Workflow**：任务图本身的定义（`WorkflowSpec`），与某一次执行分离：
  - `WorkflowSpec(workflow_id, revision, nodes, spec_digest)`：不可变的工作流
    定义。当前 `graph_for_ticket(ticket)` 把所有旧票映射成单节点图
    `main`，`workflow_id = ticket.id`，`revision = graph_revision`。
  - `WorkflowRun(run_id, spec, started_at, attempts, ticket_id)`：定义的一次
    运行；`run_id` 当前是 `f"{ticket.id}:r{ticket.rounds + 1}"`，并绑定该轮
    用于去重的 `ticket_id`。
  - `NodeAttempt(run_id, node_id, attempt_no, assignment, started_at)`：一次
    节点尝试。重试只追加新的 `attempt_no`，不改写 run 或 spec。

## 账本记录

- `workflow_spec:<workflow_id>:r<revision>`（kind `workflow_spec`）：图定义的
  唯一定义点，幂等写入（已存在同 key 记录就不再写）。payload 含
  `workflow_id`、`revision`、`spec_digest`、`ticket_id`、`nodes[]`
  （`node_id` / `executor` / `depends_on` / `inputs` / `outputs` /
  `resources` / `max_attempts`）和 `at`。以后多节点 workflow 也以它为定义
  来源。
- `workflow_attempt:<ticket_id>:r<round>:<node_id>`（kind
  `workflow_attempt`）：一次派发尝试，payload 含 `workflow_id`、`run_id`、
  `node_id`、`attempt_no`、`assignment`、`ticket_id`、`executor`、`agent`、
  `spec_revision`、`spec_digest` 以及绑定/会话字段和 `at`。`executor` 取
  节点的执行者（缺省回落到 `ticket.executor`），`agent` 取 `ticket.agent`，
  这样「执行者」维度可以在索引里查到。

## 只读 `workflow` CLI

`python -m xys_superagent.app.cli workflow <workflow_id> [-c <toml>] [--json]`

默认配置为 `prod/config.toml`。从账本重建并打印：

1. **spec**：revision / spec_digest / nodes（node_id、executor、依赖、输入
   输出、资源、max_attempts）；账本里还没有 `workflow_spec` 记录时显示
   `未记录`（JSON 中为 `null`），不影响已有 `workflow_attempt` 的展示。
2. **runs**：每个 run 的 run_id / ticket_id / revision / digest / started_at。
3. **attempts**：按节点列出 `attempt_no`、`assignment`、`ticket_id`、
   `executor`、`agent`、`at`。
4. **tickets**：相关票的 `stage` / `done` / `last_report` 摘要。

`--json` 输出机器可读的稳定结构（顶层字段：`workflow_id`、`spec`、`runs`、
`tickets`）。命令只读：不 append 记录、不取写者锁、不产生新账本行。
