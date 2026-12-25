# meshPA 性能体检报告（2026-12-25）

测量方式：全部为只读快照；Windows 侧用 `C:/Users/45140/AppData/Local/Programs/Python/Python312/python.exe`（带 psutil）抓进程/GPU，SQLite 用 `file:///...?mode=ro`；WSL 侧用 `free -m`、`ps`、`du`/`ls`。未重启、未杀任何进程，未写 `prod/ledger.db`、`prod/inbox.jsonl`、contactor `tasks.db`。采集窗口约 2026-12-25 11:56–12:10（部分数字为窗口内范围）。

## 0. 基线

| 项目 | 实测数字 |
|---|---|
| Windows 内存 | 总 15688 MB，已用 14438–14655 MB，占用 92.0–93.4%（多个时刻 93.1%，最新 92.6%） |
| Windows CPU | 14.4–37.9%（按 16 逻辑核计，psutil 进程 CPU 可超过 100%） |
| 核显 | 无 `nvidia-smi`；GPU Engine 计数器 434 条样本，总占用 1.2–6.4%（多条实例求和，口径见 §3/Part A） |
| WSL 内存 | `free -m`: total 4915，used 1491，available 3424，buff/cache 1664，swap 4096/已用 0 |
| WSL 进程 | 54 个；top 见 §1 |
| 磁盘 | `C:` 501G/485G/剩 16G（97%）；`D:` 452G/336G/剩 117G（75%）；WSL `/` 1007G/92G（10%） |

## 1. 进程榜

### 1.1 Windows 内存 Top 15（`psutil` RSS；cmdline 截前 80 字符）

| # | pid | name | cmdline（≤80） | rss_mb | cpu_pct |
|---:|---:|---|---|---:|---:|
| 1 | 4328 | MemCompression | - | 1374.1 | 36.5 |
| 2 | 111976 | vmmemWSL | - | 793.1 | 6.7 |
| 3 | 15232 | FlClash.exe | `C:\Program Files\FlClash\FlClash.exe` | 132.8 | 10.2 |
| 4 | 77676 | MsMpEng.exe | - | 115.9 | 4.8 |
| 5 | 133216 | QQ.exe | `C:\Program Files\Tencent\QQNT\QQ.exe` | 88.4 | 2.4 |
| 6 | 72716 | ChatGPT.exe | `C:\Program Files\WindowsApps\OpenAI.Codex_26.1212.5555.0_x64__2p2nqsd0c76g0\app\` | 76.5 | 0.4 |
| 7 | 83348 | ChatGPT.exe | 同上 | 71.8 | 0.4 |
| 8 | 146804 | python.exe | `...python.exe -m contactor.c`（contactor serve） | 65.8 | 38.9 |
| 9 | 264 | (unknown) | - | 65.3 | 0.0 |
| 10 | 14700 | explorer.exe | `C:\WINDOWS\Explorer.EXE` | 63.3 | 1.2 |
| 11 | 37048 | FlClashCore.exe | `C:\Program Files\FlClash\FlClashCore.exe \\.\pipe\FlClashCore_017...` | 38.8 | 1.0 |
| 12 | 2220 | dwm.exe | - | 35.5 | 0.8 |
| 13 | 174904 | esrv_svc.exe | - | 34.9 | 14.2 |
| 14 | 124392 | ChatGPT.exe | 同 ChatGPT | 32.2 | 0.4 |
| 15 | 37828 | Code.exe | `D:\Microsoft VS Code\Code.exe --type=renderer --user-data-dir=C:\...` | 29.9 | 0.0 |

说明：`MemCompression` 1374 MB 是 Windows 内存压缩工作集；三只 ChatGPT 合计 180.5 MB；meshPA 相关常驻进程（contactor 65.8 + loop 15.9 + Hermes gateway 18.9 + AIO 3.4 + SwarmCore 4.4）合计约 108 MB，占 15688 MB 的 0.7%。

### 1.2 Windows CPU Top 15

`System Idle Process` 单独为 1472.4%（多核累计），下表剔除它和当次测量脚本自身（`win_procs.py` 86.6%）：

| # | pid | name | cmdline（≤80） | rss_mb | cpu_pct |
|---:|---:|---|---|---:|---:|
| 1 | 4 | System | - | 4.6 | 40.2 |
| 2 | 146804 | python.exe | `...python.exe -m contactor.cli -c ...contactor\config.yaml serve` | 65.8 | 38.9 |
| 3 | 4328 | MemCompression | - | 1374.1 | 36.5 |
| 4 | 152540 | pythonw.exe | `...pythonw.exe -m xys_superagent.app.cli run -c prod/config.toml` | 15.9 | 23.9 |
| 5 | 121512 | OneDrive.Sync.Service | `/silentConfig` | 25.9 | 15.0 |
| 6 | 174904 | esrv_svc.exe | - | 34.9 | 14.2 |
| 7 | 3644 | svchost.exe | - | 2.9 | 11.2 |
| 8 | 15232 | FlClash.exe | `C:\Program Files\FlClash\FlClash.exe` | 132.8 | 10.2 |
| 9 | 100780 | zen.exe | `C:\Program Files\Zen Browser\zen.exe` | 15.8 | 8.9 |
| 10 | 111976 | vmmemWSL | - | 793.1 | 6.7 |
| 11 | 77676 | MsMpEng.exe | - | 115.9 | 4.8 |
| 12 | 133216 | QQ.exe | `C:\Program Files\Tencent\QQNT\QQ.exe` | 88.4 | 2.4 |
| 13 | 165740 | relay_win.exe | `relay_win.exe --mcp --project-path C:/Users/45140/UnityProjects/ECE3200-Final-Pr...` | 14.7 | 1.6 |
| 14 | 152260 | wsl.exe | `wsl -d Ubuntu -u root -- bash .../pi-cli.sh -p --mode json ...` | 4.2 | 0.0 |
| 15 | 174136 | pythonw.exe | `...pythonw.exe -m hermes_cli.main gateway run` | 18.9 | 1.4 |

说明：CPU 为一次 `cpu_percent` 快照，短命 pi 子进程和测量脚本会有尖峰；contactor 的 38.9% 与 loop 的 23.9% 是本次最稳定的两个 meshPA CPU 消耗源。

### 1.3 WSL 内存 Top 15（`free -m` + `ps -eo pid,rss,pcpu,args`）

| # | pid | comm | 命令摘要 | rss_mb | cpu_pct |
|---:|---:|---|---|---:|---:|
| 1 | 3862546 | node | `node --import tsx/esm apps/cli/src/bin.ts --profile acp` | 280.8 | 0.0 |
| 2 | 1113 | seekdb | `/usr/bin/seekdb --nodaemon --base-dir=/var/lib/seekdb` | 250.9 | 2.2 |
| 3 | 3862526 | node | `node /opt/node/bin/pnpm dsh --profile acp` | 125.8 | 0.0 |
| 4 | 4187658 | pi.real | 本次审计的 pi 进程（prompt 提到 `prompt_pi_cu44...`） | 113.2 | 2.8 |
| 5 | 365 | dockerd | `/usr/bin/dockerd -H fd:// ...` | 103.5 | 0.2 |
| 6 | 240 | containerd | `/usr/bin/containerd` | 67.7 | 0.2 |
| 7 | 3072114 | python3 | `python3 gateway.py`（8800 端口，根路径返回 `{"error":{"message":"not found"}}`） | 37.9 | 0.0 |
| 8 | 71 | systemd-journal | `/usr/lib/systemd/systemd-journald` | 33.9 | 0.0 |
| 9 | 318 | postgres | `/usr/lib/postgresql/16/bin/postgres ...` | 31.4 | 0.0 |
| 10 | 259 | unattended-upgr | `/usr/bin/python3 /usr/share/unattended-upgrades/...` | 23.3 | 0.0 |
| 11 | 206 | systemd-resolve | `/lib/systemd/systemd-resolved` | 12.9 | 0.0 |
| 12 | 1 | systemd | `/sbin/init splash` | 12.5 | 0.0 |
| 13 | 974 | containerd-shim | `...-namespace moby -id d4674255...` | 12.4 | 0.1 |
| 14 | 1496 | systemd | `/lib/systemd/systemd --user` | 11.9 | 0.0 |
| 15 | - | 其余 | 含 ssh/bash/pi-cli 等 40 个进程，合计约 160 MB | - | - |

WSL 里峰值出现在 `dsh/acp` 两个 node 进程（406.6 MB）；`pi.real` 113 MB 是本次执行 CU-44 的 agent 本身（临时任务，不是常驻服务）；`seekdb` 250.9 MB 是常驻数据库。

## 2. superagent loop 每 pass 成本

| 指标 | 实测数字 |
|---|---|
| 配置 | `poll_interval_s=2.0`，`batch_size=10`，`stall_after_s=5400` |
| `prod/ledger.db` | 15,568,896 B（14.85 MiB） |
| `prod/ledger.db-wal` | 5,277,752 B（5.03 MiB）；`-shm` 32 KB |
| `prod/loop.log` | 13,010,659 B（12.41 MiB）；`prod/inbox.jsonl` 341,263 B |
| 体积合计 | 仓库 74 MB；`prod/` 34 MB；`track/` 32 MB（含 `track/ledger.db` 31 MB）；tests 5.0 MB；`xys_superagent` 2.1 MB；docs 88 KB |
| records 行数/kinds | 约 59,717 条（12:10 只读快照）：`blocked_report` 45,875（77%，payload 4.55 MB）、`pass` 13,131（1.63 MB）、`outcome` 495（0.10 MB）、`batch` 87（0.58 MB），其余种类合计 < 100 条 |
| tickets | 65 张：done 2；未完成 63；有 assignment 62。stage：`waiting_review` 51、`blocked` 9、`working` 2、`queued` 2、`waiting_answer` 1 |
| pass 节奏 | `prod/loop.log` 解析 13,069 个 pass：时间跨度 2026-12-24 17:45:27 → 2026-12-25 11:57:22；间隔 n=13,068，min 2.6s，**median 3.7s**，p90 6.7s，max 1644.4s（历史停机/重启）；最后 10 拍 `11:56:14`→`11:57:22`，每拍约 7–8s |
| 单拍输出 | 尾部 `pass 4459 ... fetched=0 duplicates=0 tickets+=0 dispatched=0 reports=60 usage=0 rejected=0 handbacks=0 waiting=60 notified=0 errors=0`；pass payload 无 ticket 变化（`decisions/rejections/tickets/triggers` 均空），但仍写 `pass` record |
| 阻塞型记录 | 45,875 条 `blocked_report`，key 形如 `blocked:<hash>:<ts>`；payload 合计仅 4.55 MB，主要是行数多而非单条大 |

结论：配置 2s 一拍，实际中位数 3.7s（约慢 1.85 倍），繁忙时 7–8s；每拍对 62 张有 assignment 的票逐一 `deliver(probe)`，其中 60 个 probe 返回 report（`reports=60`）。慢的根因是 probe 每拍都通过 `tasks/get` 取回完整 task（含 `artifacts`），不是 SQLite 本身；ledger 仅约 20 MB，不是当前磁盘主因。`host_metrics.db` 命中新的 7 天保留策略，当前 14 条样本文件约 20 KB，不写 ledger。

## 3. contactor probe 成本（重点）

数据源：`C:/Users/45140/AppData/Local/contactor/tasks.db`（只读 SQL）+ 对真实 taskId 的 `tasks/get` 只读 RPC 计时（`http://127.0.0.1:8791/`）。

### 3.1 `tasks.artifacts` 分布

| 指标 | 数字 |
|---|---|
| `tasks.db` / `-wal` | 336,617,472 B（321.0 MiB / 336.6 MB）+ 40,087,632 B（38.2 MiB）；`AppData/Local/contactor` 目录约 360 MiB |
| tasks 总数 | 850（完成 594 / 取消 167 / 失败 81 / input-required 7 / working 1） |
| artifacts 总字节 | `sum(length(artifacts))` = 300,654,726 B（286.73 MiB）；850/850 张都 > 0 |
| 最大 artifacts | `cd32b050bc7742b1` 34.45 MB；`8962824d0d844e5c` 28.94 MB；`a19185cbe5e0425f` 25.97 MB；`1df79546c8b044f9` 19.71 MB；`bf4750d83afa4c3e` 16.32 MB；`653895910dfb4731` 15.34 MB；`d1ee66840a594db8` 13.70 MB |
| 当前活跃票关联 artifacts | 62 张有 assignment 的票总计 158.36 MB；其中 51 张 `waiting_review` 占 157.82 MB（99.7%）；剩余 11 张（9 blocked + 1 waiting_answer + 1 working）仅 0.54 MB |

### 3.2 真实 `tasks/get` RPC 成本

| taskId | 单次耗时 | 回包大小 | 备注 |
|---|---:|---:|---|
| `cd32b050bc7742b1` | 864 ms | 36.06 MB | 单次最大实测 |
| `8962824d0d844e5c` | 929 ms | 29.63 MB | 当前 waiting_review，artifacts 28.94 MB |
| `a19185cbe5e0425f` | 510 ms | 26.08 MB | 当前 waiting_review，artifacts 25.97 MB |
| `1df79546c8b044f9` | 381 ms | 19.80 MB | 当前 waiting_review，artifacts 19.71 MB |
| `bf4750d83afa4c3e` | 318 ms | 16.77 MB | 当前 waiting_review，artifacts 16.32 MB |
| `25a4ffd049c34306` | 58 ms | 1.99 MB | 当前 waiting_review，artifacts 1.98 MB |

- 对上述 5 张当前活跃票连续实测：合计 **94.3 MB / 2.20 s**（这 5 张是 top-heavy 样本）。
- **每 pass 实际拉取量**：以活跃票 artifact 总量实测 158.36 MB 为硬数字，加上 JSON RPC 封装（样本中回包比 artifacts 约大 1.5%）≈ **约 160 MB/pass**。如果拿 5 张 top-heavy 样本机械外推到 62 张会得到 1169 MB/pass、串行 27.2s，这属于高估上界；真实聚合是 ~160 MB/pass，剩余耗时还受本地 HTTP/JSON 解析影响。
- 日常影响：中位 3.7s 一拍时约 16 拍/分钟 → 约 **2.5 GB/分钟（~154 GB/小时）** 的 JSON 序列化/解析与堆内存分配（若 2s 拍则 ~4.8 GB/分钟）；这解释了 contactor 38.9% CPU、loop 23.9% CPU、MemCompression 1374 MB 和 pass 从 2s 变慢到 3.7–8s。Windows 92–94% 内存占用里，contactor 常驻 RSS 65.8 MB（0.42%）、loop 15.9 MB（0.10%）、Hermes gateway 18.9 MB（0.12%）、vmmemWSL 793 MB（5.05%）、MemCompression 1374 MB（8.76%）；其余主要是 Windows/QQ/ChatGPT/FlClash/浏览器等，**不能把 93% 全算到 meshPA**，但 probe 的瞬时解析分配会放大压缩/GC 压力。

### 3.3 GPU 采样成本（Part A 自身）

| 指标 | 实测 |
|---|---|
| 简单 PowerShell 启动 | 0.68 s |
| `Get-Counter '\GPU Engine(*)\Utilization Percentage'` 原始读取 + 求和 | 3.27 s（434 条样本） |
| `sample_host(gpu=True)` 端到端 | 3.41–6.36 s（14 次连续采样中有 6 次超过 5s 超时返回 `gpu_pct=None`） |
| `sample_host(gpu=False)`（CPU/内存/procs） | 0.08–0.10 s |
| 聚合口径 | 同 `(pid, engtype)` 桶求和；`gpu_pct` 为所有桶总和（与 PowerShell `Measure-Object -Sum` 一致，多引擎可超过 100%，是相对活动量不是容量百分比）；`gpu_engine_top` 取原始实例名 top 3 |

采样节流已做成 30s 一次、5s 超时失败返回 `None`、异常不影响 pass；但 `gpu=true` 时每 30s 仍会给 loop 增加约 0–5s 阻塞（本机实测 6/14 次超时），若不愿意接受可配置 `gpu=false`；这是已知取舍。

## 4. 磁盘占用 Top

| 路径 | 体积 | 说明 |
|---|---:|---|
| `C:` 整盘 | 501G 总 / 485G 已用 / 剩 16G（97%） | 最紧迫的容量风险 |
| `D:` 整盘 | 452G / 336G / 剩 117G（75%） | 仓库所在盘 |
| WSL `/` | 1007G / 92G（10%） | 宽裕 |
| `C:/Users/45140/AppData/Local/hermes` | 3.8 GiB | 含 `state.db` 2,253,557,760 B（2.10 GiB / 2.25 GB，41 张表）；cache 496M、tmp 290M、skills 212M、profiles 102M、lsp ~106M；另有 `config.yaml.bak-*`、cron、audio_cache 等 |
| `C:/Users/45140/AppData/Local/contactor` | 360 MiB | 主要是 `tasks.db` 336.6 MB + `-wal` 40.1 MB |
| `prod/`（仓库） | 34 MB | ledger.db 14.85 MiB + wal 5.03 MiB + loop.log 12.41 MiB + inbox 0.34 MB + host_metrics.db ~20 KB |
| `track/`（仓库） | 32 MB | 含 `track/ledger.db` 31 MB |
| 仓库合计 | 74 MB | tests 5.0 MB、xys_superagent 2.1 MB、docs 88 KB |
| `C:/Users/45140/OneDrive/Desktop/项目/中台` | 48 MB | 含 `ops.db` 48,881,664 B（46.6 MiB） |
| WSL `/root/code` | 18 GB | AIwiki2.0 9.5G、memory-bridge 4.1G、deepseek-harness 2.0G、vrs-cot-harness 906M |
| WSL `/root/.cache` | 9.4 GB | 缓存，可清理候选 |
| WSL `/root/.local` | 2.6 GB | Python/用户工具安装 |
| WSL `/root/.dsh` | 1.1 GB | 会话/工具数据 |
| WSL `/root/.codex` | 不存在 | 本机无此目录 |

## 5. 其它组件（谁在跑、占多少）

| 组件 | 进程/PID | RSS | CPU | 备注 |
|---|---|---:|---:|---|
| contactor (`:8791`) | `python.exe -m contactor.cli -c .../contactor/config.yaml serve` pid 146804 | 20.2–89.8 MB（多次快照 20.2/65.8/89.8） | 36.6–38.9% | 监听 127.0.0.1:8791；tasks.db 336.6 MB + WAL 40 MB；另有 `pythonw .../contactor/watchdog.py` pid 29848 1.9 MB |
| AIO | `python.exe -m app.main --serve --encoder hashing --skills-dir data/skills ...` pid 161868、135876 | 3.4 + 0.2 MB | 0.0% | 常驻但当前极轻 |
| SwarmCore / swarm MCP | `node.exe D:/code/swarmcore-task/swarm_mcp_live.mjs` pid 159732、160832 | 3.1 + 1.3 MB | 0.0% | 两个 node 进程；WSL 内还有 `node --import tsx/esm apps/cli/src/bin.ts --profile acp` 280.8 MB 和 `pnpm dsh --profile acp` 125.8 MB（acp/dsh 会话侧） |
| bb6 | 未发现运行中进程 | - | - | 按 cmdline/进程名扫描未匹配 |
| tuitionflow | 未发现运行中进程 | - | - | 按 cmdline/进程名扫描未匹配 |
| Hermes gateway（Windows） | `pythonw.exe -m hermes_cli.main gateway run` pid 174136；launcher pid 17992 | 18.9–20.4 MB（pid 17992 ~0 MB） | 1.4% | 另有 `hermes-gateway-guard.ps1` PowerShell pid 171592 79.4 MB、`wscript.exe run-hidden.vbs` pid 172704 26.3 MB；`hermes/state.db` 2.25 GB |
| Hermes/WSL gateway | `python3 gateway.py` pid 3072114 | 37.9 MB | 0.0% | 监听 8800，根路径返回 `{"error":{"message":"not found"}}` |
| superagent loop | `pythonw.exe -m xys_superagent.app.cli run -c prod/config.toml` pid 152540 | 14.8–25.9 MB（快照 15.9） | 15–24% | 另有 `sa_daemon.py` pid 162084 ~0 MB；本次只读数、未重启 |
| WSL pi 子任务 | `wsl.exe ... pi-cli.sh ...`（Windows 侧） + WSL `pi.real` | Windows 4.2–8.1 MB；WSL 113.2 MB（本审计自身） | 0–2.8% | 每次 pi 任务临时拉起，任务结束应释放 |
| 其它常驻 | seekdb 250.9 MB、dockerd 103.5 MB、containerd 67.7 MB、postgres 31.4 MB | - | - | WSL 侧服务 |

端口快照：8791 contactor、7890 FlClash、8080 pid 119996、8788 pid 13528；WSL 内 8800 gateway、5432 postgres。

## 6. 结论表（按影响排序）

| 问题 | 证据数字 | 日常影响 | 建议（已修/可修/要动 contactor） |
|---|---|---|---|
| ① loop 每拍对全部活跃票 probe，`tasks/get` 返回完整 artifacts | 62 张有 assignment 的票；等待复核 51 张占 157.82 MB；活跃 artifacts 总计 158.36 MB/pass；5 张 top-heavy 样本 RPC 94.3 MB / 2.20 s；3.7s 中位拍 ≈2.5 GB/分钟传输解析；contactor CPU 38.9%、loop CPU 23.9% | loop 从配置 2s 变 3.7–8s 一拍；内存分配/压缩、CPU 和 WAL 持续走高 | **已修（本仓库）**：`app/loop.py::_collect` 跳过已 READY 且无后台/无待答问题的 waiting_review 票；51/62 不再 probe，单拍 payload 158.36→**0.54 MB**（-99.7%）。**要动 contactor**：`tasks/get` 增加字段/长度选择或只回摘要，别回整段 artifacts；contactor 侧限制单 task artifacts 体积 |
| ② Windows 内存长期 92–94% | used 14,438–14,655 / 15,688 MB（93.1% 快照）；MemCompression 1374.1 MB，vmmemWSL 793.1 MB，FlClash 132.8 MB，ChatGPT×3 180.5 MB，QQ 88.4 MB，MsMpEng 115.9 MB，contactor 65.8 MB，loop 15.9 MB，Hermes 18.9 MB | 可用内存不足导致压缩/换页风险，系统整体变慢；meshPA 常驻约 108 MB（0.7%），probe 瞬时分配是额外压力 | **已修**：等待复核票不再重复拉取 158 MB artifacts，直接减少瞬时分配与解析。**可修（运维）**：关闭闲置 ChatGPT/FlClash/QQ 等非必要程序，或为 WSL 设内存上限；不用重启 loop 也可先观察下一轮采样。**要动 contactor**：任务返回瘦身（同上） |
| ③ loop pass 实际中位数 3.7s（配置 2s）、繁忙 7–8s | pass 间隔 n=13,068：min 2.6s / median 3.7s / p90 6.7s / max 1644.4s；尾部 10 拍 7–8s；`reports=60`/pass；`blocked_report` 45,875 条（77%），`pass` 13,131 条 | 事件响应/状态刷新延迟约 2 倍；写放大使 `prod/` 达 34 MB（ledger 15.6 MB + WAL 5.3 MB） | **已修**：probe 跳过 waiting_review（预期 pass 回到接近 2s，需重启 loop 后验证；本任务未重启）。**可修**：`blocked_report` 同 key/reason 变化才落库、合并重复 pass/batch；本轮未改，列后续项。**要动 contactor**：降低 `tasks/get` 序列化/传输成本 |
| ④ `tasks.db` artifacts 膨胀 | tasks 850 张，artifacts 总 300,654,726 B（286.73 MiB）；单张最大 34.45 MB；`tasks.db` 336.6 MB + WAL 40.1 MB =376.7 MB（目录 360 MiB） | C 盘被占 360 MiB，contactor 每次读完整 task 更慢；备份/压缩压力 | **要动 contactor**：历史 task artifacts 归档/裁剪、限制单 task artifacts 大小、`tasks/get` 支持字段选择/摘要。**已修（本仓库）**：等待复核票不再读取这些大包 |
| ⑤ C 盘 97% 满（剩 16 GB） | C: 485G/501G；`AppData/Local/hermes` 3.8 GiB（state.db 2.25 GB + cache 496M + tmp 290M + skills 212M + profiles 102M）；contactor 360 MiB；中台 ops.db 48.9 MB | C 盘写满会影响 Windows 更新、日志、SQLite 写入 | **可修（运维/用户）**：清理 hermes cache/tmp（~786 MB）、旧 config 备份、归档 contactor artifacts；不要动 `prod/ledger.db`；本次未做破坏性清理 |
| ⑥ Hermes `state.db` 2.25 GB 与大缓存 | `state.db` 2,253,557,760 B（2.10 GiB，41 表）；hermes 目录 3.8 GiB；Windows gateway RSS 18.9–20.4 MB + guard PowerShell 79.4 MB + wscript 26.3 MB | 磁盘占用、启动/查询变慢；两套 gateway（Windows 18.9 MB + WSL 37.9 MB）同时在跑 | **可修（运维/用户）**：评估 `state.db` 归档/压缩、停用冗余 gateway 或清理 cache/skills；不在本仓库边界，未改 |
| ⑦ WSL 体积与内存 | WSL 内存 1491/4915 MB，swap 0/4096；`/root/code` 18 GB（AIwiki 9.5G、memory-bridge 4.1G、deepseek-harness 2.0G）、`/root/.cache` 9.4G、`.local` 2.6G、`.dsh` 1.1G；`vmmemWSL` 793 MB | WSL 磁盘/内存占用；C 盘/D 盘之外的宿主内存压缩压力 | **可修（运维/用户）**：清理 `/root/.cache` 与旧 repo；评估 `wsl --shutdown` 释放 vmmem（会中断 WSL 服务，本次未执行） |
| ⑧ 核显 GPU 采样慢且易超时 | `Get-Counter` 原始 3.27s；`sample_host(gpu=True)` 3.41–6.36s；14 次样本 6 次 5s 超时返回 None；`gpu=false` 仅 0.08–0.10s | 默认 30s 一次采样，单次可能给 loop 增加 0–5s；不设开关会放大慢拍 | **已修**：独立 `host_metrics.db`、30s 节流、5s 超时失败变 None、异常不打断 pass、7 天保留、`gpu` 可配置；**可修**：如本机 GPU 计数持续慢，在 `[metrics]` 设 `gpu=false`，或后续把采样移到后台线程 |
| ⑨ `prod/` 日志/ledger 长期增长 | `prod/` 34 MB：ledger 15.6 MB + WAL 5.3 MB + loop.log 13.0 MB；`track/ledger.db` 31 MB；records 59.7k 中 45.9k 是 blocked_report | 目前不是 C 盘满的主因，但按轮询持续写 WAL/日志会累积 | **已修**：宿主采样不写 ledger；`host_metrics.db` 只保留 7 天。**可修**：为 loop.log 做轮转；合并 blocked_report/pass 重复记录；把 track/ledger 归档。**要动 contactor**：减少每次 probe 触发的 report/blocked 记录频次 |

## 7. 本仓库已修项与测试

1. **新增 `xys_superagent/adapters/host_stats.py`**（放 adapters 的理由：系统/PS 调用属于外部适配器，不污染 core 领域模型；且不 import 其它 adapter，满足 `scripts/check_layering.py` 的 NO_SIBLINGS）。
   - `sample_host()`：psutil 可选（无 psutil 返回 `None`，WSL 下实测不炸）；CPU 预热一次后 `cpu_percent(interval=None)`；内存 `virtual_memory()`；GPU 走 PowerShell `Get-Counter` + 5s 超时，失败 `gpu_pct=None`；`procs` 可选只匹配 python/pythonw/node/vmmem 候选（避免全量 `cmdline` 的 6s 开销）。
   - GPU 聚合口径：按 `(pid, engtype)` 求和得到总量（与 `Measure-Object -Sum` 一致），另按原始 instance 名取 top 3；文档和代码注释均写明“多引擎求和可超过 100%”。
   - `HostMetricsStore`：独立 SQLite，默认 `prod/host_metrics.db`，表结构严格为 `host_sample(ts REAL PRIMARY KEY, cpu_pct REAL, mem_pct REAL, mem_used_mb REAL, mem_total_mb REAL, gpu_pct REAL, gpu_top TEXT, procs TEXT)`，每次写 `DELETE FROM host_sample WHERE ts < now-7d`；`load_host_samples` 只读打开（WSL 上 D 盘 `mode=ro` 失败时回退到临时目录副本，不写原库）。
2. **`app/build.py`**：新增 `MetricsOptions` / `read_metrics`，默认 `db=prod/host_metrics.db`、`gpu=true`、`sample_interval_s=30`、`retention_days=7`、`enabled=true`；`App.metrics` 供 loop 使用；`prod/config.toml` 增加 `[metrics]` 配置段。
3. **`app/loop.py`**：在 `pass_once` 第 9 步调用 `_sample_host(now)`，严格按 `sample_interval_s` 节流，整个采样+落库+告警包在 `try/except` 中，绝不打断 pass；不写 ledger 的 host_sample。
   - **阈值通知选择**：选“在 ledger 记一条确定性 `host_pressure` record”，未接 `[notify]` outbox/QQ。理由：避免把宿主压力和工单状态通知耦合、避免 QQ 重复打扰；key 为 `host_pressure:<metric>:<episode_start_ms>`，连续 ≥2 次 `mem_pct > 90` 或 `gpu_pct > 90` 触发，同一 episode 去重，回落（≤90）才复位，下一次再连续 2 次才产生新 key。
   - **probe 跳过**：`_collect` 对 `last_report.status == ready`、`assignment_done`、`background_running` 为假、`pending_question` 为空的 ticket 不再 probe；生产快照精确命中 51/62 张，payload 158.36 MB → 0.54 MB。后台任务（`background_running=True`）仍继续 probe，保持可观察性。
4. **`app/cli.py`**：新增 `host` 子命令（`-c/--config`、`--limit` 默认 30、`--json` 输出数组），默认打印最近 N 条 + 一行“当前”快照；只读打开历史库，`sample_host` 不可用时打印 `(unavailable)` 并返回 0。
5. **`tests/test_a45_host_stats.py`**：12 个测试，全部注入 fake psutil/popen，不依赖真实 GPU：GPU 行解析/top3/聚合、sample_host 字段/procs、GPU 关闭与超时/缺 psutil、schema 往返、7 天边界与清理、只读+缺失库、配置默认/校验、CLI JSON/文本结构、loop 采样节流与异常隔离、host_pressure 边沿触发/回落复位、waiting_review 跳过 probe、background_running 仍 probe。
6. **未改/后续项**：没有重启任何现有进程（所以生产 loop 的期望提速需下次重启后看；当前 loop 进程仍按旧代码 probe）；没有改 `core/stage.py`；没有改 contactor/AIO；没有做 `blocked_report` 去重、loop.log 轮转、`tasks/get` 摘要能力（前两项可在本仓库后续修，最后一项需 contactor）；没有做 C 盘/hermes/WSL 的破坏性清理。GPU 采样在 `gpu=true` 时仍有 0–5s 阻塞风险，可按配置关闭。

## 附：Part A 语义说明（实现口径）

- CPU 预热：模块加载时若 psutil 可用，调用一次 `psutil.cpu_percent(interval=None)`；之后每次采样都非阻塞读取。
- GPU 失败：PowerShell 不存在、超时、返回非 0、输出为空/解析失败 → `gpu_pct=None`、`gpu_engine_top=[]`；其它 CPU/内存字段照常返回。
- 存储隔离：`host_sample` 与 ledger 的 `records`/`tickets` 完全分开，测试断言 `host_metrics.db` 中没有 `records` 表。
- 保留期：每次 `record` 使用本次 `now`（由 App 注入的 clock）删除 `ts < now - retention_days*86400`，边界 `ts == cutoff` 保留。
