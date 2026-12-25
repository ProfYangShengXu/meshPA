"""★ acp_http backend 的【行为测试】—— 用假 ACP-over-HTTP 服务端跑全链路。

为什么必须这么测：这条 backend 的关键全在【线缆】上 —— SSE 怎么分帧、
一次 POST 一条流、通知与最终响应同流、长连接收反向请求、裸响应回裁决。
这些**没法用源码字符串断言证明**（本项目已经栽过一次：上一版对增量推送的
全部覆盖就是一句 `assert "append=not first_flush" in src`）。

★ 为什么服务端是"真监听一个端口"的，而不是 `httpx.ASGITransport`：
  ASGITransport 会 `await self.app(...)` 把**整个响应体收进 list 才返回**
  （httpx 0.28 `_transports/asgi.py:170,185`）—— 它**不流式**。
  而这条传输的要点恰恰是"一条不结束的 SSE 长连接"，在 ASGITransport 下
  客户端永远拿不到响应对象。所以要真 socket。（这个坑实测踩到了。）

⚠️ 边界（别自欺）：假服务端是**我按 2026-10-15 实测形状写的**。
   它证明的是「本 backend 与【这份线缆约定】相符」，
   **不等于**「与真实 codebuddy 的行为完全一致」。
   与真机的一致性只能靠真机实测（脚本见仓库外的 `acp_http_probe2.py`）。
"""
from __future__ import annotations
import asyncio, contextlib, json, pathlib, sys
sys.path.insert(0, str(pathlib.Path(__file__).parents[1] / "src"))

import httpx
import pytest
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from contactor.backends.acp import AcpBackend
from contactor.backends.acp_http import AcpHttpSession
from contactor.config import AgentSpec
from contactor.domain.errors import BackendFailure
from contactor.domain.models import Message, Part, Task, TaskState
from contactor.ports import AgentBackend
from contactor.wiring import make_backend

SID = "sid-1"
_STOP = object()


def _sse(obj: dict) -> str:
    """★ 实测形状：`event: message` + 一行 `data:` + 空行分帧。"""
    return f"event: message\ndata: {json.dumps(obj, ensure_ascii=False)}\n\n"


@contextlib.asynccontextmanager
async def _live(app: FastAPI):
    """真开一个 uvicorn（理由见文件头）。"""
    cfg = uvicorn.Config(app, host="127.0.0.1", port=0,
                         log_level="warning", access_log=False, lifespan="off")
    srv = uvicorn.Server(cfg)
    task = asyncio.create_task(srv.serve())
    try:
        for _ in range(800):
            if srv.started:
                break
            if task.done():
                task.result()          # 起不来就把异常抛出来，别让它变成超时
            await asyncio.sleep(0.01)
        else:
            raise RuntimeError("uvicorn 没起来")
        port = srv.servers[0].sockets[0].getsockname()[1]
        yield f"http://127.0.0.1:{port}"
    finally:
        srv.should_exit = True
        try:
            await asyncio.wait_for(task, timeout=5)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            task.cancel()


class FakeAcpHttpServer:
    """按实测形状写的假 ACP 服务端 —— 同时是【线缆约定的可执行文档】。"""

    def __init__(self, *, permission_on_prompt: bool = False):
        self.connection_id = "cid-test"
        self.session_token = "tok-test"
        self.permission_on_prompt = permission_on_prompt
        self.posts: list[dict] = []
        self.capabilities = None
        self.set_modes: list[str] = []
        self.prompts: list[dict] = []
        self.permission_answers: list[dict] = []
        self.standalone_opened = 0
        self.deleted = 0
        self._standalone_q: asyncio.Queue | None = None
        self._perm_futures: dict = {}
        self.app = self._build()

    # ── 约束检查（把实测的两个硬约束钉住）─────────────────────
    @staticmethod
    def _check(request: Request) -> JSONResponse | None:
        if "text/event-stream" not in (request.headers.get("accept") or ""):
            return JSONResponse(
                {"jsonrpc": "2.0", "error": {"code": -32000, "message":
                 "Not Acceptable: Client must accept text/event-stream"},
                 "id": None}, status_code=406)
        if not request.headers.get("acp-connection-id"):
            return JSONResponse(
                {"jsonrpc": "2.0", "error": {"code": -32000, "message":
                 "Missing acp-connection-id header"}, "id": None}, status_code=400)
        return None

    def _once(self, obj: dict) -> StreamingResponse:
        async def gen():
            yield _sse(obj)
        return StreamingResponse(gen(), media_type="text/event-stream")

    def _build(self) -> FastAPI:
        app = FastAPI()

        @app.post("/api/v1/acp/connect")
        async def connect():
            return {"connectionId": self.connection_id,
                    "sessionToken": self.session_token}

        @app.get("/api/v1/acp")
        async def standalone(request: Request):
            bad = self._check(request)
            if bad:
                return bad
            q: asyncio.Queue = asyncio.Queue()
            self._standalone_q = q
            self.standalone_opened += 1

            async def gen():
                yield ":ok\n\n"                       # 实测：先一个 :ok
                while True:
                    msg = await q.get()
                    if msg is _STOP:
                        return
                    yield _sse(msg)
            return StreamingResponse(gen(), media_type="text/event-stream")

        @app.delete("/api/v1/acp")
        async def drop(request: Request):
            self.deleted += 1
            if self._standalone_q is not None:
                await self._standalone_q.put(_STOP)
            return Response(status_code=204)

        @app.post("/api/v1/acp")
        async def rpc(request: Request):
            bad = self._check(request)
            if bad:
                return bad
            body = await request.json()
            self.posts.append({"headers": dict(request.headers), "body": body})

            # ★ 裸 JSON-RPC 响应（有 id、无 method）= 客户端在回裁决
            if "method" not in body:
                self.permission_answers.append(body)
                fut = self._perm_futures.pop(body.get("id"), None)
                if fut is not None and not fut.done():
                    fut.set_result(body)
                return Response(status_code=204)

            m, rid = body["method"], body["id"]

            if m == "initialize":
                self.capabilities = (body["params"] or {}).get("clientCapabilities")
                return self._once({"jsonrpc": "2.0", "id": rid, "result": {
                    "protocolVersion": 1, "agentCapabilities": {}}})

            if m == "session/new":
                async def gen_new():
                    # ★ 实测：这条流里【先】是 config_option_update 通知，
                    #   然后才是这条请求自己的 result —— 两者同流。
                    yield _sse({"jsonrpc": "2.0", "method": "session/update",
                                "params": {"sessionId": SID, "update": {
                                    "sessionUpdate": "config_option_update",
                                    "configOptions": [{"type": "select", "id": "mode",
                                                       "currentValue": "default"}]}}})
                    yield _sse({"jsonrpc": "2.0", "id": rid, "result": {
                        "sessionId": SID, "configOptions": [{"id": "mode"}]}})
                return StreamingResponse(gen_new(), media_type="text/event-stream")

            if m == "session/set_mode":
                self.set_modes.append((body["params"] or {}).get("modeId"))
                return self._once({"jsonrpc": "2.0", "id": rid, "result": {}})

            if m == "session/prompt":
                self.prompts.append(body["params"])

                async def gen_prompt():
                    if self.permission_on_prompt:
                        # ★ 反向请求走【长连接】，不走这条流
                        fut = asyncio.get_running_loop().create_future()
                        self._perm_futures["perm-1"] = fut
                        await self._standalone_q.put({
                            "jsonrpc": "2.0", "id": "perm-1",
                            "method": "session/request_permission",
                            "params": {"sessionId": SID,
                                       "options": [{"kind": "allow", "name": "Yes",
                                                    "optionId": "allow_once"},
                                                   {"kind": "reject", "name": "No",
                                                    "optionId": "reject_once"}],
                                       "toolCall": {"title": "写文件 a.txt"}}})
                        await fut                   # 等客户端 POST 裸响应回来
                    for t in ("你好", "，答案是", "2"):
                        yield _sse({"jsonrpc": "2.0", "method": "session/update",
                                    "params": {"sessionId": SID, "update": {
                                        "sessionUpdate": "agent_message_chunk",
                                        "content": {"type": "text", "text": t}}}})
                    yield _sse({"jsonrpc": "2.0", "method": "session/update",
                                "params": {"sessionId": SID, "update": {
                                    "sessionUpdate": "agent_thought_chunk",
                                    "content": {"type": "text", "text": "我在想"}}}})
                    yield _sse({"jsonrpc": "2.0", "id": rid,
                                "result": {"stopReason": "end_turn"}})
                return StreamingResponse(gen_prompt(), media_type="text/event-stream")

            return self._once({"jsonrpc": "2.0", "id": rid, "error": {
                "code": -32601, "message": f"no such method: {m}"}})

        return app


class Ctx:
    def __init__(self, cid="ctx-1"):
        self._cid = cid
    @property
    def workspace(self): return "C:/tmp"
    @property
    def contextId(self): return self._cid
    def log(self, msg): pass


def _user(text: str) -> Message:
    return Message(role="user", messageId="m1", parts=[Part(kind="text", text=text)])


async def _wait(pred, timeout=5.0, step=0.01):
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while loop.time() < end:
        if pred():
            return True
        await asyncio.sleep(step)
    return False


def _backend(endpoint: str, **kw) -> AcpBackend:
    """按 `wiring.make_backend` 的同一种接法组装：协议在 acp，传输在 acp_http。"""
    return AcpBackend(
        "wb", command=None, mode="acceptEdits", workspace="C:/tmp",
        description="WorkBuddy（本机 codebuddy --serve）", skills=[],
        session_factory=lambda: AcpHttpSession("wb", endpoint, **kw))


def _texts(evs) -> str:
    return "".join(p.text or "" for e in evs if e.kind == "artifact"
                   for p in e.artifact.parts if p.kind == "text")


# ══════════════════════════════════════════════════════════════════
# 主链路
# ══════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_prompt_flow_over_http():
    """建连 → initialize → session/new → set_mode → prompt 的完整一路。

    ★ 同时是【整轮通知与响应一次性到达时不许丢 update】的回归测试：
      假服务端一瞬间把 3 段正文 + 思考 + 最终响应写进同一条流。
      修之前 `_consume` 只看 `fut.done()`，处理完第一段就跳出、
      只会拿到"你好"（真机上也一样：WorkBuddy 就是把整轮一口气写进一条流）。
    """
    srv = FakeAcpHttpServer()
    async with _live(srv.app) as base:
        be = _backend(base)
        await be._ensure()
        # 长连接是并发开的（不阻塞 initialize），所以等它而不是即时断言
        assert await _wait(lambda: be._sess.standalone_ok), \
            "客户端应当主动开长连接（放行请求只从它回来）"

        t = Task(taskId="t1", contextId="c1", agent="wb")
        evs = [e async for e in be.submit(t, _user("随便问个问题"), Ctx())]

        # ① capabilities 必须是【混合类型】那份 —— 传错了对面直接 -32602
        assert srv.capabilities == {"fs": {}, "terminal": True}, \
            f"clientCapabilities 形状不对：{srv.capabilities}"

        # ② 无人桥必须把权限模式设上（不设，写操作会永久等人放行）
        assert srv.set_modes == ["acceptEdits"]

        # ③ 三段正文一段都不能少
        assert _texts(evs) == "你好，答案是2", f"丢了 update，只拿到：{_texts(evs)!r}"

        # ④ 思路进 data part，不在正文里重复
        data = [p for e in evs if e.kind == "artifact"
                for p in e.artifact.parts if p.kind == "data"]
        assert data and "我在想" in data[0].data.get("thoughts", "")

        # ⑤ 终态
        assert evs[-1].final is True and evs[-1].state is TaskState.COMPLETED

        # ⑥ 每个请求都带 connection-id（服务端缺它回 400）
        assert all("acp-connection-id" in p["headers"] for p in srv.posts)

        await be._sess.close()
        assert srv.deleted == 1, "关连接时没有调 DELETE"


@pytest.mark.asyncio
async def test_permission_roundtrip_over_http():
    """反向请求：prompt 中途要放行 → INPUT_REQUIRED → resume 裁决 → 收尾完成。

    ⚠️ 见文件头：假服务端按【实现读出来的约定】写（反向请求走长连接、
    裸响应回裁决）。这条测的是本 backend 的往返逻辑自洽，不是真机行为。
    """
    srv = FakeAcpHttpServer(permission_on_prompt=True)
    async with _live(srv.app) as base:
        be = _backend(base)
        await be._ensure()
        assert await _wait(lambda: be._sess.standalone_ok)

        t = Task(taskId="t2", contextId="c2", agent="wb")
        first = [e async for e in be.submit(t, _user("改一下 a.txt"), Ctx())]

        assert first[-1].state is TaskState.INPUT_REQUIRED and first[-1].final is True
        assert all(e.state is not TaskState.COMPLETED for e in first), \
            "要放行的回合不该给出 completed"
        assert "需要放行" in (first[-1].message.parts[0].text or ""), \
            f"没把放行请求说清楚：{first[-1].message}"

        assert be._pending_perm.get("t2"), "resume 要用的 key 没存下来"
        second = [e async for e in be.resume(t, _user("允许"))]

        assert second[-1].final is True and second[-1].state is TaskState.COMPLETED
        assert _texts(second) == "你好，答案是2", f"只拿到：{_texts(second)!r}"

        # ★ 服务端收到的那条【裸响应】必须是"允许"那个选项
        assert len(srv.permission_answers) == 1, srv.permission_answers
        ans = srv.permission_answers[0]
        assert "method" not in ans and ans["id"] == "perm-1"
        assert ans["result"]["outcome"] == {"outcome": "selected",
                                            "optionId": "allow_once"}

        await be._sess.close()


@pytest.mark.asyncio
async def test_card_comes_from_config_not_from_the_wire():
    """名片上的能力来自【配置】，不从对面报的 agentCapabilities 里猜。"""
    srv = FakeAcpHttpServer()
    async with _live(srv.app) as base:
        be = _backend(base)
        card = await be.card()
        assert card.name == "wb"
        assert card.description == "WorkBuddy（本机 codebuddy --serve）"
        await be._sess.close()


@pytest.mark.asyncio
async def test_unreachable_server_is_a_named_failure():
    """连不上必须是【具名失败】，不许静默挂起（同 acp.py 对 set_mode 的纪律）。

    ★ 这条还是有额外价值的一条：本机设了 `HTTP_PROXY` 时，如果客户端没关
      `trust_env`，连【回环】也会被送进代理、拿到代理的 502 —— 报错就变成
      "ACP connect 失败：HTTP 502"，完全看不出是代理干的。断言"连不上"
      就是在钉住 `trust_env=False` 这件事。
    """
    be = _backend("http://127.0.0.1:1")          # 没人听的端口
    t = Task(taskId="t3", contextId="c3", agent="wb")
    with pytest.raises(BackendFailure) as ei:
        [e async for e in be.submit(t, _user("hi"), Ctx())]
    assert "连不上" in ei.value.reason, f"这看起来是代理干的：{ei.value.reason}"
    assert ei.value.retryable is True


# ══════════════════════════════════════════════════════════════════
# 装配层
# ══════════════════════════════════════════════════════════════════

def test_config_accepts_acp_http_kind():
    spec = AgentSpec(kind="acp_http", endpoint="http://127.0.0.1:18812",
                     mode="acceptEdits", workspace="C:/Users/45140",
                     auth_token="secret",
                     client_capabilities={"fs": {}, "terminal": True})
    assert spec.endpoint.endswith("18812")
    assert spec.connect_timeout_s == 15.0


def test_wiring_builds_acp_http_backend():
    spec = AgentSpec(kind="acp_http", endpoint="http://127.0.0.1:18812",
                     description="WorkBuddy", mode="acceptEdits")
    be = make_backend("workbuddy", spec)
    # ★ 装配自检同款断言：注错实现要在这里炸
    assert isinstance(be, AgentBackend)
    assert be.name == "workbuddy"
    assert be._mode == "acceptEdits"
