# 执行边界（A15 · §4.4「执行边界」）

> 原文（Astra §4.4 第 8 段）：
> 「入口校验通道身份、授权操作者与会话绑定。**桥只接受已授权宿主调用**。
> 执行端使用普通身份、**项目级可写范围**和独立工作区。Git worktree 用于分离改动，
> **访问控制依赖操作系统权限或隔离环境**。先用临时目录验证拒绝越界写入，再开放
> 无人值守执行。高影响操作、跨项目写入和预算扩张按预先授权范围处理，
> **普通已授权项目测试无需重复询问**。」
>
> 本文只说三件事：白名单长什么样、越界时谁拒绝、怎么复现。

## 0. 一句话

**桥**前面加一道 AF_UNIX 前门，按 `uid + 进程名` 认人；**执行端**用 bubblewrap
把根文件系统挂成只读，只 bind 白名单目录为可写。越界写失败是内核的 `EROFS`，
不是提示词里的"请不要"。**没有**任何"每次调工具问人"的审批环节。

```
宿主(dsh) ──AF_UNIX──▶ 前门(uid/进程名/token) ──AF_UNIX──▶ 桥(uvicorn) ──▶ 执行端(bwrap: 只读根 + 项目可写)
            未授权 → 403 + JSON-RPC -32003，0 字节转发（不建票）          越界 → EROFS
                                                        无 bwrap 时降级为 path_guard（进程层）
                                                        越界 → PathGuardViolation，记录 degraded=path_guard
```

## 1. 白名单的配置形态（先形状，后实现）

### 1.1 桥这一侧：`callers.yaml`（uid / 进程名 / 路径）

完整样例见 `contactor/callers.example.yaml`；这里只保留形状：

```yaml
version: 1
enforce: true                    # 只接受 true。缺省/ false → 拒绝启动
socket: /run/contactor/bridge.sock
socket_mode: 0o660
upstream: unix:/run/contactor/internal.sock   # 也接受 127.0.0.1:8791
audit: /var/log/contactor/callers.jsonl
callers:
  - name: dsh-host               # 谁
    uid: [0, 1000]               # 以什么身份
    process: ["dsh", "node"]     # 进程名（comm 或 exe 的 basename，支持 glob）
    paths:                       # 能被授权写到哪（喂给执行端的可写根）
      - /mnt/d/code/xys-superagent-prototype
  - name: workbuddy
    uid: [1000]
    process: ["WorkBuddy.exe"]
    token_env: CONTACTOR_TOKEN_WORKBUDDY      # 双因素；值只在环境里
```

判定：`uid ∈ uid[]` **且** 进程名命中 **且**（若配了 `token_env`）token 相等。
`comm` 被内核截到 15 字符，所以判定同时看 `/proc/<pid>/exe` 的 basename。

**为什么是 AF_UNIX 而不是"在 FastAPI 里看一眼 `request.client.host`"**：
回环 TCP 的 `request.client.host` 永远是 `127.0.0.1`，拿不到对端 pid/uid。
要真的按 uid/进程名判断，只有内核的 `SO_PEERCRED` 能给 —— 它是 AF_UNIX 专属的。
顺带把桥真身从前门后面挪走：设 `CONTACTOR_UDS=/run/contactor/internal.sock`，
桥只听文件套接字，127.0.0.1:8791 不再开着（否则前门可以被绕过）。

### 1.2 执行端这一侧：`[executor.sandbox]`（路径）

完整可跑样例见 `superagent/examples/config.sandboxed.toml`：

```toml
[executor]
kind = "cli"
command = ["sh", "-c", "echo accepted: $XYS_SUMMARY"]
cwd = "/mnt/d/code/xys-superagent-prototype"

[executor.sandbox]
# engine = "bwrap"                            # 不写 = 自动：有 bwrap 就 strong
writable = [                                  # 只有这些是读写；其余全只读
  "/mnt/d/code/xys-superagent-prototype",
  "/mnt/c/Users/45140/OneDrive/Desktop/项目",
]
# scratch = "/tmp"                            # 显式给私有 /tmp；默认没有
```

边界是**显式分级**的，不是"有就用、没有就崩"：

| 分级 | 条件 | 越界写 | 记录 |
|---|---|---|---|
| `strong` | bwrap 在 PATH | 内核 `EROFS` | `mode=strong, degraded=null` |
| `path_guard` | 没点名 engine 且 bwrap 不在 PATH | `PathGuardViolation`（进程层审计钩子） | `mode=path_guard, degraded=path_guard` |

启动期就拒绝的情况：`writable` 为空、含相对路径、**点名**的 `engine` 不在 PATH。
**拒绝方式是报错，不是退回本机直跑。**

`path_guard` 的能力边界（写进记录，不假装）：它只拦**被守卫解释器**的
Python 级写（`open`/rename/remove/mkdir/chmod/truncate），不拦该命令自己再
拉起的原生子进程；所以它叫降级，不叫强隔离。没有 bwrap 的机器不会 skip，
而是断言降级确实生效、标记确实可读。

## 2. 三条断言（怎么复现）

### T-A15-1 未授权进程调 `message/send` → 拒绝，任务不创建

```bash
cd /mnt/c/Users/45140/Desktop/code/contactor
python3 -m pytest tests/test_caller_guard.py -q -p no:cacheprovider
# 11 passed
```

测试里是**真的另一个进程**：复制解释器成 `dsh` 得到授权进程名；未授权的
直接跑 `python3`。断言：`HTTP/1.1 403` + `error.code == -32003` +
**上游桥收到的 `message/send` 数为 0**（一个字节都没转过去，所以不可能建票）。

### T-A15-2 白名单外写文件 → 边界拒绝（strong=EROFS / 降级=path_guard）

```bash
cd /mnt/d/code/xys-superagent-prototype
python3 -m pytest tests/test_a15_exec_boundary.py tests/test_a18_usage_daily.py -q -p no:cacheprovider
# 24 passed（Windows 用 Windows Python 跑同一命令，同样 24 passed）
```

strong 下的原始错误（手工复现，`LC_ALL=C`）：

```
status: failed
summary: sh: 1: cannot create /mnt/.a15work/raw/outside/evil.txt: Read-only file system
outside file exists: False
```

降级下的原始错误（Windows，无 bwrap）：

```
status: failed
summary: PathGuardViolation: path_guard: degraded=path_guard:
         refusing a write outside the writable roots: C:\...\outside\evil.txt
boundary: {"mode": "path_guard", "engine": null, "writable": ["C:\\...\\ws"],
           "scratch": null, "degraded": "path_guard"}
outside file exists: False
```

`boundary` 就是 `Report.boundary`，读一次执行记录即可知道走的是哪一级，
不需要猜。可跑的读取示例：`python3 scripts/a15_boundary_demo.py`。

### T-A15-3 已授权路径的普通测试不需要额外审批

同文件 `test_authorized_project_test_needs_no_extra_approval`：在可写根里直接跑
`python3 -m pytest -q test_sample.py`，得到 `1 passed`。这条路径上没有任何
审批钩子 —— 授权是配置里的预授权，不是运行时弹窗。

## 3. 审计（谁 / 什么身份 / 写到哪）

`audit:` 指向的 JSONL，每连接一行：

```json
{"ts":"2026-12-13T17:21:00.1Z","event":"caller_decision","uid":0,"gid":0,"pid":1234,
 "comm":"dsh","exe":"dsh","transport":"unix","method":"message/send","rpc_id":7,
 "allowed":true,"caller":"dsh-host","reason":"ok",
 "paths":["/mnt/d/code/xys-superagent-prototype"]}
```

拒绝也记（`allowed:false`, `reason:process_not_allowed`）。**不记 body、不记 token**。

## 4. 没做 / 未验证（如实列）

| 项 | 状态 |
|---|---|
| 桥真身改听 UDS（`CONTACTOR_UDS`） | 已改 `server.py`（+7 行），**未运行验证**：本机没装 fastapi/uvicorn/pydantic，contactor 主测试集起不来 |
| 降 uid（root → 项目级账号） | **没做**。A15 走的是"或至少：只对白名单可写"这一支；降 uid 需要改机器账号与目录属主，属系统级变更，应另开票 |
| 同一 uid 的进程绕过前门 | **仍可能**：它能直接连 `internal.sock`。真正的隔离要不同 uid（见上一行）；当前只能算"不匹配即拒"的识别层 |
| Windows | 桥侧 `SO_PEERCRED` 是 Linux 的，前门要么跑在 WSL/容器里，要么退回"回环 + 共享 token"。**执行端**在无 bwrap 时走 `path_guard`（进程层），Windows 与 WSL 都在跑 |
| `path_guard` 的能力边界 | **只拦被守卫解释器的 Python 级写**（open/rename/remove/mkdir/chmod/truncate）；命令自己再拉起的原生子进程不受拦。所以它是降级，不是强隔离，执行记录里标 `degraded=path_guard` |
| ticket 的 `scope_paths` 接成 mount | **没做**。沙箱可写根目前来自静态配置；`Mandate.accepts()` 仍只服务于提示词层（台账 #861 的既有缺口） |
| contactor 既有测试回归 | **跑不了**（依赖缺失），只跑了新增的 stdlib 测试文件 |

## 5. 风险（contactor 侧单列）

- **改动面**：新增 `src/contactor/transport/caller_guard.py`、`tests/test_caller_guard.py`、
  `callers.example.yaml`；`server.py` 加 `CONTACTOR_UDS` 分支；`pyproject.toml` 加
  `contactor-gate` 入口。
- **工作区状态**：contactor 仓库带货时已有 11 个未提交修改（别人/上一轮的 A 票）。
  本次只碰了 `server.py` 与 `pyproject.toml` 两个**当时干净**的文件，没动那份脏 diff。
- **行为变化**：不设 `CONTACTOR_UDS` 时行为与原来完全一致（仍听 TCP）；设了才只听 UDS，
  老的 `http://127.0.0.1:8791/` 客户端会连不上 —— 这是有意的，必须同时把宿主指到前门。
- **前门是新增的常驻进程**：忘记起前门，桥就没人能连（fail-closed，不是 fail-open）。
