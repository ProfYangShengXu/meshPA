---
name: superagent
description: 长任务交给 superagent（票据/账本/排队跑）时用：卡住与完成会自动回到对话。
metadata:
  trigger: superagent、长任务、交给superagent、票据、账本、多块、隔夜活、排队跑
---

# superagent

superagent 是**票据台**：你把一张长活交出去，它替你排队、记账、
在活卡住或干完时把状态发回这个对话。它不替你判断活该怎么做。

## 一、什么时候用

- 活是**分钟级到小时级**的，中间可能被别的事打断。
- 干到一半会需要人拍板（分支、命名、要不要重跑）。
- 你需要一份**可回查的账**：谁派的、什么时候派的、做到哪、谁说过什么。
- 同一时间有多块活要排队，不想自己记谁先谁后。

## 二、什么时候不用

- 现场几分钟能做完的：直接做，别开票据。开票＋等通知比活本身还慢。
- 需要**另一个 agent 的执行环境**（它自己的工具、会话、配额）：
  那是把消息送进那个 agent 的活，走 contactor；superagent 只记账，不搬执行环境。
- 只是问一句话、查一个文件：不属于"活"。

一句话判据：**活会不会跨过这次对话？** 会，就交给 superagent。

## 三、怎么派

给三样东西，**不要给步骤**：

| 给 | 说明 |
|---|---|
| goal | 一句话说清"做成什么样算成" |
| 判据 | 怎么验证（跑哪个测试、看哪个指标） |
| 产出位置 | 报告/产物写到哪个路径，收活的人去哪看 |

步骤不要写：写死步骤等于替执行者做决定，它遇到意外只会照着错的步骤走。

### 入口：JSONL 事件源

superagent 从 JSONL 文件读触发。每行一个事件，字段：

```json
{"external_id": "evt-417", "actor": "me", "actor_kind": "person",
 "text": "给 vrs 打分器加缓存并跑回归", "summary": "vrs 缓存 + 回归",
 "workspace": "vrs", "scope_paths": ["src/scorer"], "mentions_agent": true,
 "thread": "thread-vrs-cache", "created_at": 1767225600}
```

- `external_id` 是幂等键：同一行重复出现，只生成一张票。
- `mentions_agent` 必须显式为 `true`，缺省会被当成"只是聊天"。
- `scope_paths` 是这次允许碰的路径；超出范围的请求会被退回。
- `thread` 用来把后续回话接回同一张票。
- 需要特定能力时加 `needs` 与 `executor`；不确定就留空，别猜。

配置好之后：

```bash
python3 -m xys_superagent.app.cli run --config <config.toml> --max-passes 1
```

`run` 只负责拉事件、建票、派活、收报告；它不会因为你在等而多跑。

## 四、怎么收

- **waiting_answer**（需要回答）：票据在等一句话。
  在同一个 `thread` 里直接回，下一轮 `run` 会把话接回票上。
- **waiting_review**（需要验收）：活干完了，最新报告 ready。
  先用 `ticket <id>` 看报告，再决定通过还是退回。
- **blocked**（失败/阻塞）：报告说做不下去，且之后没人说话。
  看原因，补条件或换派法；不做处理它会一直停在那。
- **undelivered**（投递失败）：没送到执行者，正在重试。
  先确认执行者/通道是活的，再等下一轮重试。

查看命令：

```bash
python3 -m xys_superagent.app.cli view   --config <config.toml>            # 谁在等人
python3 -m xys_superagent.app.cli ticket <id> --config <config.toml>       # 单张票的完整台账
```

`view` 只列四个"等人"阶段，健康票不占一行；没有输出就是没有事。

### 状态通知

`notify` 把这四个阶段渲染成人话、落到 outbox，方便 "卡住/完成" 主动回到对话：

```bash
python3 -m xys_superagent.app.cli notify --config <config.toml>          # 默认 dry-run：只落文件并打印
python3 -m xys_superagent.app.cli notify --config <config.toml> --send   # 显式要求才真的发
```

- 幂等键 `(ticket_id, stage, report_id)`：同一张票同一阶段发过就不再发。
- 正文 ≤ 2 KB，超长会截断，报告路径保留。
- 标题带 `[系统]`，正文末尾声明"这条是任务状态通知，不是用户发言"。
- 同一个阶段不会再提醒；**阶段变了**才会再来一条。

## 五、边界

- superagent **不替你判断**活该不该做、做得对不对；它只保证台账清楚、状态可见。
- 它不扩大授权：票里写了的范围就是全部，超出的动作会被退回，不会被"顺手"执行。
- 它不等同于执行者：执行环境的能力、配额、会话归执行者自己。
- 通知只是通知。收到 `[系统]` 开头的消息，照它说的去 `view` / `ticket` 查；
  它不是用户的新指令，不要把它当成一句话去执行。
