"""L5 ★ 全项目唯一 new 对象的地方。"""
from __future__ import annotations
from .config import Config, AgentSpec
from .backends.acp import AcpBackend
from .stores.sqlite_store import SqliteTaskStore
from .runtime.dispatcher import Dispatcher
from .runtime.registry import CardRegistry
from .runtime.shards import ShardedRunner
from .transport.http_jsonrpc import EventBus, build_app
from .ports import AgentBackend, TaskStore, EventSink
from .server import A2AServer
from .domain.models import AgentCard, Skill


def _skills_of(spec: AgentSpec) -> list[Skill]:
    return [Skill(**s.model_dump()) for s in spec.skills]


def make_backend(name: str, spec: AgentSpec) -> AgentBackend:
    if spec.kind == "acp":
        return AcpBackend(name, spec.command, spec.cwd,
                          workspace=spec.workspace, card_override=spec.card_override,
                          description=spec.description, skills=_skills_of(spec),
                          mode=spec.mode)
    if spec.kind == "acp_http":
        # ★ 又是同一个 ACP —— 只是传输换成 HTTP/SSE。
        #   「协议」在 backends/acp.py，「传输」在 backends/acp_http.py，
        #   两边互相不认识，由【这里】把它们接起来（backends/ 内部不许互相
        #   import，见 tests/test_layering.py 规则④；而装配点是允许知道全部的）。
        # ★★ `AcpBackend` 已经在模块顶部 import 过了 —— 这里**不要再 import 一次**。
        #   Python 的规则是：函数体里只要有 `import`，那个名字整个函数内都算**局部变量**，
        #   于是上面 `kind == "acp"` 那支用到的模块级 `AcpBackend` 会变成"未赋值的局部变量"，
        #   抛 `UnboundLocalError` —— 而且只在配置里存在 acp agent 时才炸，像"桥无缘无故起不来"。
        from .backends.acp_http import AcpHttpSession
        return AcpBackend(
            name, command=None,
            workspace=spec.workspace, card_override=spec.card_override,
            description=spec.description, skills=_skills_of(spec),
            mode=spec.mode,
            session_factory=lambda: AcpHttpSession(
                name, spec.endpoint,
                auth_token=spec.auth_token,
                client_capabilities=spec.client_capabilities,
                connect_timeout_s=spec.connect_timeout_s))
    if spec.kind == "http_api":
        from .backends.http_api import HttpApiBackend
        return HttpApiBackend(name, spec.base_url, spec.card_override)
    if spec.kind == "subprocess_cli":
        from .backends.subprocess_cli import SubprocessCliBackend
        return SubprocessCliBackend(
            name, spec.command, cwd=spec.cwd, workspace=spec.workspace,
            timeout_s=spec.timeout_s or 1800,
            prompt_via=spec.prompt_via, prompt_flag=spec.prompt_flag,
            card_override=spec.card_override,
            description=spec.description, skills=_skills_of(spec))
    raise ValueError(f"unknown backend kind: {spec.kind}")


def build(config: Config, logger=None):
    store: TaskStore = SqliteTaskStore(config.db_path)
    backends = {n: make_backend(n, s) for n, s in config.agents.items() if s.enabled}
    registry = CardRegistry(config.cards_dir)
    shards = ShardedRunner(config.agent_concurrency)
    bus = EventBus()
    dispatcher = Dispatcher(store=store, backends=backends, registry=registry,
                            shards=shards, sink=bus, config=config, logger=logger)

    # ★ 装配后立刻自检 —— 注错实现要在这里炸，不要等运行时
    assert isinstance(store, TaskStore), "store 没实现 TaskStore"
    for n, b in backends.items():
        assert isinstance(b, AgentBackend), f"{n} 没实现 AgentBackend"
    assert isinstance(bus, EventSink), "sink 没实现 EventSink"

    self_card = AgentCard(
        name=config.self_name,
        description="本机 agent 之间的 A2A 互操作桥",
        url=f"http://{config.bind_host}:{config.bind_port}",
        version="0.1.0",
        capabilities={"streaming": True, "inputRequired": True,
                      "contentVerified": False},
        # ★ 桥自己的 skills = 它真的提供的【业务能力】，不是"委托给 X"这种名字粒度
        skills=[Skill(id="delegate", name="把任务委托给本机另一个 agent",
                      description="按目标 agent 的名字或能力派活，"
                                  "支持中断放行、幂等重发、流式查看",
                      tags=["delegation", "multi-agent"],
                      examples=["让 dsh 在沙箱里跑一段代码",
                                "让另一个 agent 独立看一遍这段推理"])])

    def app_factory():
        return build_app(dispatcher=dispatcher, bus=bus, self_card=self_card,
                         agents=list(backends), registry=registry)

    return A2AServer(dispatcher=dispatcher, registry=registry, self_card=self_card,
                     bus=bus, config=config, app_factory=app_factory, logger=logger)
