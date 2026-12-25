# meshPA

把多个 AI Agent 当作可派活、可验收、可对账的执行者：一张工单（Ticket）管边界与阶段，一条账本（ledger）记事实，一个能力网关管身份与能力面。

![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-3776ab)
[![version 0.1.0](https://img.shields.io/badge/version-0.1.0-2563eb)](pyproject.toml)
[![tests 420 passing](https://img.shields.io/badge/tests-420%20passing-16803c)](superagent/tests)
[![license MIT](https://img.shields.io/badge/license-MIT-64748b)](LICENSE)

## 目录

[亮点](#亮点) · [快速开始](#快速开始) · [核心概念](#核心概念) · [架构](#架构) · [组件](#组件) · [文档导航](#文档导航) · [明确边界](#明确边界) · [许可证](#许可证)

## 亮点

- **一张有边界的票。** 每件活是一张 `Ticket`：请求 + `Mandate`（允许的动作、可写的范围、最多几轮、什么情况停）。越界只能「交回」，不能自己扩大范围。
- **阶段是算出来的。** `stage_of(snapshot)` 是 7 行首匹配的纯函数（undelivered → waiting_answer → waiting_review → blocked → queued → idle → working）。不写死状态、不靠文件时间判活。
- **只有进度能定生死。** liveness 分 `last_progress_at / last_beat_at / last_contact_at` 三个钟：桥一直答话（contact）不算进度，只有活的 beat 能推迟判死。
- **执行器是窄腰。** `ExecutorPort` 只有 `hand_off / deliver(probe) / stop` 三个原语；contactor、pi、CLI、沙箱各是一个适配器——换 agent 框架只换适配器。
- **能力面与身份冻结。** AIO 的 `CapabilityProfile`（revision + digest 冻结）与 `CapabilityBinding`（binding_id / generation / native_session_id）随派发签发——「可发现 ≠ 可调用」。
- **可回放、可追查。** ledger 是唯一真源（records 按 key 幂等）；`attempt_trace` 指向 agent 的过程流（pi 的 JSONL）；`trace` / `workflow` / `thread` 三个只读视图。

## 快速开始

需要 **Python 3.12+**。`superagent/` 是零第三方依赖的：克隆下来就能跑测试与示例（示例不调任何模型）。

```sh
git clone https://github.com/ProfYangShengXu/meshPA
cd meshPA/superagent

python3 -m pytest tests -q                       # 420 个测试
python3 -m xys_superagent.app.cli run --config examples/config.toml --max-passes 4
python3 -m xys_superagent.app.cli view --config examples/config.toml
```

`run` 读 `examples/events.jsonl` 里的事件建票、按 `examples/config.toml` 里的执行器派活，在 `examples/` 下落一份 ledger；`view` 打印每张票当前的阶段。

想接真实 agent 时，把 `[executor]` 换成 `kind = "contactor"`（见 `contactor/`）或 `kind = "pi"`（见 `examples/config.pi.toml`）。

## 核心概念

```
外部事件（Hermes / inbox） ──幂等键→ Ticket ──派发→ Attempt(assignment) ──回报→ Report ──折回→ Ticket
                                        │                                                    │
                                        └──────  Ledger: records（只追加）  ──fold→ Snapshot ──stage_of()──┴──→ 阶段 / 面板 / 通知
```

| 概念 | 一句话 | 说明 |
| --- | --- | --- |
| **Ticket** | 一张有边界的活 | `id`、`mandate`、`agent`、`stage`、`rounds`、`assignment`、`last_report`、`thread` |
| **Mandate** | 授权边界 | `allowed_actions / scope_paths / max_rounds / stop_conditions`；越界只能 handback |
| **Attempt** | 一次执行尝试 | `attempt_id = <ticket>:r<round>`；`assignment` 是执行器句柄（contactor 的 taskId） |
| **Report** | executor 说的唯一事实 | `status(progress/waiting/ready/blocked/failed/out_of_scope)`、`summary`、`code`、`retryable`、`segments_done` |
| **Ledger** | 只能追加的事件流 | `records(seq, key, kind, payload, at)`；任何状态 = `fold(records)` |
| **Stage** | 算出来的阶段 | 7 行表、纯函数、无状态；`stage_changed` 事件落到账本 |
| **ExecutorPort** | 执行器端口 | `hand_off(mandate, work) -> assignment`、`deliver(assignment, message)`、`stop(assignment)` |
| **Thread / Workflow** | 两个索引维度 | thread＝外部会话边界（单活跃票）；workflow＝系列任务（`workflow_spec` / `workflow_attempt` / `attempt_no`） |

## 架构

```mermaid
flowchart LR
    H["Hermes / 人 / inbox"] -->|事件 + 幂等键| S["superagent<br/>工单 · 账本 · 阶段"]
    S -->|ExecutorPort| C["contactor<br/>本机 agent 通信桥 :8791"]
    C --> P["pi"]
    C --> X["codex"]
    C --> D["dsh"]
    C --> M["其他 agent"]
    P -.->|Report / stdout 过程流| C
    C -.-> S
    S -->|outbox 通知| Q["QQ / 面板"]
    S -.->|attempt_trace| T["过程流（JSONL）<br/>cli trace 解析"]
    A["AIO 能力网关<br/>profile / binding"] -.->|能力面与身份| S
```

## 组件

| 组件 | 作用 | 位置 |
| --- | --- | --- |
| **superagent** | 工单 + 账本 + 阶段表 + 执行器端口 + 只读视图（`view/trace/workflow/thread/accept`） | [`superagent/`](superagent/)（上游：[xys-superagent-prototype](https://github.com/ProfYangShengXu/xys-superagent-prototype)） |
| **contactor** | 本机 agent 通信桥：agent 卡片/发现、`message/send`、`tasks/get`、`tasks/answer`、`tasks/cancel`（JSON-RPC :8791） | [`contactor/`](contactor/)（上游：[contactor](https://github.com/ProfYangShengXu/contactor)） |
| **AIO** | MCP 能力集 + 身份模板（profile）/ 能力绑定（binding）/ 能力检索网关 | [`aio/`](aio/)（All in one MCP） |
| **SwarmCore** | 多 agent 图的编排内核（类型化端口、子图、原子提交、SwarmLang、MCP） | [swarm_it](https://github.com/ProfYangShengXu/swarm_it)（独立仓库） |

## 文档导航

| 想解决的问题 | 从这里开始 |
| --- | --- |
| 整个系统为什么这么设计、三种事故如何被结构挡住 | [superagent/docs/architecture.zh-CN.md](superagent/docs/architecture.zh-CN.md) |
| Thread / 单活跃票 / 恢复路径 | [superagent/docs/thread.md](superagent/docs/thread.md) |
| Workflow · Run · NodeAttempt 与 `cli workflow` | [superagent/docs/workflow.md](superagent/docs/workflow.md) |
| AIO 的 profile / binding 与身份映射 | [superagent/docs/session-profiles.zh-CN.md](superagent/docs/session-profiles.zh-CN.md) · [identity-map.zh-CN.md](superagent/docs/identity-map.zh-CN.md) |
| 执行边界（沙箱 / 路径守卫） | [superagent/docs/exec-boundary.zh-CN.md](superagent/docs/exec-boundary.zh-CN.md) |
| 组件与地址映射 | [superagent/docs/A31-组件与地址映射.md](superagent/docs/A31-组件与地址映射.md) |
| contactor 的 RPC 与 agent 卡片 | [contactor/README.md](contactor/README.md) |
| AIO 能力表与对象 | [aio/README.md](aio/README.md) |

## 明确边界

- **单机、单用户。** 不做多租户权限系统、不做分布式调度、不做跨机故障恢复；一个 ledger 只有一个写者（`meta` 里的 loop 租约，TTL 60s）。
- **不做 agent loop。** 不实现 LLM 调用与工具面（那是 harness 的事）；不实现调度算法（同 workspace 单写者、撞槽排队即可）。
- **执行器权限由使用者管理。** 只配置可信的执行器与端点；`Mandate` 是声明式授权，强隔离要靠执行器侧的沙箱（见 exec-boundary 文档）。
- **通知只是便签。** `[notify]` 走 outbox 落盘 + 去重；唤醒由外部入口（webhook / 会话）决定。
- **prototype。** 这是个人研究原型，不是生产件；接口会随证据变。

## 许可证

本项目采用 [MIT 许可证](LICENSE)。
