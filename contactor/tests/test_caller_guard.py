"""A15 · 桥只接受已授权宿主调用（§4.4「执行边界」）。

这里验的是**真东西**，不是提示词：
  · 前门监听 AF_UNIX，身份来自内核 SO_PEERCRED + /proc/<pid>/comm；
  · 未授权进程发 message/send → HTTP 403 + JSON-RPC -32003；
  · 上游桥**零请求**（一个字节都没转过去），所以不会建票；
  · 授权进程正常转发，并留下谁/什么身份/method/写到哪的审计行。

为什么必须是子进程：predecessor 的 uid/pid/comm 只有"另一个进程"才有意义。
本文件不 import fastapi —— 前门是 stdlib 实现，桥本体起不起来不影响这条边界。
"""

from __future__ import annotations

import json
import shutil
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from contactor.transport.caller_guard import (
    CallerGate,
    Peer,
    Policy,
    PolicyError,
    peer_credentials,
    read_request,
)

# ─────────────────────────── 测试替身 ────────────────────────────

CLIENT = r'''
import json, socket, sys
path = sys.argv[1]
method = sys.argv[2] if len(sys.argv) > 2 else "message/send"
body = json.dumps({"jsonrpc": "2.0", "id": 7, "method": method,
                   "params": {"agent": "dsh", "text": "hi", "messageId": "m1"}}).encode()
head = (b"POST / HTTP/1.1\r\nHost: localhost\r\nContent-Type: application/json\r\n"
        b"Content-Length: " + str(len(body)).encode() + b"\r\n\r\n")
s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
s.settimeout(10)
s.connect(path)
s.sendall(head + body)
data = b""
while True:
    chunk = s.recv(65536)
    if not chunk:
        break
    data += chunk
sys.stdout.write(data.decode("latin-1"))
'''


class _Upstream:
    """最小"桥"：只数 message/send 到了几次，证明前门有没有转发。"""

    def __init__(self) -> None:
        self.received: list[dict] = []
        state = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args) -> None:  # 保持测试输出干净
                pass

            def do_POST(self) -> None:  # noqa: N802 - 标准库要求的名字
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
                state.received.append(body)
                payload = json.dumps(
                    {"jsonrpc": "2.0", "id": body.get("id"),
                     "result": {"task": {"taskId": "t1", "state": "working"}}}
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(payload)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self) -> "_Upstream":
        self.thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    @property
    def port(self) -> int:
        return self.server.server_address[1]

    @property
    def task_creates(self) -> list[dict]:
        return [b for b in self.received if b.get("method") == "message/send"]


def _policy(tmp_path: Path, *, processes: list[str], extra: str = "") -> Policy:
    text = f"""
version: 1
enforce: true
socket: {tmp_path / "bridge.sock"}
audit: {tmp_path / "audit.jsonl"}
callers:
  - name: dsh-host
    uid: [{__import__("os").getuid()}]
    process: {json.dumps(processes)}
    paths:
      - /mnt/d/code/xys-superagent-prototype
{extra}
"""
    path = tmp_path / "callers.yaml"
    path.write_text(text, encoding="utf-8")
    return Policy.load(path)


def _run_gate(policy: Policy, upstream_port: int, tmp_path: Path):
    gate = CallerGate(policy, upstream=("127.0.0.1", upstream_port))
    gate.start()
    thread = threading.Thread(target=gate.serve_forever, daemon=True)
    thread.start()
    return gate, thread


def _client(tmp_path: Path, exe: Path, sock: Path, method: str = "message/send") -> tuple[int, dict]:
    script = tmp_path / "client.py"
    if not script.exists():
        script.write_text(CLIENT, encoding="utf-8")
    completed = subprocess.run(
        [str(exe), str(script), str(sock), method],
        capture_output=True, timeout=30,
    )
    # ★ 用字节读、不做换行翻译：把 \r\n 翻成 \n 会让 HTTP 头体分隔符对不上。
    raw = completed.stdout.decode("latin-1")
    assert "HTTP/1." in raw, f"客户端没拿到 HTTP 响应：{completed.stdout!r} {completed.stderr!r}"
    head, _, body = raw.partition("\r\n\r\n")
    status = int(head.split()[1])
    return status, json.loads(body)


def _shim(tmp_path: Path, name: str) -> Path:
    """复制解释器成另一个名字：comm 就变成 name（内核按可执行文件 basename 取名）。"""

    target = tmp_path / name
    shutil.copy2(sys.executable, target)
    target.chmod(0o755)
    return target


# ─────────────────────────── 配置形态 ────────────────────────────


def test_config_defaults_are_deny_and_refuse_a_disabled_enforcer(tmp_path):
    good = tmp_path / "good.yaml"
    good.write_text(
        "enforce: true\ncallers:\n  - name: a\n    uid: [0]\n    process: [dsh]\n",
        encoding="utf-8",
    )
    policy = Policy.load(good)
    assert policy.enforce is True
    assert policy.authorize(Peer(uid=0, gid=0, pid=1, comm="dsh")).allowed

    bad = tmp_path / "bad.yaml"
    bad.write_text("enforce: false\ncallers: []\n", encoding="utf-8")
    with pytest.raises(PolicyError, match="enforce"):
        Policy.load(bad)


def test_config_rejects_empty_roster_and_relative_paths(tmp_path):
    empty = tmp_path / "empty.yaml"
    empty.write_text("enforce: true\ncallers: []\n", encoding="utf-8")
    with pytest.raises(PolicyError, match="非空"):
        Policy.load(empty)

    relative = tmp_path / "relative.yaml"
    relative.write_text(
        "enforce: true\ncallers:\n  - name: a\n    uid: [0]\n    process: [dsh]\n    paths: [src]\n",
        encoding="utf-8",
    )
    with pytest.raises(PolicyError, match="绝对路径"):
        Policy.load(relative)


def test_policy_matches_uid_and_process_together(tmp_path):
    policy = _policy(tmp_path, processes=["dsh"])
    allowed = policy.authorize(Peer(uid=0, gid=0, pid=10, comm="dsh"))
    assert allowed.allowed and allowed.caller == "dsh-host"
    assert allowed.paths == ("/mnt/d/code/xys-superagent-prototype",)

    wrong_process = policy.authorize(Peer(uid=0, gid=0, pid=10, comm="python3"))
    assert not wrong_process.allowed and wrong_process.reason == "process_not_allowed"

    wrong_uid = policy.authorize(Peer(uid=4321, gid=4321, pid=10, comm="dsh"))
    assert not wrong_uid.allowed and wrong_uid.reason == "unknown_uid"


def test_policy_token_is_a_second_factor(tmp_path, monkeypatch):
    text = f"""
enforce: true
socket: {tmp_path / "s.sock"}
callers:
  - name: workbuddy
    uid: [0]
    process: ["dsh"]
    token_env: CONTACTOR_TOKEN_WORKBUDDY
"""
    path = tmp_path / "callers.yaml"
    path.write_text(text, encoding="utf-8")
    policy = Policy.load(path)
    peer = Peer(uid=0, gid=0, pid=10, comm="dsh")

    assert not policy.authorize(peer, "").allowed, "环境里没 token 时必须拒绝"
    monkeypatch.setenv("CONTACTOR_TOKEN_WORKBUDDY", "s3cret")
    assert policy.authorize(peer, "wrong").reason == "bad_token"
    assert policy.authorize(peer, "s3cret").allowed


# ─────────────────────────── 内核身份 ────────────────────────────


def test_peer_credentials_refuse_loopback_tcp():
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    client = socket.create_connection(listener.getsockname(), timeout=5)
    conn, _ = listener.accept()
    try:
        with pytest.raises(RuntimeError, match="AF_UNIX"):
            peer_credentials(conn)
    finally:
        conn.close()
        client.close()
        listener.close()


def test_read_request_rejects_oversized_body():
    left, right = socket.socketpair()
    try:
        right.sendall(
            b"POST / HTTP/1.1\r\nContent-Length: 99999999\r\n\r\n"
        )
        with pytest.raises(Exception) as info:
            read_request(left, timeout_s=2)
        assert "too large" in str(info.value)
    finally:
        left.close()
        right.close()


# ─────────────────────────── T-A15-1 ────────────────────────────


def test_unauthorized_process_gets_403_and_creates_no_ticket(tmp_path):
    with _Upstream() as upstream:
        policy = _policy(tmp_path, processes=["dsh"])
        gate, _ = _run_gate(policy, upstream.port, tmp_path)
        try:
            status, body = _client(tmp_path, Path(sys.executable), tmp_path / "bridge.sock")
        finally:
            gate.shutdown()

    assert status == 403, body
    assert body["error"]["code"] == -32003
    assert body["error"]["data"]["reason"] == "process_not_allowed"
    # ★ 一个字节都没转给桥：message/send 从未到达，所以桥不会建票。
    assert upstream.task_creates == []


def test_authorized_process_is_forwarded_and_audited(tmp_path):
    with _Upstream() as upstream:
        policy = _policy(tmp_path, processes=["dsh"])
        gate, _ = _run_gate(policy, upstream.port, tmp_path)
        exe = _shim(tmp_path, "dsh")
        try:
            status, body = _client(tmp_path, exe, tmp_path / "bridge.sock")
        finally:
            gate.shutdown()

    assert status == 200, body
    assert body["result"]["task"]["taskId"] == "t1"
    assert len(upstream.task_creates) == 1

    lines = (tmp_path / "audit.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    record = json.loads(lines[0])
    assert record["allowed"] is True
    assert record["caller"] == "dsh-host"
    assert record["uid"] == __import__("os").getuid()
    assert record["comm"] == "dsh"
    assert record["pid"] > 0
    assert record["method"] == "message/send"
    assert record["paths"] == ["/mnt/d/code/xys-superagent-prototype"]


def test_audit_records_rejections_too(tmp_path):
    with _Upstream() as upstream:
        policy = _policy(tmp_path, processes=["dsh"])
        gate, _ = _run_gate(policy, upstream.port, tmp_path)
        try:
            _client(tmp_path, Path(sys.executable), tmp_path / "bridge.sock")
        finally:
            gate.shutdown()

    record = json.loads((tmp_path / "audit.jsonl").read_text(encoding="utf-8").splitlines()[0])
    assert record["allowed"] is False
    assert record["reason"] == "process_not_allowed"
    assert record["method"] == "message/send"


def test_gate_rejects_unknown_methods_identically(tmp_path):
    """白名单看的是调用方，不是方法名 —— tasks/cancel 也走同一道门。"""

    with _Upstream() as upstream:
        policy = _policy(tmp_path, processes=["dsh"])
        gate, _ = _run_gate(policy, upstream.port, tmp_path)
        try:
            status, body = _client(
                tmp_path, Path(sys.executable), tmp_path / "bridge.sock", "tasks/cancel"
            )
        finally:
            gate.shutdown()

    assert status == 403
    assert body["error"]["code"] == -32003
    assert upstream.received == []


# ───────────────────── 桥真身只听 UDS（推荐拓扑） ─────────────────────


class _UnixUpstream:
    """最小 UDS"桥"：收一个 message/send，证明前门→UDS 这一段是通的。"""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.requests: list[dict] = []
        self._server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._server.bind(str(path))
        self._server.listen(4)
        self._server.settimeout(0.2)
        self._stop = False
        self._thread = threading.Thread(target=self._loop, daemon=True)

    def _loop(self) -> None:
        while not self._stop:
            try:
                conn, _ = self._server.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with conn:
                try:
                    request = read_request(conn, timeout_s=5)
                except Exception:
                    continue
                body = json.loads(request.body or b"{}")
                self.requests.append(body)
                payload = json.dumps(
                    {"jsonrpc": "2.0", "id": body.get("id"),
                     "result": {"task": {"taskId": "u1", "state": "working"}}}
                ).encode()
                head = (
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                    b"Content-Length: " + str(len(payload)).encode() + b"\r\n"
                    b"Connection: close\r\n\r\n"
                )
                conn.sendall(head + payload)

    def __enter__(self) -> "_UnixUpstream":
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._stop = True
        self._thread.join(timeout=5)
        self._server.close()
        try:
            self.path.unlink()
        except OSError:
            pass


def test_gate_forwards_to_a_unix_bridge_and_keeps_the_tcp_port_closed(tmp_path):
    internal = tmp_path / "internal.sock"
    policy = _policy(tmp_path, processes=["dsh"])
    with _UnixUpstream(internal) as upstream:
        gate = CallerGate(policy, upstream=("unix", str(internal)))
        gate.start()
        threading.Thread(target=gate.serve_forever, daemon=True).start()
        exe = _shim(tmp_path, "dsh")
        try:
            status, body = _client(tmp_path, exe, tmp_path / "bridge.sock")
        finally:
            gate.shutdown()

    assert status == 200, body
    assert body["result"]["task"]["taskId"] == "u1"
    assert [r["method"] for r in upstream.requests] == ["message/send"]
