"""L4 前门：桥只接受已授权宿主调用（A15，§4.4「执行边界」）。

为什么不是一个 `if request.client.host != "127.0.0.1"`：
    HTTP 回环连接的 `request.client.host` **永远是 127.0.0.1**，对端的 uid / pid
    一个都拿不到。所以"本地调用方白名单"要想真的按 uid / 进程名判断，只能在
    AF_UNIX 上做 —— 内核在 `accept()` 时把对端凭据塞进 SO_PEERCRED（pid/uid/gid），
    再读 `/proc/<pid>/comm`（+ `/proc/<pid>/exe`）就是进程名。

于是本模块是桥的**前门**，不是一个中间件：
    宿主 ──AF_UNIX──▶ 前门（本模块：验身份 → 审计）──TCP──▶ 127.0.0.1:8791（现有桥）

    不匹配 → 直接回 HTTP 403 + JSON-RPC 错误 -32003，**一个字节都不转给桥**，
             所以桥根本看不到 message/send，也就不会建票。

配置形态（`callers.yaml`，见 `callers.example.yaml`）：

    version: 1
    enforce: true                      # 只接受 true；默认拒绝
    socket: /run/contactor/bridge.sock # 前门监听的 AF_UNIX 路径
    upstream: 127.0.0.1:8791           # 现有桥的 TCP 地址
    audit: /var/log/contactor/callers.jsonl
    callers:
      - name: dsh-host                 # 谁
        uid: [0, 1000]                 # 以什么身份（uid）
        process: ["dsh", "node"]       # 进程名（comm 或 exe 的 basename，支持 glob）
        paths:                         # 它能被授权写到哪（交给执行端做只读根 + 可写 bind）
          - /mnt/d/code/xys-superagent-prototype
      - name: workbuddy
        uid: [1000]
        process: ["WorkBuddy.exe"]
        token_env: CONTACTOR_TOKEN_WORKBUDDY   # 双因素：进程名 + 环境里的共享 token

三条纪律：
  ① **默认拒绝**：配置文件不存在 / `enforce` 不是 true / callers 为空 → 拒绝启动，
     绝不"静默全放行"。
  ② **不做成"每次调工具问人"**：白名单是**预先授权**，命中即放行；这里没有任何
     交互式审批。高影响操作按预先授权范围处理，普通已授权项目测试不需要再问。
  ③ **失败可归因**：每次连接（放行或拒绝）都写一行 JSONL：谁（name）、以什么
     身份（uid/pid/comm/exe）、要干什么（JSON-RPC method）、写到哪（paths）、
     为什么（reason）。审计日志不放 body、不放密钥。

平台：SO_PEERCRED 是 Linux 的；Windows 上 `peer_credentials` 会明确报错而不是
假装验过。Windows 部署要么用 token 走回环（见 `authorize` 的 token 分支），
要么把前门放进 WSL / 容器。
"""

from __future__ import annotations

import argparse
import datetime as _dt
import fnmatch
import hmac
import json
import os
import socket
import struct
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import yaml

#: JSON-RPC 错误码：调用方未授权。桥自己的错误码从 -32001 / -32002 起，
#: 这里用 -32003 以便和"任务不存在 / 不可取消"区分。
UNAUTHORIZED = -32003

MAX_HEAD_BYTES = 64 * 1024
MAX_BODY_BYTES = 1024 * 1024


# ─────────────────────────── 身份 ────────────────────────────


@dataclass(frozen=True)
class Peer:
    """内核告诉我们的对端身份。pid 只在 AF_UNIX 上有意义。"""

    uid: int
    gid: int
    pid: int
    comm: str = ""
    exe: str = ""
    transport: str = "unix"

    @property
    def names(self) -> tuple[str, ...]:
        """进程名字的几个来源：comm（15 字符截断）与 exe 的 basename。"""

        out = []
        for value in (self.comm, self.exe):
            if value and value not in out:
                out.append(value)
        return tuple(out)

    def to_dict(self) -> dict[str, Any]:
        return {
            "uid": self.uid,
            "gid": self.gid,
            "pid": self.pid,
            "comm": self.comm,
            "exe": self.exe,
            "transport": self.transport,
        }


def _proc_value(pid: int, name: str) -> str:
    try:
        return Path(f"/proc/{pid}/{name}").read_text("utf-8", errors="replace").strip()
    except OSError:
        return ""


def peer_credentials(conn: socket.socket) -> Peer:
    """从已 accept 的 AF_UNIX 连接拿 uid/gid/pid，再补进程名。"""

    if not hasattr(socket, "SO_PEERCRED"):
        raise RuntimeError(
            "SO_PEERCRED not available on this platform: cannot verify the "
            "caller's uid/pid; use an AF_UNIX front door on Linux/WSL instead "
            "of trusting 127.0.0.1"
        )
    if conn.family != socket.AF_UNIX:
        # 回环 TCP：内核不给对端凭据。宁可拒绝，也不要"看起来验过了"。
        raise RuntimeError(
            "peer credentials are only available on AF_UNIX sockets; "
            "a loopback TCP caller cannot be identified"
        )
    raw = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    pid, uid, gid = struct.unpack("3i", raw)
    exe_path = ""
    try:
        exe_path = os.readlink(f"/proc/{pid}/exe")
    except OSError:
        exe_path = ""
    return Peer(
        uid=uid,
        gid=gid,
        pid=pid,
        comm=_proc_value(pid, "comm"),
        exe=os.path.basename(exe_path),
    )


# ─────────────────────────── 白名单 ────────────────────────────


@dataclass(frozen=True)
class Caller:
    name: str
    uids: frozenset[int]
    processes: tuple[str, ...]
    paths: tuple[str, ...] = ()
    token_env: str = ""

    def matches(self, peer: Peer) -> bool:
        if peer.uid not in self.uids:
            return False
        return any(
            fnmatch.fnmatchcase(name, pattern)
            for name in peer.names
            for pattern in self.processes
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "uid": sorted(self.uids),
            "process": list(self.processes),
            "paths": list(self.paths),
            "token_env": self.token_env,
        }


@dataclass(frozen=True)
class Decision:
    allowed: bool
    caller: str | None
    reason: str
    paths: tuple[str, ...] = ()
    code: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "caller": self.caller,
            "reason": self.reason,
            "paths": list(self.paths),
            "code": self.code,
        }


class PolicyError(ValueError):
    """callers.yaml 不可用。启动期就炸，不等到第一条请求。"""


@dataclass(frozen=True)
class Policy:
    callers: tuple[Caller, ...] = ()
    socket_path: str = ""
    upstream: tuple[str, object] = ("127.0.0.1", 8791)
    audit_path: str = ""
    socket_mode: int = 0o660
    enforce: bool = True

    # -- 解析 ---------------------------------------------------------------

    @classmethod
    def load(cls, path: str | os.PathLike[str]) -> "Policy":
        raw = yaml.safe_load(Path(path).read_text("utf-8")) or {}
        if not isinstance(raw, dict):
            raise PolicyError("callers.yaml 的根必须是映射")
        if raw.get("enforce") is not True:
            raise PolicyError(
                "callers.yaml 必须写 enforce: true（默认拒绝）；"
                "不允许静默关闭调用方校验"
            )
        callers_raw = raw.get("callers")
        if not isinstance(callers_raw, list) or not callers_raw:
            raise PolicyError("callers 必须是非空列表；空名单 = 全拒绝，不许当成全放行")
        callers = tuple(_parse_caller(item, index) for index, item in enumerate(callers_raw))
        names = [c.name for c in callers]
        if len(set(names)) != len(names):
            raise PolicyError(f"caller 名字重复：{names}")
        upstream = _parse_upstream(raw.get("upstream", "127.0.0.1:8791"))
        mode = raw.get("socket_mode", 0o660)
        if not isinstance(mode, int) or not 0 <= mode <= 0o777:
            raise PolicyError("socket_mode 必须是 0..0o777 的整数")
        return cls(
            callers=callers,
            socket_path=str(raw.get("socket") or ""),
            upstream=upstream,
            audit_path=str(raw.get("audit") or ""),
            socket_mode=mode,
            enforce=True,
        )

    # -- 判定 ---------------------------------------------------------------

    def authorize(self, peer: Peer, token: str = "") -> Decision:
        by_uid = [c for c in self.callers if peer.uid in c.uids]
        if not by_uid:
            return Decision(False, None, "unknown_uid", code=UNAUTHORIZED)
        by_name = [c for c in by_uid if c.matches(peer)]
        if not by_name:
            return Decision(False, None, "process_not_allowed", code=UNAUTHORIZED)
        # 有 token_env 的条目要求双因素：进程名对了也要 token 对。
        for caller in by_name:
            if not caller.token_env:
                return Decision(True, caller.name, "ok", caller.paths)
            expected = os.environ.get(caller.token_env, "")
            if not expected:
                # 配置说"要 token"，环境里没有 → 这是部署错误，不能放行。
                continue
            if hmac.compare_digest(token, expected):
                return Decision(True, caller.name, "ok", caller.paths)
        if any(c.token_env for c in by_name):
            return Decision(False, by_name[0].name, "bad_token", code=UNAUTHORIZED)
        return Decision(False, None, "process_not_allowed", code=UNAUTHORIZED)

    def summary(self) -> dict[str, Any]:
        return {
            "enforce": self.enforce,
            "socket": self.socket_path,
            "upstream": f"{self.upstream[0]}:{self.upstream[1]}",
            "audit": self.audit_path,
            "callers": [c.to_dict() for c in self.callers],
        }


def _parse_caller(item: Any, index: int) -> Caller:
    if not isinstance(item, dict):
        raise PolicyError(f"callers[{index}] 必须是映射")
    name = item.get("name")
    if not isinstance(name, str) or not name.strip():
        raise PolicyError(f"callers[{index}].name 必须是非空字符串")
    uids_raw = item.get("uid", item.get("uids"))
    if isinstance(uids_raw, int):
        uids_raw = [uids_raw]
    if not isinstance(uids_raw, list) or not uids_raw or not all(
        isinstance(u, int) and not isinstance(u, bool) and u >= 0 for u in uids_raw
    ):
        raise PolicyError(f"callers[{index}].uid 必须是 uid 或 uid 列表")
    processes = item.get("process", item.get("processes"))
    if isinstance(processes, str):
        processes = [processes]
    if not isinstance(processes, list) or not processes or not all(
        isinstance(p, str) and p.strip() for p in processes
    ):
        raise PolicyError(f"callers[{index}].process 必须是非空进程名列表（支持 glob）")
    paths_raw = item.get("paths", [])
    if isinstance(paths_raw, str):
        paths_raw = [paths_raw]
    if not isinstance(paths_raw, list) or not all(
        isinstance(p, str) and p.strip() for p in paths_raw
    ):
        raise PolicyError(f"callers[{index}].paths 必须是路径列表")
    for p in paths_raw:
        if not os.path.isabs(p):
            raise PolicyError(f"callers[{index}].paths 里的 {p!r} 不是绝对路径")
    token_env = item.get("token_env", "")
    if not isinstance(token_env, str):
        raise PolicyError(f"callers[{index}].token_env 必须是字符串")
    return Caller(
        name=name,
        uids=frozenset(uids_raw),
        processes=tuple(processes),
        paths=tuple(paths_raw),
        token_env=token_env,
    )


def _parse_upstream(value: Any) -> tuple[str, object]:
    """``host:port``（桥还在 TCP 上）或 ``unix:/path``（A15 推荐：桥只听文件套接字）。"""

    if isinstance(value, str) and value.startswith("unix:"):
        path = value[len("unix:"):].strip()
        if not path:
            raise PolicyError("upstream=unix: 后面必须跟套接字路径")
        return "unix", path
    if isinstance(value, (list, tuple)) and len(value) == 2:
        host, port = value
    elif isinstance(value, str) and ":" in value:
        host, _, port_s = value.rpartition(":")
        port = int(port_s)
    else:
        raise PolicyError(f"upstream 必须是 host:port 或 unix:/path，得到 {value!r}")
    if not isinstance(host, str) or not host or not 0 < int(port) < 65536:
        raise PolicyError(f"upstream 无效：{value!r}")
    return host, int(port)


def _upstream_label(upstream: tuple[str, object]) -> str:
    if upstream[0] == "unix":
        return f"unix:{upstream[1]}"
    return f"{upstream[0]}:{upstream[1]}"


def _connect(upstream: tuple[str, object]) -> socket.socket:
    if upstream[0] == "unix":
        conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        conn.settimeout(10.0)
        try:
            conn.connect(str(upstream[1]))
        except OSError:
            conn.close()
            raise
        return conn
    return socket.create_connection((upstream[0], int(upstream[1])), timeout=10.0)


# ─────────────────────────── 请求读取 ────────────────────────────


class BadRequest(ValueError):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


@dataclass
class RawRequest:
    head: bytes
    body: bytes
    method: str | None = None
    rpc_id: Any = None
    token: str = ""

    @property
    def payload(self) -> bytes:
        return self.head + self.body


_HEADER_END = b"\r\n\r\n"


def _parse_token(head: bytes) -> str:
    for line in head.split(b"\r\n")[1:]:
        if b":" not in line:
            continue
        key, _, value = line.partition(b":")
        key = key.strip().lower()
        value = value.strip()
        if key == b"x-contactor-token":
            return value.decode("latin-1")
        if key == b"authorization":
            text = value.decode("latin-1")
            if text.lower().startswith("bearer "):
                return text[7:].strip()
    return ""


def _read_exact(conn: socket.socket, buffer: bytes, need: int) -> bytes:
    while len(buffer) < need:
        chunk = conn.recv(min(65536, need - len(buffer)))
        if not chunk:
            raise BadRequest(400, "truncated body")
        buffer += chunk
    return buffer


def read_request(conn: socket.socket, timeout_s: float = 10.0) -> RawRequest:
    conn.settimeout(timeout_s)
    buffer = b""
    while _HEADER_END not in buffer:
        chunk = conn.recv(4096)
        if not chunk:
            raise BadRequest(400, "empty request")
        buffer += chunk
        if len(buffer) > MAX_HEAD_BYTES:
            raise BadRequest(431, "request head too large")
    head, rest = buffer.split(_HEADER_END, 1)
    head += _HEADER_END

    length = 0
    for line in head.split(b"\r\n")[1:]:
        if b":" not in line:
            continue
        key, _, value = line.partition(b":")
        key = key.strip().lower()
        if key == b"transfer-encoding":
            # 分块请求体不在本前门的处理范围内；与其悄悄截断，不如明说。
            raise BadRequest(411, "chunked request bodies are not supported; send Content-Length")
        if key == b"content-length":
            try:
                length = int(value.strip())
            except ValueError as exc:
                raise BadRequest(400, "bad Content-Length") from exc
    if length < 0 or length > MAX_BODY_BYTES:
        raise BadRequest(413, "body too large")
    buffer = _read_exact(conn, rest, length)
    body = buffer[:length]

    request = RawRequest(head=head, body=body, token=_parse_token(head))
    try:
        envelope = json.loads(body or b"{}")
    except (ValueError, TypeError):
        return request
    if isinstance(envelope, dict):
        request.method = envelope.get("method") if isinstance(envelope.get("method"), str) else None
        request.rpc_id = envelope.get("id")
    return request


# ─────────────────────────── 前门 ────────────────────────────


class CallerGate:
    """AF_UNIX 前门：验身份 → 审计 → 转发到 upstream。"""

    def __init__(
        self,
        policy: Policy,
        *,
        socket_path: str | None = None,
        upstream: tuple[str, object] | None = None,
        audit_path: str | None = None,
        logger: Callable[..., None] | None = None,
    ) -> None:
        self.policy = policy
        self.socket_path = socket_path or policy.socket_path
        if not self.socket_path:
            raise PolicyError("没有 socket 路径：callers.yaml 里写 socket，或传 --socket")
        self.upstream = upstream or policy.upstream
        self.audit_path = policy.audit_path if audit_path is None else audit_path
        self.log = logger or (lambda *a, **k: print(*a, file=sys.stderr, flush=True))
        self._server: socket.socket | None = None
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []

    # -- 生命周期 -----------------------------------------------------------

    def start(self) -> None:
        path = self.socket_path
        if os.path.exists(path):
            # 上一个门没清干净。只有"连不上"才允许接管，避免踢掉活着的门。
            probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                probe.settimeout(0.2)
                probe.connect(path)
            except OSError:
                os.unlink(path)
            else:
                probe.close()
                raise PolicyError(f"{path} 上已经有前门在监听；不抢")
            finally:
                probe.close()
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(path)
        try:
            os.chmod(path, self.policy.socket_mode)
        except OSError:
            pass
        server.listen(16)
        server.settimeout(0.2)
        self._server = server
        self.log(f"[gate] listening on {path} -> {_upstream_label(self.upstream)}")

    def serve_forever(self) -> None:
        if self._server is None:
            self.start()
        assert self._server is not None
        while not self._stop.is_set():
            try:
                conn, _ = self._server.accept()
            except socket.timeout:
                continue
            except OSError:
                if self._stop.is_set():
                    break
                raise
            thread = threading.Thread(target=self._serve_one, args=(conn,), daemon=True)
            thread.start()
            self._threads = [t for t in self._threads if t.is_alive()][-32:]
            self._threads.append(thread)

    def shutdown(self) -> None:
        self._stop.set()
        if self._server is not None:
            try:
                self._server.close()
            finally:
                self._server = None
        try:
            os.unlink(self.socket_path)
        except OSError:
            pass

    # -- 单连接 -------------------------------------------------------------

    def _serve_one(self, conn: socket.socket) -> None:
        peer: Peer | None = None
        request: RawRequest | None = None
        try:
            try:
                peer = peer_credentials(conn)
            except RuntimeError as exc:
                self._reject(conn, None, None, Decision(False, None, "no_credentials", code=UNAUTHORIZED), detail=str(exc))
                return
            try:
                request = read_request(conn)
            except BadRequest as exc:
                self._reject(conn, peer, None, Decision(False, None, f"bad_request:{exc.status}", code=UNAUTHORIZED), detail=exc.message)
                return
            decision = self.policy.authorize(peer, request.token)
            self._audit(peer, decision, request)
            if not decision.allowed:
                self._reject(conn, peer, request, decision)
                return
            self._forward(conn, request)
        except OSError:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def _reject(
        self,
        conn: socket.socket,
        peer: Peer | None,
        request: RawRequest | None,
        decision: Decision,
        *,
        detail: str = "",
    ) -> None:
        rpc_id = request.rpc_id if request is not None else None
        message = f"unauthorized caller: {decision.reason}"
        if detail:
            message += f" ({detail})"
        payload = {
            "jsonrpc": "2.0",
            "id": rpc_id,
            "error": {
                "code": decision.code or UNAUTHORIZED,
                "message": message,
                "data": {
                    "reason": decision.reason,
                    "caller": decision.caller,
                    "uid": peer.uid if peer else None,
                    "comm": peer.comm if peer else None,
                },
            },
        }
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        head = (
            b"HTTP/1.1 403 Forbidden\r\n"
            b"Content-Type: application/json; charset=utf-8\r\n"
            b"Connection: close\r\n"
            + f"Content-Length: {len(body)}\r\n".encode()
            + b"\r\n"
        )
        try:
            conn.sendall(head + body)
        except OSError:
            pass
        self.log(f"[gate] reject {decision.reason} uid={peer.uid if peer else '?'} comm={peer.comm if peer else '?'}")

    def _forward(self, conn: socket.socket, request: RawRequest) -> None:
        try:
            upstream = _connect(self.upstream)
        except OSError as exc:
            self._fail(conn, 502, f"bridge unreachable: {exc}")
            return
        try:
            upstream.sendall(request.payload)
        except OSError:
            upstream.close()
            return
        back = threading.Thread(target=_pipe, args=(upstream, conn), daemon=True)
        back.start()
        _pipe(conn, upstream)
        back.join(timeout=10.0)
        try:
            upstream.close()
        except OSError:
            pass

    def _fail(self, conn: socket.socket, status: int, message: str) -> None:
        body = json.dumps(
            {"jsonrpc": "2.0", "id": None, "error": {"code": -32603, "message": message}},
            ensure_ascii=False,
        ).encode("utf-8")
        head = (
            f"HTTP/1.1 {status} Bad Gateway\r\n".encode()
            if status == 502
            else f"HTTP/1.1 {status} Error\r\n".encode()
        )
        head += (
            b"Content-Type: application/json; charset=utf-8\r\n"
            b"Connection: close\r\n"
            + f"Content-Length: {len(body)}\r\n".encode()
            + b"\r\n"
        )
        try:
            conn.sendall(head + body)
        except OSError:
            pass
        self.log(f"[gate] upstream error: {message}")

    def _audit(self, peer: Peer, decision: Decision, request: RawRequest) -> None:
        if not self.audit_path:
            return
        record = {
            "ts": _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            "event": "caller_decision",
            **peer.to_dict(),
            "method": request.method,
            "rpc_id": request.rpc_id,
            **decision.to_dict(),
        }
        line = json.dumps(record, ensure_ascii=False) + "\n"
        try:
            os.makedirs(os.path.dirname(self.audit_path) or ".", exist_ok=True)
            fd = os.open(self.audit_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            try:
                os.write(fd, line.encode("utf-8"))
            finally:
                os.close(fd)
        except OSError as exc:  # 审计写不进去时只报警，不改变放行结论
            self.log(f"[gate] audit write failed: {exc!r}")


def _pipe(src: socket.socket, dst: socket.socket) -> None:
    try:
        while True:
            data = src.recv(65536)
            if not data:
                break
            dst.sendall(data)
    except OSError:
        pass
    finally:
        try:
            dst.shutdown(socket.SHUT_WR)
        except OSError:
            pass


# ─────────────────────────── CLI ────────────────────────────


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="contactor-gate",
        description="桥的本地前门：按 uid/进程名校验调用方，不匹配拒绝（默认拒绝）。",
    )
    parser.add_argument("--config", required=True, help="callers.yaml 路径")
    parser.add_argument("--socket", default=None, help="覆盖 callers.yaml 的 socket")
    parser.add_argument("--upstream", default=None, help="覆盖 upstream，形如 127.0.0.1:8791")
    parser.add_argument("--audit", default=None, help="覆盖审计 JSONL 路径；传空串关闭")
    parser.add_argument("--check", action="store_true", help="只校验配置并打印摘要")
    args = parser.parse_args(argv)

    try:
        policy = Policy.load(args.config)
    except (PolicyError, OSError, yaml.YAMLError) as exc:
        print(f"[gate] 配置不可用：{exc}", file=sys.stderr)
        return 2

    if args.check:
        print(json.dumps(policy.summary(), ensure_ascii=False, indent=2))
        return 0

    upstream = _parse_upstream(args.upstream) if args.upstream else None
    gate = CallerGate(policy, socket_path=args.socket, upstream=upstream, audit_path=args.audit)
    gate.start()
    try:
        gate.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        gate.shutdown()
    return 0


if __name__ == "__main__":  # pragma: no cover - 手工起点
    raise SystemExit(main())
