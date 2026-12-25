"""★ ACP over HTTP/SSE —— 第二条传输。本文件只放【传输】，不放协议逻辑。

本文件只提供 `AcpHttpSession`：把 ACP 报文用 HTTP/SSE 送出去、把回流的帧还原成
JSON-RPC 消息。**协议逻辑（submit / resume / 增量 artifact / 放行裁决）
一行都不在这里** —— 它在 `acp.py` 的 `AcpBackend` 里，由
`wiring.make_backend` 把两者接起来。
这样 `backends/` 内部不产生互相依赖（`tests/test_layering.py` 规则④），
"哪一种传输" 这个决定留在唯一的装配点。

由来：WorkBuddy 桌面那套（`codebuddy --serve`）的 ACP 服务端**不讲 stdio**，
线缆是 HTTP。而 contactor 原来的 `acp` backend 只会 stdio（spawn 一个子进程、
往 stdin 写行、从 stdout 读行），所以接不上。

── 线缆（★ 全部来自 2026-10-15 本机实测，不是照抄文档）────────────────

    POST /api/v1/acp/connect
        → {"connectionId": "...", "sessionToken": "..."}

    GET  /api/v1/acp      (Accept: text/event-stream, acp-connection-id: <cid>)
        → 【长连接】SSE。server→client 的推送都走它，包括反向的放行请求。
          开完先收一个 ":ok"，之后每心跳周期收一次 ": heartbeat"。
          同一个 connectionId 只允许一条这样的长连接，第二条回 409。

    POST /api/v1/acp      (Accept: application/json, text/event-stream,
                           acp-connection-id: <cid>)
        → 一个请求一条 SSE 流。这条流里【既有】session/update 通知，
          【也有】这条请求自己的最终响应。

    POST /api/v1/acp      body = 裸 JSON-RPC 【响应】（有 id、无 method）
        → 用它把放行裁决回给对面。

    实测细节（踩过的坑，改之前先看）：
      · Accept 必须【同时】含 application/json 与 text/event-stream：
          只给 application/json       → 406 "Client must accept text/event-stream"
          不给 acp-connection-id 头   → 400 "Missing acp-connection-id header"
      · initialize 的 clientCapabilities 是【混合类型】：
          {"fs": {}, "terminal": true}     ← fs 要对象，terminal 要布尔
        传 {"fs": {}, "terminal": {}} → -32602 Invalid params
        （dsh / Hermes 那边 terminal 恰恰要对象 —— 所以它必须按 agent 配，不能写死。
          见 `acp.py` 文件头。）
      · session/prompt 实测流：10 条 session/update → 1 条 result(stopReason)
      · 权限模式在 session/new 的 configOptions[id="mode"] 里，
        取值 default / acceptEdits / plan / auto / dontAsk / bypassPermissions /
        fullAccess / delegate —— 无人桥必须设（见 acp.py 的 `_session_for`）。
      · 服务端会主动往【长连接】推东西，例如
        `{"method":"_codebuddy.ai/command","params":{"action":"workspace_info"}}`
        —— 长连接确实承载 server→client 流量，这一条实测到了。

── 反向请求（放行）这条路，实测到了哪一步 ────────────────────────────

    机制：反向请求 `session/request_permission` 从【长连接】进来，
    客户端用 "POST 一条裸 JSON-RPC 响应"（有 id、无 method）回裁决。

    ✅ 已实测（2026-10-15）：
       1. 长连接确实会收到 server→client 的主动消息（见上，`_codebuddy.ai/command`）
       2. 裸响应的 POST【被接受】：回 **HTTP 202 + 空 body**，
          而同样形状但带未知 method 的请求回的是 200 + SSE `-32601 Method not found`
          —— 两种走向截然不同，说明服务端确实把它当【响应】路由给了在途请求，
          不是当未知方法拒掉。
    ❌ 仍未实测：完整往返（真的收到一条 request_permission、prompt 因此挂起、
       裁决后 prompt 继续跑完）。原因：本机这个 `--serve` 实例**没登录**
       （模型调用直接回 "Authentication required"），跑不出工具调用，
       压根触发不了放行。首次真用请先以 `mode: accept_edits` 这类方式绕开；
       真要用放行，先做一次端到端验证再信。
"""
from __future__ import annotations
import asyncio, json, sys, uuid
from typing import Any, AsyncIterator

import httpx

from ..domain.errors import BackendFailure

# ★ 日志只走 stderr —— stdout 是协议专用通道（与 acp.py 同纪律）
_LOG = lambda m: print(m, file=sys.stderr, flush=True)

#: ★ WorkBuddy 要的形状：fs 是对象、terminal 是布尔。别照抄 dsh 那份。
WORKBUDDY_CAPABILITIES = {"fs": {}, "terminal": True}


async def _iter_messages(resp: httpx.Response) -> AsyncIterator[dict]:
    """把一次响应解析成一串 JSON-RPC 消息。

    两种情况都要吃：
      · SSE（text/event-stream）：按空行分帧，取 data: 行 —— 这是实测的主路径
      · 裸 JSON：某些错误路径会直接回一个 JSON 对象
    忽略 SSE 的 event 名：本桥只按 JSON-RPC 形状分派，不按 event 名分派。
    """
    ctype = (resp.headers.get("content-type") or "").lower()
    if "text/event-stream" not in ctype:
        raw = (await resp.aread()).decode("utf-8", "replace").strip()
        if raw.startswith("{"):
            try:
                yield json.loads(raw)
            except json.JSONDecodeError:
                _LOG(f"[acp-http] 非 SSE 响应但不是合法 JSON: {raw[:200]}")
        elif raw:
            _LOG(f"[acp-http] 非 SSE 非 JSON 响应: {raw[:200]}")
        return

    buf: list[str] = []
    async for line in resp.aiter_lines():
        if line == "":
            if buf:
                payload = "\n".join(buf)
                buf = []
                try:
                    yield json.loads(payload)
                except json.JSONDecodeError:
                    _LOG(f"[acp-http] SSE data 不是合法 JSON: {payload[:200]}")
            continue
        if line.startswith(":"):          # 注释帧（:ok / : heartbeat）
            continue
        if line.startswith("data:"):
            buf.append(line[5:].lstrip())
        # event: / id: / retry: 一律忽略
    if buf:                                # 流被截断、最后一帧没跟空行
        try:
            yield json.loads("\n".join(buf))
        except json.JSONDecodeError:
            pass


class AcpHttpSession:
    """一条 ACP 连接 = 一个 connectionId + 一条 GET 长连接 + 若干条请求流。

    ★ 与 `AcpSession`（stdio 版）【同名同义】地提供：
        alive / start / close / request / notify /
        answer_permission / deny_permission / _updates / _init_result
      于是 `AcpBackend` 那套协议逻辑一行不改就能跑在这条传输上。
    """

    def __init__(self, name: str, endpoint: str, *,
                 auth_token: str | None = None,
                 client_capabilities: dict | None = None,
                 connect_timeout_s: float = 15.0,
                 transport: httpx.AsyncBaseTransport | None = None):
        self.name = name
        self.base = endpoint.rstrip("/")
        self._url = self.base + "/api/v1/acp"
        self._connect_url = self.base + "/api/v1/acp/connect"
        self._auth_token = auth_token
        self._caps = client_capabilities or dict(WORKBUDDY_CAPABILITIES)
        self._connect_timeout = connect_timeout_s
        #: 只为测试可注入（httpx.ASGITransport）；生产走默认。
        self._transport = transport

        self._client: httpx.AsyncClient | None = None
        self._connection_id: str | None = None
        self._session_token: str | None = None
        self._next_id = 1
        self._pending: dict[Any, asyncio.Future] = {}
        self._permissions: dict[str, asyncio.Future] = {}
        self._updates: asyncio.Queue = asyncio.Queue()
        self._init_result: dict | None = None
        self._tasks: set[asyncio.Task] = set()
        self._closed = False
        self.standalone_ok = False          # 长连接是否活着（排查用）

    # ── 生命周期 ───────────────────────────────────────────────

    @property
    def alive(self) -> bool:
        return (not self._closed and self._client is not None
                and not self._client.is_closed)

    async def start(self) -> None:
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(connect=self._connect_timeout, read=None,
                                  write=30.0, pool=30.0),
            # ★★ `trust_env=False` 是必须的，不是洁癖。
            #    httpx 默认 trust_env=True 会读 HTTP_PROXY/HTTPS_PROXY/ALL_PROXY ——
            #    实测踩到：本机设了 HTTP_PROXY=http://127.0.0.1:59100 之后，
            #    连【回环】的 ACP 服务也被送进代理，拿到的是代理回的 502
            #    （报错长成"ACP connect 失败：HTTP 502"，完全看不出是代理干的）。
            #    ACP 服务端就在本机，永远不该走代理。
            trust_env=False,
            transport=self._transport)
        try:
            r = await self._client.post(self._connect_url, json={},
                                        headers=self._headers(with_conn=False),
                                        timeout=self._connect_timeout)
        except httpx.HTTPError as e:
            self._closed = True
            raise BackendFailure(f"ACP 服务连不上：{e}", retryable=True,
                                 detail=f"endpoint={self.base}")
        if r.status_code != 200:
            self._closed = True
            raise BackendFailure(f"ACP connect 失败：HTTP {r.status_code}",
                                 retryable=r.status_code >= 500,
                                 detail=r.text[:300])
        data = r.json()
        self._connection_id = data.get("connectionId")
        self._session_token = data.get("sessionToken")
        if not self._connection_id:
            raise BackendFailure("ACP connect 没回 connectionId", retryable=False,
                                 detail=str(data)[:300])

        # ★ 必须开：反向的放行请求只从这条流回来，没有它就只能干等到超时。
        self._spawn(self._standalone_loop(), "standalone")

        self._init_result = await self.request("initialize", self._init_params(),
                                               timeout=60)

    async def close(self) -> None:
        self._closed = True
        for t in list(self._tasks):
            t.cancel()
        self._tasks.clear()
        for fut in list(self._pending.values()):
            if not fut.done():
                fut.cancel()
        self._pending.clear()
        if self._client is not None:
            if self._connection_id:
                try:                        # DELETE = 让对面回收这条连接
                    await self._client.delete(self._url, headers=self._headers(),
                                              timeout=5.0)
                except Exception:
                    pass
            try:
                await self._client.aclose()
            except Exception:
                pass

    # ── JSON-RPC 收发（与 stdio 版同签名）────────────────────────

    async def request(self, method: str, params: dict,
                      *, timeout: float | None = 120) -> dict:
        if self._closed or self._client is None:
            raise BackendFailure("这条 ACP 连接已关闭", retryable=True)
        rid = self._next_id
        self._next_id += 1
        fut = asyncio.get_running_loop().create_future()
        self._pending[rid] = fut
        body = {"jsonrpc": "2.0", "id": rid, "method": method, "params": params}
        # ★ 不等这条流：响应可能从长连接回来（服务端挑流），所以只等 future。
        self._spawn(self._post_and_read(body, rid, method), f"req:{method}")
        try:
            return await (asyncio.wait_for(fut, timeout=timeout) if timeout else fut)
        finally:
            self._pending.pop(rid, None)

    async def notify(self, method: str, params: dict) -> None:
        body = {"jsonrpc": "2.0", "method": method, "params": params}
        self._spawn(self._post_and_read(body, None, method), f"notify:{method}")

    async def _post_and_read(self, body: dict, rid: Any, label: str) -> None:
        try:
            async with self._client.stream("POST", self._url, json=body,
                                          headers=self._headers()) as resp:
                if resp.status_code >= 400:
                    raw = (await resp.aread()).decode("utf-8", "replace")
                    raise BackendFailure(f"{label} 失败：HTTP {resp.status_code}",
                                         retryable=resp.status_code >= 500,
                                         detail=raw[:300])
                async for msg in _iter_messages(resp):
                    await self._dispatch(msg)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            if rid is not None:
                fut = self._pending.get(rid)
                if fut is not None and not fut.done():
                    fut.set_exception(e if isinstance(e, BackendFailure) else
                                      BackendFailure(f"{label} 传输失败：{e}",
                                                     retryable=True))
                    return
            _LOG(f"[acp-http:{self.name}] {label} 流出错：{e}")

    async def _post_bare(self, body: dict) -> None:
        """POST 一条【裸 JSON-RPC 响应】—— 回裁决反向请求的唯一途径。

        ⚠️ 见文件头「未实测」一节：形状来自服务端实现，未在本机跑通。
        """
        try:
            r = await self._client.post(self._url, json=body,
                                        headers=self._headers(),
                                        timeout=self._connect_timeout)
            if r.status_code >= 400:
                _LOG(f"[acp-http:{self.name}] 回裁决失败 HTTP {r.status_code}: "
                     f"{r.text[:200]}")
        except Exception as e:
            _LOG(f"[acp-http:{self.name}] 回裁决出错：{e}")

    # ── 消息分派（与 acp.py 的 `_read_loop` 同结构）─────────────

    async def _dispatch(self, msg: dict) -> None:
        if not isinstance(msg, dict):
            return
        # ① 我们发出去、对面回答的
        if "id" in msg and ("result" in msg or "error" in msg):
            fut = self._pending.get(msg["id"])
            if fut is None:
                _LOG(f"[acp-http:{self.name}] 收到未知 id 的响应：{msg['id']}")
            elif not fut.done():
                fut.set_result(msg)
            return
        # ② 对面发来的【请求】—— 必须回
        if "id" in msg and "method" in msg:
            await self._handle_incoming_request(msg)
            return
        # ③ 通知 / 流式更新
        if msg.get("method") == "session/update":
            await self._updates.put(msg.get("params", {}))
            return
        _LOG(f"[acp-http:{self.name}] 未处理："
             f"{json.dumps(msg, ensure_ascii=False)[:200]}")

    async def _handle_incoming_request(self, msg: dict) -> None:
        method = msg.get("method")
        if method == "session/request_permission":
            # ★★ 反向请求：存 future 立刻返回，【不在这里等委托方】
            sid = (msg.get("params") or {}).get("sessionId")
            if not sid:
                _LOG(f"[acp-http:{self.name}] permission 请求没带 sessionId，拒绝")
                await self._post_bare({"jsonrpc": "2.0", "id": msg.get("id"),
                                       "error": {"code": -32602, "message": "缺 sessionId"}})
                return
            key = f"{sid}:{msg.get('id')}:{uuid.uuid4().hex[:8]}"
            fut = asyncio.get_running_loop().create_future()
            fut._acp_rid = msg.get("id")
            fut._acp_sid = sid
            fut._acp_options = (msg.get("params") or {}).get("options", [])
            self._permissions[key] = fut
            await self._updates.put({"_permission_request": {
                "key": key, "sid": sid, "rid": msg.get("id"),
                "params": msg.get("params", {})}})
            return
        await self._post_bare({"jsonrpc": "2.0", "id": msg.get("id"), "error": {
            "code": -32601, "message": f"unsupported client method: {method}"}})

    async def answer_permission(self, key: str, allow: bool) -> bool:
        fut = self._permissions.pop(key, None)
        if fut is None:
            return False
        opts = fut._acp_options or []
        chosen = next((o.get("optionId") for o in opts
                       if (o.get("kind") or "").startswith("allow" if allow else "reject")),
                      None)
        if chosen is None and opts:
            chosen = opts[0].get("optionId")
        await self._post_bare({"jsonrpc": "2.0", "id": fut._acp_rid,
                               "result": {"outcome": {"outcome": "selected",
                                                      "optionId": chosen}}})
        return True

    async def deny_permission(self, key: str) -> None:
        fut = self._permissions.pop(key, None)
        if fut is not None:
            await self._post_bare({"jsonrpc": "2.0", "id": fut._acp_rid,
                                   "result": {"outcome": {"outcome": "cancelled"}}})

    # ── 长连接 ────────────────────────────────────────────────

    async def _standalone_loop(self) -> None:
        """★ server→client 的推送（含【放行请求】）只能从这条流回来。

        服务端一个 connectionId 只允许一条这样的 GET（第二条 409），
        所以只在断了之后重连，且最多 3 次 —— 不做无限重试（那只会刷日志）。
        """
        for attempt in range(1, 4):
            if self._closed:
                return
            try:
                async with self._client.stream("GET", self._url,
                                              headers=self._headers(),
                                              timeout=httpx.Timeout(
                                                  connect=self._connect_timeout,
                                                  read=None, write=30.0,
                                                  pool=30.0)) as resp:
                    if resp.status_code != 200:
                        raw = (await resp.aread()).decode("utf-8", "replace")
                        _LOG(f"[acp-http:{self.name}] 长连接被拒：HTTP "
                             f"{resp.status_code} {raw[:200]}")
                        return
                    self.standalone_ok = True
                    _LOG(f"[acp-http:{self.name}] 长连接已建立（收通知与放行请求）")
                    async for msg in _iter_messages(resp):
                        await self._dispatch(msg)
                    _LOG(f"[acp-http:{self.name}] 长连接结束")
            except asyncio.CancelledError:
                raise
            except Exception as e:
                _LOG(f"[acp-http:{self.name}] 长连接出错（第 {attempt} 次）：{e}")
            self.standalone_ok = False
            if self._closed:
                return
            await asyncio.sleep(min(1.0 * attempt, 3.0))

    # ── 小工具 ────────────────────────────────────────────────

    def _init_params(self) -> dict:
        # ★ 形状是 agent 相关的（见文件头）。默认按 WorkBuddy 那份。
        return {"protocolVersion": 1, "clientCapabilities": self._caps}

    def _headers(self, *, with_conn: bool = True) -> dict:
        h = {"Accept": "application/json, text/event-stream",
             "Content-Type": "application/json"}
        if self._auth_token:
            h["Authorization"] = "Bearer " + self._auth_token
        if with_conn and self._connection_id:
            h["acp-connection-id"] = self._connection_id
        if self._session_token:
            h["acp-session-token"] = self._session_token
        return h

    def _spawn(self, coro, label: str) -> asyncio.Task:
        t = asyncio.create_task(coro, name=f"acp-http:{self.name}:{label}")
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)
        return t
