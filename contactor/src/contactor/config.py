"""配置。★ 唯一允许出现 agent 名字字面量的地方。"""
from __future__ import annotations
import os
from typing import Any, Literal
import yaml
from pydantic import BaseModel, Field

HOME = os.path.expandvars(r"%LOCALAPPDATA%\contactor")


class SkillSpec(BaseModel):
    """★ 业务能力，不是函数名（lec14 教案 5.3）。

    反例（本桥原来就是这么干的）：
        skills: [{id: "dsh", name: "dsh", description: "委托给 dsh"}]
    —— 这是【名字粒度】不是【业务能力粒度】。后果：编排器无法判断"适不适合接这个活"，
       而且暴露了内部实现（对方内部是黑盒是设计意图，不是缺陷）。

    正例：
        skills: [{id: "code-refactor", name: "代码重构",
                  description: "在仓库内做多文件重构并跑测试",
                  examples: ["把 X 模块从 A 框架迁到 B"]}]
    """
    id: str
    name: str
    description: str = ""
    tags: list[str] = Field(default_factory=list)
    examples: list[str] = Field(default_factory=list)


class AgentSpec(BaseModel):
    kind: Literal["acp", "acp_http", "http_api", "subprocess_cli"]
    description: str = ""                 # 名片上的 description（人看的）
    skills: list[SkillSpec] = Field(default_factory=list)   # ★ 业务能力清单
    command: list[str] | None = None
    cwd: str | None = None
    workspace: str | None = None          # 传给 agent 的工作目录（可能和 cwd 不同）
    base_url: str | None = None
    card_override: dict[str, Any] | None = None
    enabled: bool = True
    # ── 只对 kind=acp 有意义 ─────────────────────────────────
    #: ★★ 会话模式。**无人桥必须设它** —— ACP 默认模式 "default" 对应
    #: 编辑审批 policy = "ask"：每一次写文件都等人放行，而桥那头的会话
    #: **没有交互客户端**，于是任务永久停在 working（实测：交付请求发出去后
    #: 卡了 16 分钟没动）。
    #:   · `accept_edits` → policy `workspace_session`：**只**放行工作目录内的改动（最小授权）
    #:   · `dont_ask`     → policy `session`：本次会话一律放行
    #:   · 不填 = 不设，保持 agent 自己的默认（有人盯着的场合用）
    #: ★ 由 `backends/acp.py` 在 `session/new` 之后用 `session/set_mode` 设上。
    #: `kind=acp_http` 同样用它（WorkBuddy 那侧取值：acceptEdits / plan / auto /
    #: dontAsk / bypassPermissions / fullAccess / delegate，见 acp_http.py 文件头）。
    mode: str | None = None
    # ── 只对 kind=acp_http 有意义（ACP 跑在 HTTP/SSE 上）──────
    #: ACP 服务端根地址，如 `http://127.0.0.1:18812`（`codebuddy --serve --port 18812`）。
    #: ⚠️ 一个服务端实例只允许一个 ACP 客户端连接：别和 WorkBuddy 桌面抢同一个实例，
    #:    单独起一个端口给它。
    endpoint: str | None = None
    #: `--serve` 生成的接入密码。回环地址（127.0.0.1）可省 —— 实测服务端对回环
    #: 放行鉴权；非回环则必须填。
    auth_token: str | None = None
    #: initialize 的 clientCapabilities 原样覆盖。★ 各 agent 形状【不一样】：
    #:   WorkBuddy：{"fs": {}, "terminal": true}（fs 对象、terminal 布尔）
    #:   dsh/Hermes：{"fs": {}, "terminal": {}}（都是对象）
    #: 不填 = 按 WorkBuddy 那份（见 acp_http.WORKBUDDY_CAPABILITIES）。
    client_capabilities: dict[str, Any] | None = None
    #: 建连与长连接的超时。**不作用于 session/prompt** —— 长任务不设超时。
    connect_timeout_s: float = 15.0
    # ── 只对 kind=subprocess_cli 有意义 ──────────────────────
    timeout_s: int | None = None              # 不填用 Config.task_timeout_s
    prompt_via: Literal["stdin", "arg"] = "stdin"
    #   stdin : 把 prompt 喂进标准输入（规格默认）
    #   arg   : 把 prompt 当命令行参数追加（codex exec / claude -p 这类）
    prompt_flag: list[str] = Field(default_factory=list)
    #   arg 模式下插在 prompt 前面的固定参数，如 ["exec"] 或 ["-p"]


class Config(BaseModel):
    bind_host: str = "127.0.0.1"
    bind_port: int = 8791
    self_name: str = "contactor"
    cards_dir: str = os.path.join(HOME, "cards")
    db_path: str = os.path.join(HOME, "tasks.db")
    workspace_root: str = os.path.join(HOME, "workspace")
    agents: dict[str, AgentSpec] = Field(default_factory=dict)
    agent_concurrency: dict[str, int] = Field(default_factory=dict)
    task_timeout_s: int = 1800
    max_delegation_depth: int = 3
    acp_noise_limit: int = 50

    # ★★ 闸门（2026-12-21）：message/send 必须带 ticketId，且该票在 superagent 账本里
    #    存在、未关。没有 ticketId 的调用一律拒（-32010 ticket_required）——contactor 不能
    #    单独被用，必须由 superagent 建票之后才执行。
    require_ticket: bool = False
    superagent_ledger: str = ""

    # ★ 是否把「需要拍板时怎么标」的契约追加到出站 prompt 末尾。
    #   关掉的话 agent 就不知道有这个标记 —— 那 decisions.py 那套就没有读者。
    append_decision_contract: bool = True

    @classmethod
    def load(cls, path: str) -> "Config":
        raw = yaml.safe_load(io_open(path)) or {}
        return cls(**raw)


def io_open(path: str):
    import io
    return io.open(path, encoding="utf-8")
