"""★ ACP 桥 —— 一个类覆盖所有支持 ACP 的 agent。

报文格式【全部来自 2026-09-22 实测】（dsh + Hermes），不是猜的：

  initialize      params {"protocolVersion":1,"clientCapabilities":{}}
                  result {"protocolVersion":1,"agentInfo":{...},
                          "agentCapabilities":{...},"authMethods":[]}
  session/new     params {"cwd":<agent 所在系统的绝对路径>,"mcpServers":[]}
                  result {"sessionId":"...","configOptions":[...]}
  session/prompt  params {"sessionId":sid,"prompt":[{"type":"text","text":"..."}]}
                  ★ 终态在这个【响应】里：result.stopReason = "end_turn"
  session/update  params {"sessionId":sid,"update":{...}}
                  update.sessionUpdate ∈ agent_thought_chunk /
                    agent_message_chunk / usage_update / availableCommands
                  update.content = {"type":"text","text":"..."}（chunk 类）
  session/cancel  params {"sessionId":sid}

纪律：stdout 只走协议，日志一律 stderr。

★ 2026-10-15 补充（同一套报文，换传输）：
  上面这些报文是【协议层】的，与线缆无关。第二条传输 —— ACP over HTTP/SSE
  （WorkBuddy 的 `codebuddy --serve`）—— 复用本文件的全部协议逻辑，
  只把会话类换成 `acp_http.AcpHttpSession`。
  ⚠️ 但 `initialize` 的 `clientCapabilities` 两边【形状不同】：
     · dsh / Hermes 要 `{"fs": {}, "terminal": {}}`
     · WorkBuddy 要 `{"fs": {}, "terminal": true}`（混用类型，terminal 必须是布尔）
     所以本文件不再硬编码它，改成由会话类各自提供（见 `AcpHttpSession._init_params`）。
"""
from __future__ import annotations
import asyncio, json, sys, uuid
from typing import Any, AsyncIterator

from ..domain.models import (AgentCapabilities, AgentCard, Artifact, Message, Part, Skill,
                             Task, TaskEvent, TaskState)
from ..domain.errors import BackendFailure

# ★ 日志只走 stderr —— stdout 是协议专用通道
_LOG = lambda m: print(m, file=sys.stderr, flush=True)

_TERMINAL_STOP = {"end_turn", "max_tokens", "max_turn_requests",
                  "refusal", "cancelled"}


class AcpSession:
    """一条 ACP 连接 = 一个子进程 + 一个读循环 + 一批在途请求。"""

    _NOISE_LIMIT = 50

    def __init__(self, name: str, command: list[str], cwd: str | None = None,
                 client_capabilities: dict | None = None):
        self.name, self.command, self.cwd = name, command, cwd
        # ★ 不硬编码：同一条 ACP 协议，不同 agent 要的形状不一样（见文件头注释）
        self._caps = client_capabilities or {"fs": {}, "terminal": {}}
        self.proc: asyncio.subprocess.Process | None = None
        self._next_id = 1
        self._pending: dict[int, asyncio.Future] = {}
        self._permissions: dict[str, asyncio.Future] = {}
        self._updates: asyncio.Queue = asyncio.Queue()
        self._reader: asyncio.Task | None = None
        self._init_result: dict | None = None

    # ── 生命周期 ───────────────────────────────────────────────

    @property
    def alive(self) -> bool:
        """这条会话还能用吗？stdio 版 = 子进程还活着。

        ★ 它是 `AcpBackend._ensure` 判断「要不要重开一条」的唯一依据。
          另一条传输（HTTP/SSE，见 `acp_http.py`）实现同名属性，
          于是上面的协议逻辑一行不用改 —— 见该文件头部注释。
        """
        return self.proc is not None and self.proc.returncode is None

    async def start(self) -> None:
        self.proc = await asyncio.create_subprocess_exec(
            *self.command, cwd=self.cwd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE)          # ★ 必须接，否则 stderr 写满会卡死
        self._reader = asyncio.create_task(self._read_loop())
        self._init_result = await self.request("initialize", {
            "protocolVersion": 1,
            "clientCapabilities": self._caps,
        }, timeout=60)

    async def close(self) -> None:
        if self._reader:
            self._reader.cancel()
        if self.proc and self.proc.returncode is None:
            self.proc.terminate()
            try:
                await asyncio.wait_for(self.proc.wait(), timeout=5)
            except asyncio.TimeoutError:
                self.proc.kill()

    # ── JSON-RPC 收发 ──────────────────────────────────────────

    async def request(self, method: str, params: dict,
                      *, timeout: float | None = 120) -> dict:
        rid = self._next_id
        self._next_id += 1
        fut = asyncio.get_running_loop().create_future()
        self._pending[rid] = fut
        await self._send({"jsonrpc": "2.0", "id": rid, "method": method,
                          "params": params})
        try:
            return await (asyncio.wait_for(fut, timeout=timeout) if timeout else fut)
        finally:
            self._pending.pop(rid, None)

    async def notify(self, method: str, params: dict) -> None:
        await self._send({"jsonrpc": "2.0", "method": method, "params": params})

    async def respond(self, rid: Any, result: dict) -> None:
        await self._send({"jsonrpc": "2.0", "id": rid, "result": result})

    async def _send(self, obj: dict) -> None:
        assert self.proc and self.proc.stdin
        self.proc.stdin.write((json.dumps(obj, ensure_ascii=False) + "\n").encode())
        await self.proc.stdin.drain()

    async def _read_loop(self) -> None:
        """★ 必须一直转 —— 否则收不到后续 update，也答不了反向请求。"""
        assert self.proc and self.proc.stdout
        noise = 0
        try:
            async for raw in self.proc.stdout:
                line = raw.decode("utf-8", "replace").strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    # ★ 熔断：不能无限 continue，否则读循环被空转占死
                    noise += 1
                    if noise == 1:
                        _LOG(f"[acp:{self.name}] stdout 被污染（日志没走 stderr？）: {line[:200]}")
                    elif noise > self._NOISE_LIMIT:
                        raise BackendFailure(
                            f"{self.name} 的 stdout 持续被非协议内容污染（{noise} 行）",
                            retryable=True, detail="检查该 agent 是否把日志打到了 stdout")
                    continue
                noise = 0

                # ① 我们发出去、对方回答的
                if "id" in msg and ("result" in msg or "error" in msg):
                    fut = self._pending.get(msg["id"])
                    if fut is None:
                        _LOG(f"[acp:{self.name}] 收到未知 id 的响应: {msg['id']}")
                    elif not fut.done():
                        fut.set_result(msg)
                    continue

                # ② 对方发来的【请求】—— 必须回
                if "id" in msg and "method" in msg:
                    await self._handle_incoming_request(msg)
                    continue

                # ③ 通知 / 流式更新
                if msg.get("method") == "session/update":
                    await self._updates.put(msg.get("params", {}))
                    continue

                _LOG(f"[acp:{self.name}] 未处理: {line[:200]}")
        except asyncio.CancelledError:
            raise
        except BackendFailure as e:
            if self.proc and self.proc.returncode is None:
                self.proc.kill()
            await self._updates.put({"_fatal": e})

    async def _handle_incoming_request(self, msg: dict) -> None:
        method = msg.get("method")
        if method == "session/request_permission":
            # ★★ 反向请求：存 future 立刻返回，【不在这里等委托方】
            sid = (msg.get("params") or {}).get("sessionId")
            if not sid:
                _LOG(f"[acp:{self.name}] permission 请求没带 sessionId，拒绝")
                await self._send({"jsonrpc": "2.0", "id": msg.get("id"),
                                  "error": {"code": -32602,
                                            "message": "缺 sessionId"}})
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
        # 其余反向请求本子集不支持 —— 明确拒绝
        await self._send({"jsonrpc": "2.0", "id": msg.get("id"), "error": {
            "code": -32601, "message": f"unsupported client method: {method}"}})

    async def answer_permission(self, key: str, allow: bool) -> bool:
        fut = self._permissions.pop(key, None)
        if fut is None:
            return False
        opts = fut._acp_options or []
        want = "allow_once" if allow else "reject_once"
        chosen = next((o.get("optionId") for o in opts
                       if (o.get("kind") or "").startswith("allow" if allow else "reject")), None)
        if chosen is None and opts:
            chosen = opts[0].get("optionId")
        await self.respond(fut._acp_rid,
                           {"outcome": {"outcome": "selected", "optionId": chosen}})
        return True

    async def deny_permission(self, key: str) -> None:
        fut = self._permissions.pop(key, None)
        if fut is not None:
            await self.respond(fut._acp_rid, {"outcome": {"outcome": "cancelled"}})


#: 增量 artifact 的攒批阈值（字符）。
#:
#: ⚠️ 两个已知的"拍脑袋"处，改之前先想清楚：
#:   1) **写放大**：每 flush 一次就 `store.save(task)` 一次，而 save 写的是【整份】
#:      artifacts JSON → 产出越大、每次写越多，总代价趋近 O(n²)。
#:      实测 9KB 产出 ≈ 18 次写，可忽略；但 ~1MB 产出就是 ~2000 次 × 越来越大的 JSON。
#:      真要处理超长产出，应该改成「按字节 or 按时间节流」+ 增量落盘（只 append 新增部分）。
#:   2) **512 没有依据**：它只保证"短回复不会多出事件"（<512 走老路径，行为不变），
#:      以及"长任务不至于等 10 分钟什么都看不到"。两个目标都不需要精确值。
FLUSH_CHARS = 512


class AcpBackend:
    """name → 一条会话（懒启动 + 复用）。

    ★★ 2026-10-15：本类【只管协议，不管传输】。
       `session_factory` 决定会话怎么接出去：
         · 不传 → 默认 stdio 子进程（本文件的 `AcpSession`）
         · 传 `AcpHttpSession` 的构造器 → ACP over HTTP/SSE（见 `acp_http.py`）
       两条传输的线缆完全不同（一条是 stdin/stdout 的行，一条是 POST 后回流的
       SSE 帧），但**报文语义完全相同** —— 所以只有会话类要分开写。
       判据：本文件里不该出现 http / sse / url / port 这些词。
    """

    def __init__(self, name: str, command: list[str] | None = None,
                 cwd: str | None = None,
                 workspace: str | None = None, card_override: dict | None = None,
                 description: str = "", skills: list[Skill] | None = None,
                 mode: str | None = None, session_factory=None):
        self.name, self.command, self.cwd = name, command, cwd
        self.workspace = workspace or cwd or "."
        # ★★ 会话模式（`accept_edits` / `dont_ask`）。**无人桥必须设** ——
        #   不设就是 ACP 默认的 "ask"，每次写文件永久等人放行。见 `_session_for`。
        self._mode = str(mode).strip() if mode else ""
        self._card_override = card_override
        # ★ 业务能力由【配置】给，不从 agent 名字自动生成
        #   （lec14 教案 5.3：skills 是业务语义，不是函数/名字粒度）
        self._description = description
        self._skills = list(skills or [])
        # ★ 传输方式由构造时注入（见类注释）。默认 stdio 子进程。
        self._make_session = session_factory or (
            lambda: AcpSession(self.name, self.command, self.cwd))
        self._sess = None
        self._session_by_ctx: dict[str, str] = {}
        self._inflight: dict[str, asyncio.Task] = {}     # taskId → 挂着的 prompt 请求
        self._pending_perm: dict[str, str] = {}          # taskId → permission key
        self._session_by_ctx_hint: str | None = None     # 最近一次会话 id（排查用）

    # ── 基础设施 ───────────────────────────────────────────────

    async def _ensure(self) -> AcpSession:
        """★ 判活的依据是 `session.alive`（两条传输各自实现），不是 `proc` ——
           否则 HTTP 传输那条路会在这里 AttributeError。"""
        if self._sess is None or not self._sess.alive:
            self._sess = self._make_session()
            await self._sess.start()
        return self._sess

    async def card(self) -> AgentCard:
        if self._card_override:
            return AgentCard(**self._card_override)
        sess = await self._ensure()
        info = (sess._init_result or {}).get("result", {})
        ai = info.get("agentInfo", {})
        return AgentCard(name=self.name,
                         description=self._description
                                     or f"ACP agent: {ai.get('name', self.name)}",
                         version=str(ai.get("version", "0.0.0")),
                         # A2A 规范键 + 本桥扩展键（扩展的见 README「非规范键」）
                         capabilities=AgentCapabilities(
                             streaming=True, pushNotifications=False,
                             stateTransitionHistory=True,
                             inputRequired=True, contentVerified=False),
                         skills=self._skills)

    # ── 委托 ──────────────────────────────────────────────────

    async def _session_for(self, ctx) -> str:
        sess = await self._ensure()
        if ctx.contextId not in self._session_by_ctx:
            r = await sess.request("session/new",
                                   {"cwd": self.workspace, "mcpServers": []}, timeout=120)
            if "error" in r:
                raise BackendFailure(f"session/new 失败: {r['error'].get('message')}",
                                     retryable=False,
                                     detail=f"cwd={self.workspace}")
            sid = r["result"]["sessionId"]
            # ★★ 无人桥必须自己把会话模式设上：ACP 默认模式对应审批 policy "ask"，
            #   而桥这头**没有交互客户端** ⇒ 每一次写文件都会永久等人放行。
            #   实测：交付请求发出去后卡在 working 16 分钟没动，任务表里
            #   一堆 "停在 input-required（放行请求已失效）"。
            #   ★ 设不上就**具名失败**，不许静默跳过 —— 那样只会在若干分钟后
            #     变成一个查不出原因的挂起。
            if self._mode:
                # ★ 两种写法都试：ACP 规范里这是 `session/set_mode`，但
                #   WorkBuddy 那侧还实现了 `session/set_config_option`
                #   （`session/new` 回推的 configOptions 里那条 id="mode"）。
                #   2026-10-15 实测：`set_mode` 对 WorkBuddy 也认，所以它是首选，
                #   但保留回退 —— 免得对面哪天只留新名字。
                m = await sess.request("session/set_mode",
                                       {"sessionId": sid, "modeId": self._mode}, timeout=60)
                if "error" in m:
                    alt = await sess.request("session/set_config_option",
                                             {"sessionId": sid, "configId": "mode",
                                              "value": self._mode}, timeout=60)
                    if "error" in alt:
                        raise BackendFailure(
                            f"设权限模式 {self._mode} 失败: "
                            f"set_mode={m['error'].get('message')}; "
                            f"set_config_option={alt['error'].get('message')}",
                            retryable=False,
                            detail="无人桥需要它，否则写操作会永久等放行")
            self._session_by_ctx[ctx.contextId] = sid
            self._session_by_ctx_hint = sid
        return self._session_by_ctx[ctx.contextId]

    async def submit(self, task: Task, message: Message,
                     ctx) -> AsyncIterator[TaskEvent]:
        sid = await self._session_for(ctx)
        yield TaskEvent(kind="status", taskId=task.taskId, state=TaskState.WORKING)
        async for ev in self._turn(task, sid, self._text_of(message)):
            yield ev

    async def resume(self, task: Task, answer: Message) -> AsyncIterator[TaskEvent]:
        sess = await self._ensure()
        key = self._pending_perm.pop(task.taskId, None)
        if key:
            allow = self._is_allow(answer)
            ok = await sess.answer_permission(key, allow)
            if not ok:
                # ★ 桥重启过，future 已经没了 —— 不能静默当成功
                raise BackendFailure(
                    "放行请求已失效（桥可能重启过），请重新发起这个任务",
                    retryable=True)
        else:
            sid = self._session_by_ctx.get(task.contextId)
            if sid is None:
                raise BackendFailure("会话已丢失（桥重启过），请重新发起",
                                     retryable=True)
            yield TaskEvent(kind="status", taskId=task.taskId, state=TaskState.WORKING)
            async for ev in self._turn(task, sid, self._text_of(answer)):
                yield ev
            return
        yield TaskEvent(kind="status", taskId=task.taskId, state=TaskState.WORKING)
        async for ev in self._continue(task):
            yield ev

    # ── 一轮对话 ──────────────────────────────────────────────

    async def _turn(self, task: Task, sid: str, text: str) -> AsyncIterator[TaskEvent]:
        """发 prompt + 并发消费 update，直到 prompt 响应回来（★ 终态在响应里）。"""
        sess = await self._ensure()
        fut = asyncio.create_task(sess.request(
            "session/prompt",
            {"sessionId": sid, "prompt": [{"type": "text", "text": text}]},
            timeout=None))                      # 长任务不设超时
        self._inflight[task.taskId] = fut
        try:
            async for ev in self._consume(task, sess):
                yield ev
        finally:
            if fut.done():
                self._inflight.pop(task.taskId, None)

    async def _continue(self, task: Task) -> AsyncIterator[TaskEvent]:
        """permission 兑现后，继续消费（prompt 请求还挂着）。"""
        sess = await self._ensure()
        async for ev in self._consume(task, sess):
            yield ev

    async def _consume(self, task: Task, sess: AcpSession) -> AsyncIterator[TaskEvent]:
        fut = self._inflight.get(task.taskId)
        answer_parts: list[str] = []      # ★ 累积答案 → Artifact
        thoughts: list[str] = []          # ★ 累积思路 → Artifact 的 data part

        # ★ 增量推送（2026-09-23 加）：长任务不能等到终点才给产出。
        #   实测一条 14 分钟的任务，调用方在结束前 artifacts=0，最后一次性收到 9,224 字符。
        #   这里每攒够 FLUSH_CHARS 就推一段（append=True 续到同一个 artifactId）。
        aid = uuid.uuid4().hex[:12]
        pending: list[str] = []
        since_flush = 0
        first_flush = True
        while True:
            # ★★ 判据是「响应到了【并且】队列空了」，不是「响应到了」。
            #    2026-10-15 抓到的真 bug（写 HTTP 传输时暴露的）：
            #    原来只看 `fut.done()`。而当【一整轮的通知和最终响应一次性到达】
            #    时（HTTP/SSE 那侧就是把它们一口气写进同一条流的），消费循环
            #    会在处理完第一条 update 后回到循环顶部、看到 fut.done() 就 break，
            #    **剩下的 update 全部丢掉** —— 表现为长回答只拿到开头几个字。
            #    stdio 那侧因为逐行到达而不易触发，所以一直没被发现。
            #    为什么即使 fut 已完成也不会漏：生产端（读循环）永远是
            #    `put(update)` 排在 `set_result(响应)` 之前，所以只要队列非空，
            #    里面的东西就都属于这一轮。
            if fut is not None and fut.done() and sess._updates.empty():
                break
            try:
                params = await asyncio.wait_for(sess._updates.get(), timeout=0.25)
            except asyncio.TimeoutError:
                continue

            if "_fatal" in params:
                raise params["_fatal"]

            if "_permission_request" in params:
                pr = params["_permission_request"]
                self._pending_perm[task.taskId] = pr["key"]
                # ★ 清空队列里已堆积的 update —— 否则 resume 时会拿到上一轮的残留
                dropped = 0
                while not sess._updates.empty():
                    leftover = sess._updates.get_nowait()
                    if "_permission_request" in leftover:
                        await sess.deny_permission(leftover["_permission_request"]["key"])
                    dropped += 1
                if dropped:
                    _LOG(f"[acp:{self.name}] input-required 前丢弃 {dropped} 条残留 update")
                yield TaskEvent(kind="status", taskId=task.taskId,
                                state=TaskState.INPUT_REQUIRED, final=True,
                                message=Message(role="agent", messageId="perm",
                                                parts=[Part(kind="text",
                                                            text=self._describe(pr["params"]))],
                                                taskId=task.taskId))
                return                                   # ★ 让 dispatcher return，不阻塞

            update = params.get("update") or params
            kind = update.get("sessionUpdate")

            # ★ ACP 没有 Artifact 概念 —— 全走 session/update。
            #   A2A 里 Message 是过程、Artifact 是交付，所以要分开处理：
            #     agent_message_chunk  → 累积成【答案】→ turn 结束做成 Artifact
            #     agent_thought_chunk  → 累积成【思路】→ 作为 Artifact 的 data part
            #   （2026-09-22 实测踩过：两者都当 message 存进 history，
            #     结果 artifacts=0，CLI 打印不出任何东西。）
            if kind == "agent_message_chunk":
                t = self._text_of_content(update.get("content"))
                if t:
                    answer_parts.append(t)
                    pending.append(t)
                    since_flush += len(t)
                    yield TaskEvent(kind="message", taskId=task.taskId,
                                    message=Message(role="agent",
                                                    messageId=uuid.uuid4().hex[:12],
                                                    parts=[Part(kind="text", text=t)],
                                                    taskId=task.taskId))
                    if since_flush >= FLUSH_CHARS:
                        yield TaskEvent(kind="artifact", taskId=task.taskId,
                                        artifact=Artifact(artifactId=aid,
                                                          name="agent-output",
                                                          append=not first_flush,
                                                          parts=[Part(kind="text",
                                                                      text="".join(pending))]))
                        pending.clear(); since_flush = 0; first_flush = False
            elif kind == "agent_thought_chunk":
                t = self._text_of_content(update.get("content"))
                if t:
                    thoughts.append(t)

        # prompt 响应回来了 = 这一轮结束
        resp = fut.result() if fut else {}
        if "error" in resp:
            raise BackendFailure(f"agent 返回错误: {resp['error'].get('message')}",
                                 retryable=False, detail=str(resp["error"])[:300])
        stop = (resp.get("result") or {}).get("stopReason", "end_turn")

        # ── 收尾：把剩余文本 + 思路补上 ─────────────────────────────
        # ⚠️ 2026-09-23 实测踩到：原来用 `if tail and not first_flush / elif answer`
        #    分支，当「最后一次 flush 之后没有新文本」时 tail 为空 → 掉进 elif answer
        #    → 又把【全文】当成一个 append=False 的 artifact 发了一遍
        #    → dispatcher 按新 artifact 收下 → **同一个 artifactId 出现两次**。
        #    判据：**收尾只补"还没发过的部分"，不能整份重发。**
        answer = "".join(answer_parts).strip()
        tail = "".join(pending)

        meta_part = Part(kind="data", data={
            "thoughts": "".join(thoughts).strip(),
            "stopReason": stop,
            "acpSessionId": self._session_by_ctx_hint,
        }) if thoughts else None

        if not first_flush:
            # 已经推过增量 → 只补尾巴，**绝不重发全文**
            parts = ([Part(kind="text", text=tail)] if tail else []) + \
                    ([meta_part] if meta_part else [])
            if parts:
                yield TaskEvent(kind="artifact", taskId=task.taskId,
                                artifact=Artifact(artifactId=aid, name="agent-output",
                                                  append=True, parts=parts))
        elif answer or meta_part:
            # 一轮下来没超过 FLUSH_CHARS → 和旧行为一致：一个完整 artifact
            parts = ([Part(kind="text", text=answer)] if answer else []) + \
                    ([meta_part] if meta_part else [])
            yield TaskEvent(kind="artifact", taskId=task.taskId,
                            artifact=Artifact(artifactId=aid, name="agent-output",
                                              description=f"{self.name} 的输出（requiresReview=True）",
                                              parts=parts))

        if stop == "cancelled":
            yield TaskEvent(kind="status", taskId=task.taskId,
                            state=TaskState.CANCELED, final=True)
        elif stop == "refusal":
            # ★★ 拒绝【不是】"干完了"。2026-10-15 实测（WorkBuddy 未登录时）：
            #    对面回 stopReason="refusal"，真正的错因塞在
            #    result._meta["codebuddy.ai/errorMessage"] 里
            #    （形如 {"code":-32000,"message":"Authentication required"}），
            #    而且这一轮【一个 agent_message_chunk 都没有】。
            #    原来一律映射成 COMPLETED → 调用方看到"成功"、artifacts=0。
            #    这正是教案点名的【静默失败】：没有报错、没有超时，只是错的。
            #    ⚠️ 代价说清楚：如果模型是"带正文的礼貌拒绝"，正文已经作为
            #       artifact 发出去了，这里仍然会判本次【失败】。取"宁可不把
            #       拒绝当交付物"这一边 —— 反过来是静默的错。
            raise BackendFailure("agent 拒绝了这一轮（stopReason=refusal）",
                                 retryable=False,
                                 detail=self._refusal_detail(resp),
                                 code="agent_refusal")
        else:
            yield TaskEvent(kind="status", taskId=task.taskId,
                            state=TaskState.COMPLETED, final=True)

    async def cancel(self, task: Task) -> None:
        sess = await self._ensure()
        sid = self._session_by_ctx.get(task.contextId)
        if sid:
            await sess.notify("session/cancel", {"sessionId": sid})

    # ── 小工具 ────────────────────────────────────────────────

    @staticmethod
    def _text_of(msg: Message) -> str:
        return "".join(p.text or "" for p in msg.parts if p.kind == "text")

    @staticmethod
    def _refusal_detail(resp: dict) -> str:
        """从 result._meta 里把【厂商自己命名空间】的错因捞出来。

        实测 WorkBuddy 用 `codebuddy.ai/errorMessage`；按后缀认，不写死厂商名。
        目的是让失败【可诊断】—— 否则只剩一句"refused"，人根本不知道是没登录。
        """
        meta = (resp.get("result") or {}).get("_meta") or {}
        for k, v in meta.items():
            if str(k).endswith("/errorMessage") and isinstance(v, str):
                return v[:300]
        return ""

    @staticmethod
    def _text_of_content(content: Any) -> str:
        if isinstance(content, dict):
            return content.get("text") or ""
        if isinstance(content, list):
            return "".join(c.get("text", "") for c in content if isinstance(c, dict))
        return ""

    @staticmethod
    def _is_allow(answer: Message) -> bool:
        t = "".join(p.text or "" for p in answer.parts).strip().lower()
        return t in {"y", "yes", "allow", "ok", "放行", "允许", "同意", "是", "1"}

    @staticmethod
    def _describe(params: dict) -> str:
        tool = params.get("toolCall") or {}
        title = tool.get("title") or params.get("description") or "（未提供描述）"
        opts = ", ".join(f"{o.get('kind')}" for o in (params.get("options") or []))
        return (f"[需要放行] {title}\n可选：{opts}\n"
                f"回复 yes/allow 或 no/reject")
