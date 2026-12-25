# 会话级能力绑定（§18–§19）——对象落点与运行路径

> 本文件只描述已经接进运行路径的东西。类型/测试不再单独算交付。

## 1. 六个对象落在哪

| 对象 | 落点 | 谁写 |
|---|---|---|
| AgentDefinition | `All_in_one_mcp/data/capability_objects.toml` 的 `[[agent]]` | 能力管理侧（superagent 只读） |
| CapabilityCard | `xys-superagent-prototype/capabilities.toml` 的 `[[capability]]` | 能力表作者 |
| Provider | `capability_objects.toml` 的 `[[provider]]` | 能力管理侧 |
| CapabilityProfile | `capability_objects.toml` 的 `[[profile]]` | 能力管理侧；**profile 的唯一真源** |
| CapabilityBinding | 宿主 `xys_superagent/core/capability_binding.py`（生命周期）与网关 `All_in_one_mcp/core/binding.py`（核验） | 宿主签发；网关只读 |
| Invocation | 网关 `All_in_one_mcp/core/capability_objects.py::Invocation` + `ingest/invocations.py` | 网关记录，不写任务账本 |

`ingest/check_ids.py` 仍是 id 唯一守卫：卡片 `provider/providers/deps`、profile 的
`base_capabilities/callable_capabilities`、agent 的 `default_profile` 都要落在既有
id 空间里。新增的 5 张卡片都指向 catalog 已有的 `tool:` / `skill:` id；运行
`python3 -m ingest.check_ids ...` 时只剩两条**本票之前就存在**的待合并 provider：
`skill:dsh-harness-tuning`、`mcp:pocketnode-semantic`（见 §5）。

## 2. 四个 profile

题面 §2 点名的是 coding / review / designer 三个；交付清单写“四个”，第四个按评审
§19 首段“编码、研究和只读审查三个角色”补成 `research`（只读研究），这样原文的
三个角色与 contactor 的 designer 都在同一张表里。


| profile | revision | 可发现 | 可调用 | 工作区 | model_policy |
|---|---|---|---|---|---|
| coding | 2 | read-file / write-csv / run-shell | 同左 | read-write | code-default |
| review | 1 | read-file / write-csv / run-shell | 仅 read-file | read-only | review-default |
| designer | 1 | pixel-art / ui-mock-delivery-loop | 同左 | read-write | minimax-design |
| research | 1 | web.fetch-page / read-file | 同左 | read-only | review-default |

`review` 故意把写工具放进“可发现”，但 `callable_capabilities` 不含它——这就是
“允许发现 ≠ 获准调用”。`designer` 的能力面里没有任何 `tool:csv.write` /
`tool:shell.run`，所以模型即使想改代码也看不到那个工具。

model_policy 到具体模型的解析在宿主
`xys_superagent/app/profile_runtime.py::DEFAULT_MODEL_POLICIES`：
`minimax-design -> minimax/MiniMax-M4`。dsh 侧读到的是该 lease 的
`XYS_MODEL`/`XYS_MODEL_POLICY`（环境）或等价 profile 文件；模型不能自填身份。

## 3. 派发路径

```
ticket（source 事件里的 profile/agent）
  -> ProfileRuntime.select（显式 profile > agent.default_profile > 配置默认）
  -> 冻结 profile.revision + profile.digest + catalog_digest
  -> BindingRegistry.issue（allowed_ids / callable_ids / workspace_mode / 预算）
  -> executor.hand_off_session（同一实例的 native session）
  -> 网关按 binding 过滤 search 与 call；执行端再挡一次只读写入
  -> 会话结束 / blocked：release（旧 generation 的请求被拒）
```

落账事件：`session_bound`（含 binding、revision、digest、model、能力面）、
`session_released`、`profile_refused`。没有新增控制器、状态机或任务账本。

## 4. 怎么跑

```bash
# 一个实例、三个会话的 loop 证据（T-F-1 normal / T-F-5 red）
python3 scripts/tf_loop_evidence.py --label normal
python3 scripts/tf_loop_evidence.py --label broken --source /mnt/.tf-work/broken

# T-F-1..T-F-5 的直跑证据（真实网关 + 同一 session host）
python3 scripts/tf_profiles.py

# 配置样例
python3 -m xys_superagent.app.cli run --config examples/config.profiles.toml --max-passes 4
```

## 5. 未验证 / 已知限制

- `skill:dsh-harness-tuning` 与 `mcp:pocketnode-semantic` 仍不在 catalog；这是
  A26 之前就存在的待合并项，本票没有伪造 catalog 行。
- 真实 dsh ACP 会话没有在本机跑模型：`/root` 是只读挂载，且本会话没有模型凭据。
  ACP 的 session 语义（P1/P2 支持、P3 部分支持、旧代次只能由宿主审计）已在
  `#1944` 记录；本票的 session host 站在同一执行边界上，网关与绑定核验是真实
  生产代码。把 `SessionExecutor` 换成 ACP 客户端时，`core/` 与 `ports/` 不变。
- `tool:file.read` / `tool:csv.write` / `tool:shell.run` 的 MCP stdio 适配器在本机
  缺 `mcp` 依赖；因此证据里写文件走执行端原生动作，读/写工具的**网关拒绝**在
  适配器之前发生，不依赖该依赖。
- `python3 -m pytest` 的 MCP 全量套件在缺 `mcp` 依赖时会在 `test_contract.py`
  收集阶段失败；排除该文件后 45 passed，`test_recall` 的 0.7 是缺 `jieba` 的
  既有环境问题，与本票无关。
