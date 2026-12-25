# All_in_one_mcp

**边界声明（第一屏）**

- **不裁剪结果**：`call` 返回工具原始输出；大小、落盘、spill 由宿主和 agent 自己处理。
- **不鉴权**：凭据、沙箱、权限由各外部工具自己负责。
- **不编排**：不规划任务、不替 agent 决定该不该用工具；只回答“有没有这个能力”和“把这次调用送出去”。

一个无模型的“假身份”：池子里同时收 **tool** 与 **skill**，对外只暴露 `search` / `call` 两个 MCP 工具。
检索链路零生成模型：查询描述由调用方自己写，服务端不改写、不做意图猜测。

## 快速开始

```bash
cd /mnt/c/Users/45140/OneDrive/Desktop/code/All_in_one_mcp
python -m app.main --dry-run              # 打印两个工具定义 + catalog 统计
python -m app.main --search "把 PDF 表格转成 csv"
python -m app.main --call tool:echo --args '{"text":"hello"}'
python -m app.main --serve                 # stdio MCP server
```

在装有依赖的解释器上运行（本机是 Windows Python 3.12；`mcp` / `numpy` / `jieba` / `rank_bm25` / `PyYAML` 已装）。

## 挂载到 MCP 客户端

```json
{
  "mcpServers": {
    "all-in-one": {
      "command": "C:\\Users\\45140\\AppData\\Local\\Programs\\Python\\Python312\\python.exe",
      "args": ["-m", "app.main", "--serve"],
      "cwd": "C:\\Users\\45140\\OneDrive\\Desktop\\code\\All_in_one_mcp",
      "env": { "PYTHONIOENCODING": "utf-8" }
    }
  }
}
```

启动时加载本地 `bge-small-zh-v1.5`（约 20 s）；模型不可用时自动退化为确定性 hashing 编码器。
想跳过模型加载可加 `--encoder hashing` 或设 `AIMCP_ENCODER=hashing`。

## 数据与索引

- 真源：`data/catalog.jsonl`，一行一条，`id` 用 `tool:` / `skill:` 前缀区分。
- 重新生成：`python -m ingest.skills --out data/catalog.jsonl`（只读扫描
  `C:\Users\45140\AppData\Local\hermes\skills` 的 283 个 SKILL.md，不会写回）。
- 检索：dense（numpy 余弦，≤1000 条暴力扫）+ BM25 → RRF → `kind_weight` → 三态 `ok/partial/none`。
- skill 只索引 `name/description/use_when`；正文只在 `call("skill:x")` 时加载，`file_path` 做前缀校验。

## v0 已接通的执行入口

| 条目 | 适配器 | 说明 |
|---|---|---|
| `tool:echo` | `cli` | argv 数组，无 shell 拼接；原样回显 |
| `tool:demo.echo` | `mcp_stdio` | 起本地 stdio 子进程、握手、调用 |
| `tool:demo.word_count` | `mcp_stdio` | 同一子进程服务的能力 |

其它 catalog 条目（`pdf.*` / `csv.*` / `asr.*` 等）是能力记录，其外部服务未随 v0 启动；
`call` 会返回 `EXEC_FAILED`（`stage=connect`），不影响其它条目。接真服务时只改对应 `exec_ref`，
检索层与契约层不动。

## 测试与验收

```bash
python -m pytest tests/ -q
python bench/tokens.py
```

`bench/tokens.py` 用本地 bge tokenizer 计 `search` 回包 token，超 400 直接退出码 1。
