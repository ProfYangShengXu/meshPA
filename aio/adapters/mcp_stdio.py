"""对外部 stdio 子进程的适配：起进程、握手、调用、取原始 content。

常驻网关（--serve）里同一个工具会被反复调用。这里在进程内按
``entry.id + exec_ref 签名(command/args/cwd/env)`` 复用一条 MCP stdio 会话：
会话绑在独立线程的常驻事件循环上，SDK 的 ClientSession 仍在同一个
owner task 里进出上下文（anyio cancel scope 必须由进入的 task 退出）。
CLI 单次调用虽然也走同一个适配器，但进程退出时由 atexit 统一回收。
"""

from __future__ import annotations

import asyncio
import atexit
import concurrent.futures
import os
import sys
import threading
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Callable

from adapters.registry import expand_command
from core.models import Entry, ExecutionResult

DEFAULT_IDLE_TTL = 300.0


def _run_async(factory: Callable[[], Any]) -> Any:
    """在当前线程没有事件循环时直接跑；有循环（协议层）时换线程跑。"""

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(factory())
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(lambda: asyncio.run(factory()))
        return future.result()


@dataclass(frozen=True)
class _StdioTarget:
    command: str
    args: tuple[str, ...]
    cwd: str | None
    env: tuple[tuple[str, str], ...]


@dataclass
class _CallRequest:
    tool_name: str
    arguments: dict[str, Any]
    timeout: float
    future: asyncio.Future


class _SessionRecord:
    def __init__(self, key: Any, target: _StdioTarget, timeout: float, loop: asyncio.AbstractEventLoop) -> None:
        self.key = key
        self.target = target
        self.timeout = timeout
        self.loop = loop
        self.task: asyncio.Task | None = None
        self.queue: asyncio.Queue = asyncio.Queue()
        self.ready: asyncio.Future = loop.create_future()
        self.process: Any = None
        self.session: Any = None
        self.closed = False
        self.closing = False
        self.dead = False
        self.stop_requested = False
        self.current_request: _CallRequest | None = None
        self.idle_handle: asyncio.TimerHandle | None = None
        self.last_used = loop.time()


def _process_alive(process: Any) -> bool:
    if process is None:
        # 测试里的假 mcp 包没有真实子进程；以会话记录状态为准。
        return True
    popen = getattr(process, "popen", None)
    if popen is not None:  # Windows FallbackProcess
        try:
            return popen.poll() is None
        except Exception:
            return True
    try:
        return getattr(process, "returncode") is None
    except Exception:
        return True


def _fail_request(req: _CallRequest | None, exc: BaseException) -> None:
    if req is None or req.future.done():
        return
    error: Exception
    if isinstance(exc, Exception):
        error = exc
    else:
        error = ConnectionError(f"stdio 会话已关闭: {type(exc).__name__}")
    req.future.set_exception(error)


@asynccontextmanager
async def _stdio_process_client(params: Any, holder: dict[str, Any]):
    """与 mcp.client.stdio.stdio_client 相同的传输，但把 process 暴露出来。

    协议层仍完全交给 SDK 的 ClientSession；这里只多保留进程句柄，
    以便池子能判断存活、TTL 回收和等待子进程退出。
    """

    import anyio
    from mcp import types
    import mcp.client.stdio as s

    read_stream_writer, read_stream = anyio.create_memory_object_stream(0)
    write_stream, write_stream_reader = anyio.create_memory_object_stream(0)

    try:
        command = s._get_executable_command(params.command)
        process = await s._create_platform_compatible_process(
            command=command,
            args=params.args,
            env=(
                {**s.get_default_environment(), **params.env}
                if params.env is not None
                else s.get_default_environment()
            ),
            errlog=sys.stderr,
            cwd=params.cwd,
        )
    except OSError:
        await read_stream.aclose()
        await write_stream.aclose()
        await read_stream_writer.aclose()
        await write_stream_reader.aclose()
        raise

    holder["process"] = process

    async def stdout_reader() -> None:
        assert process.stdout, "Opened process is missing stdout"
        try:
            async with read_stream_writer:
                buffer = ""
                async for chunk in s.TextReceiveStream(
                    process.stdout,
                    encoding=params.encoding,
                    errors=params.encoding_error_handler,
                ):
                    lines = (buffer + chunk).split("\n")
                    buffer = lines.pop()
                    for line in lines:
                        try:
                            message = types.JSONRPCMessage.model_validate_json(line)
                        except Exception as exc:  # pragma: no cover
                            await read_stream_writer.send(exc)
                            continue
                        await read_stream_writer.send(s.SessionMessage(message=message))
        except anyio.ClosedResourceError:  # pragma: no cover
            await anyio.lowlevel.checkpoint()

    async def stdin_writer() -> None:
        assert process.stdin, "Opened process is missing stdin"
        try:
            async with write_stream_reader:
                async for session_message in write_stream_reader:
                    payload = session_message.message.model_dump_json(by_alias=True, exclude_none=True)
                    await process.stdin.send(
                        (payload + "\n").encode(
                            encoding=params.encoding,
                            errors=params.encoding_error_handler,
                        )
                    )
        except anyio.ClosedResourceError:  # pragma: no cover
            await anyio.lowlevel.checkpoint()

    async with (anyio.create_task_group() as tg, process):
        tg.start_soon(stdout_reader)
        tg.start_soon(stdin_writer)
        try:
            yield read_stream, write_stream
        finally:
            # 与 SDK 相同的 stdio 关闭顺序：关 stdin → 等退出 → 超时杀进程树。
            if process.stdin:  # pragma: no branch
                try:
                    await process.stdin.aclose()
                except Exception:  # pragma: no cover
                    pass
            try:
                with anyio.fail_after(s.PROCESS_TERMINATION_TIMEOUT):
                    await process.wait()
            except TimeoutError:
                await s._terminate_process_tree(process)
            except ProcessLookupError:  # pragma: no cover
                pass
            await read_stream.aclose()
            await write_stream.aclose()
            await read_stream_writer.aclose()
            await write_stream_reader.aclose()


class StdioSessionPool:
    """单进程内的 MCP stdio 会话池。"""

    def __init__(self, idle_ttl: float = DEFAULT_IDLE_TTL) -> None:
        self.idle_ttl = float(idle_ttl)
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._sessions: dict[Any, _SessionRecord] = {}
        self._terminated = False
        atexit.register(self._atexit_close)

    # -- event loop plumbing ---------------------------------------------

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        with self._lock:
            if self._loop is not None and self._thread is not None and self._thread.is_alive():
                return self._loop
            loop = asyncio.new_event_loop()
            thread = threading.Thread(
                target=self._run_loop,
                args=(loop,),
                name="mcp-stdio-session-pool",
                daemon=True,
            )
            thread.start()
            self._loop = loop
            self._thread = thread
            return loop

    @staticmethod
    def _run_loop(loop: asyncio.AbstractEventLoop) -> None:
        asyncio.set_event_loop(loop)
        loop.run_forever()

    def _atexit_close(self) -> None:
        try:
            self.close_all(timeout=10.0)
        except Exception:
            pass

    # -- lifecycle --------------------------------------------------------

    def close_all(self, timeout: float = 15.0) -> None:
        """显式关闭池内所有会话并等待子进程退出；之后仍可重新建池。"""

        with self._lock:
            loop = self._loop
            thread = self._thread
        if loop is None:
            return
        try:
            future = asyncio.run_coroutine_threadsafe(self._close_all_coro(), loop)
            future.result(timeout=timeout)
        except Exception:
            pass
        with self._lock:
            try:
                loop.call_soon_threadsafe(loop.stop)
            except RuntimeError:
                pass
            if thread is not None:
                thread.join(timeout=timeout)
            try:
                if not loop.is_running():
                    loop.close()
            except Exception:
                pass
            if self._loop is loop:
                self._loop = None
            if self._thread is thread:
                self._thread = None

    async def _close_all_coro(self) -> None:
        records = list(self._sessions.values())
        for rec in records:
            self._begin_close(rec)
        if records:
            await asyncio.gather(
                *(rec.task for rec in records if rec.task is not None),
                return_exceptions=True,
            )
        self._sessions.clear()

    def active_count(self) -> int:
        with self._lock:
            loop = self._loop
        if loop is None or not loop.is_running():
            return 0
        try:
            future = asyncio.run_coroutine_threadsafe(self._active_count_coro(), loop)
            return int(future.result(timeout=2.0))
        except Exception:
            return 0

    async def _active_count_coro(self) -> int:
        return len([r for r in self._sessions.values() if not r.closed])

    def active_pids(self) -> list[int]:
        with self._lock:
            loop = self._loop
        if loop is None or not loop.is_running():
            return []
        try:
            future = asyncio.run_coroutine_threadsafe(self._active_pids_coro(), loop)
            return list(future.result(timeout=2.0))
        except Exception:
            return []

    async def _active_pids_coro(self) -> list[int]:
        pids: list[int] = []
        for rec in self._sessions.values():
            if rec.closed:
                continue
            try:
                pids.append(int(rec.process.pid))
            except Exception:
                pass
        return pids

    # -- synchronous entry used by the adapter ---------------------------

    def call(
        self,
        key: Any,
        target: _StdioTarget,
        tool_name: str,
        arguments: dict[str, Any],
        timeout: float,
    ) -> Any:
        loop = self._ensure_loop()
        future = asyncio.run_coroutine_threadsafe(
            self._call_with_pool(key, target, tool_name, arguments, timeout),
            loop,
        )
        try:
            return future.result(timeout=timeout + 5.0)
        except concurrent.futures.TimeoutError:
            future.cancel()
            raise TimeoutError(f"调用超时（{timeout:g}s）")

    def _cancel_idle(self, rec: _SessionRecord) -> None:
        handle = rec.idle_handle
        if handle is not None:
            rec.idle_handle = None
            handle.cancel()

    def _schedule_idle(self, rec: _SessionRecord) -> None:
        self._cancel_idle(rec)
        ttl = self.idle_ttl
        if ttl is None or ttl <= 0 or rec.closed or rec.closing:
            return
        rec.last_used = rec.loop.time()
        rec.idle_handle = rec.loop.call_later(ttl, self._on_idle_expired, rec)

    def _on_idle_expired(self, rec: _SessionRecord) -> None:
        if rec.closed or rec.closing:
            return
        rec.idle_handle = None
        self._begin_close(rec)

    def _begin_close(self, rec: _SessionRecord) -> None:
        self._cancel_idle(rec)
        rec.closing = True
        if not rec.stop_requested:
            rec.stop_requested = True
            try:
                rec.queue.put_nowait(None)
            except Exception:
                pass

    async def _close_record(self, rec: _SessionRecord | None, *, cancel: bool = False) -> None:
        if rec is None:
            return
        self._cancel_idle(rec)
        rec.closing = True
        if rec.task is not None and not rec.task.done():
            if cancel:
                rec.task.cancel()
            else:
                self._begin_close(rec)
        if rec.task is not None:
            try:
                await rec.task
            except BaseException:
                pass
        if self._sessions.get(rec.key) is rec:
            self._sessions.pop(rec.key, None)

    # -- session owner task ----------------------------------------------

    async def _run_session(self, rec: _SessionRecord, timeout: float) -> None:
        holder: dict[str, Any] = {}
        watcher: asyncio.Task | None = None
        failure: BaseException | None = None
        try:
            from mcp import ClientSession
            import mcp.client.stdio as stdio_mod
            from mcp.client.stdio import StdioServerParameters

            params = StdioServerParameters(
                command=rec.target.command,
                args=list(rec.target.args),
                env=dict(rec.target.env),
                cwd=rec.target.cwd or None,
            )
            transport: Any
            if hasattr(stdio_mod, "_create_platform_compatible_process"):
                transport = _stdio_process_client(params, holder)
            else:
                # 单元测试里用内存假 mcp 包时，保留原来的 stdio_client 入口。
                transport = stdio_mod.stdio_client(params)

            async with transport as streams:
                read_stream, write_stream = streams
                rec.process = holder.get("process")
                watcher = asyncio.create_task(self._watch_process(rec))
                async with ClientSession(
                    read_stream,
                    write_stream,
                    read_timeout_seconds=timedelta(seconds=timeout),
                ) as session:
                    rec.session = session
                    await asyncio.wait_for(session.initialize(), timeout=timeout + 1.0)
                    rec.ready.set_result(None)
                    self._schedule_idle(rec)
                    while True:
                        req = await rec.queue.get()
                        if req is None:
                            break
                        if rec.closing or rec.dead or not _process_alive(rec.process):
                            rec.dead = True
                            _fail_request(req, ConnectionError("stdio 会话已断开"))
                            continue
                        self._cancel_idle(rec)
                        rec.current_request = req
                        try:
                            result = await asyncio.wait_for(
                                session.call_tool(req.tool_name, arguments=req.arguments),
                                timeout=req.timeout + 1.0,
                            )
                        except Exception as exc:
                            _fail_request(req, exc)
                            if not _process_alive(rec.process) or rec.dead:
                                rec.dead = True
                                break
                        else:
                            if not req.future.done():
                                req.future.set_result(result)
                        finally:
                            rec.current_request = None
                        self._schedule_idle(rec)
        except BaseException as exc:  # 启动失败 / 被取消
            failure = exc
            if not rec.ready.done():
                rec.ready.set_exception(exc if isinstance(exc, Exception) else ConnectionError("stdio 会话已取消"))
            elif rec.current_request is not None:
                _fail_request(rec.current_request, exc)
        finally:
            rec.closed = True
            rec.closing = True
            self._cancel_idle(rec)
            if rec.current_request is not None:
                _fail_request(
                    rec.current_request,
                    failure or ConnectionError("stdio 会话已关闭"),
                )
                rec.current_request = None
            while True:
                try:
                    item = rec.queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
                if isinstance(item, _CallRequest):
                    _fail_request(item, failure or ConnectionError("stdio 会话已关闭"))
            if watcher is not None:
                watcher.cancel()
                try:
                    await watcher
                except BaseException:
                    pass
            if self._sessions.get(rec.key) is rec:
                self._sessions.pop(rec.key, None)

    async def _watch_process(self, rec: _SessionRecord) -> None:
        if rec.process is None:
            return
        while not rec.closed and not rec.closing:
            if not _process_alive(rec.process):
                rec.dead = True
                req = rec.current_request
                if req is not None:
                    _fail_request(req, ConnectionError("stdio 子进程已退出"))
                    if rec.task is not None and not rec.task.done():
                        rec.task.cancel()
                else:
                    self._begin_close(rec)
                return
            await asyncio.sleep(0.05)

    # -- public async pool call ------------------------------------------

    async def _create_session(self, key: Any, target: _StdioTarget, timeout: float) -> _SessionRecord:
        loop = asyncio.get_running_loop()
        rec = _SessionRecord(key, target, timeout, loop)
        rec.task = loop.create_task(self._run_session(rec, timeout))
        self._sessions[key] = rec
        try:
            await asyncio.wait_for(asyncio.shield(rec.ready), timeout=timeout + 1.0)
        except BaseException:
            await self._close_record(rec, cancel=True)
            raise
        return rec

    def _usable(self, rec: _SessionRecord, loop: asyncio.AbstractEventLoop) -> bool:
        if rec.closed or rec.closing or rec.dead:
            return False
        if not _process_alive(rec.process):
            return False
        if self.idle_ttl is not None and self.idle_ttl > 0:
            if loop.time() - rec.last_used > self.idle_ttl:
                return False
        return True

    async def _call_with_pool(
        self,
        key: Any,
        target: _StdioTarget,
        tool_name: str,
        arguments: dict[str, Any],
        timeout: float,
    ) -> Any:
        loop = asyncio.get_running_loop()
        existing = self._sessions.get(key)
        had_dead = False
        if existing is not None and not self._usable(existing, loop):
            had_dead = True
            await self._close_record(existing)

        # 池里的会话已经死了：丢掉并重连一次；若本来没有坏会话，
        # 首次连接失败也允许重试一次。第二次失败直接抛出，不无限重试。
        attempts = 1 if had_dead else 2
        last_exc: BaseException | None = None
        for attempt in range(attempts):
            rec = self._sessions.get(key)
            if rec is not None and not self._usable(rec, loop):
                await self._close_record(rec)
                rec = None
            try:
                if rec is None:
                    rec = await self._create_session(key, target, timeout)
                self._cancel_idle(rec)
                call_future: asyncio.Future = loop.create_future()
                req = _CallRequest(tool_name, dict(arguments), timeout, call_future)
                rec.queue.put_nowait(req)
                return await call_future
            except TimeoutError:
                if rec is not None:
                    await self._close_record(rec, cancel=True)
                raise
            except Exception as exc:
                last_exc = exc
                if rec is not None:
                    await self._close_record(rec, cancel=True)
                if attempt + 1 < attempts:
                    continue
                raise
        if last_exc is not None:
            raise last_exc
        raise ConnectionError("stdio 会话不可用")


def _make_target(command: str, args: list[str], cwd: str | None, env: dict[str, str]) -> _StdioTarget:
    return _StdioTarget(
        command=command,
        args=tuple(args),
        cwd=cwd or None,
        env=tuple(sorted(env.items())),
    )


class McpStdioAdapter:
    def __init__(
        self,
        *,
        use_pool: bool = True,
        idle_ttl: float = DEFAULT_IDLE_TTL,
        pool_enabled: bool | None = None,
        ttl: float | None = None,
    ) -> None:
        if pool_enabled is not None:
            use_pool = pool_enabled
        if ttl is not None:
            idle_ttl = ttl
        self.use_pool = bool(use_pool)
        self.pool: StdioSessionPool | None = StdioSessionPool(idle_ttl=idle_ttl) if self.use_pool else None

    def close_all(self) -> None:
        if self.pool is not None:
            self.pool.close_all()

    def invoke(self, entry: Entry, arguments: dict[str, Any], file_path: str | None = None) -> ExecutionResult:
        ref = entry.exec_ref
        command = expand_command(str(ref.get("command", "")))
        args = [str(x) for x in (ref.get("args") or [])]
        tool_name = str(ref.get("tool") or entry.name)
        # 默认超时按冷启动定：实测 `import servers.shell_server` 3.4s、
        # 起 server 到 initialize 完成 real 12.0s，旧的 5s 会在第一次真调用上必超时。
        timeout = float(ref.get("timeout", 30))
        env = dict(os.environ)
        env.update({str(k): str(v) for k, v in (ref.get("env") or {}).items()})
        if not command:
            return ExecutionResult(False, stage="connect", stderr="stdio 条目缺少 command")

        if self.use_pool and self.pool is not None:
            target = _make_target(command, args, ref.get("cwd"), env)
            key = (entry.id, target.command, target.args, target.cwd, target.env)
            try:
                result = self.pool.call(key, target, tool_name, arguments, timeout)
            except TimeoutError:
                return ExecutionResult(False, stage="timeout", stderr=f"调用超时（{timeout:g}s）", retryable=True)
            except Exception as exc:
                return ExecutionResult(
                    False,
                    stage="connect",
                    stderr=f"{type(exc).__name__}: {exc}",
                    retryable=False,
                )
            return _execution_result(result)

        # 对照/无池路径：保持旧的每次新建进程语义。
        async def _call() -> Any:
            from mcp import ClientSession
            from mcp.client.stdio import StdioServerParameters, stdio_client

            params = StdioServerParameters(command=command, args=args, env=env, cwd=ref.get("cwd") or None)
            async with stdio_client(params) as (read_stream, write_stream):
                async with ClientSession(
                    read_stream,
                    write_stream,
                    read_timeout_seconds=timedelta(seconds=timeout),
                ) as session:
                    await session.initialize()
                    return await session.call_tool(tool_name, arguments=arguments)

        try:
            result = _run_async(lambda: asyncio.wait_for(_call(), timeout=timeout + 1.0))
        except asyncio.TimeoutError:
            return ExecutionResult(False, stage="timeout", stderr=f"调用超时（{timeout:g}s）", retryable=True)
        except Exception as exc:  # 连接失败、进程退出、协议错误
            return ExecutionResult(False, stage="connect", stderr=f"{type(exc).__name__}: {exc}", retryable=False)
        return _execution_result(result)


def _execution_result(result: Any) -> ExecutionResult:
    content = [_content_dict(item) for item in (result.content or [])]
    text = "\n".join(c.get("text", "") for c in content if c.get("type") == "text")
    if getattr(result, "isError", False):
        return ExecutionResult(False, output=text, content=content, stage="call", stderr=text or "外部工具返回 isError")
    return ExecutionResult(True, output=text, content=content)


def _content_dict(item: Any) -> dict[str, Any]:
    if hasattr(item, "model_dump"):
        data = item.model_dump(exclude_none=True)
        if isinstance(data, dict):
            data.pop("annotations", None)
            data.pop("_meta", None)
            return data
    if isinstance(item, dict):
        return dict(item)
    return {"type": "text", "text": str(item)}
