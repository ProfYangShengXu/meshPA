"""CU-27：进程内 stdio 会话池。

用不 import mcp 的轻量假 stdio server（tests/fixtures/slow_mcp_server.py）
记录 spawn：启动快、可慢启动、可立即退出，测试不依赖真实 19s 冷启动。
"""

from __future__ import annotations

import json
import os
import signal
import sys
import time
from pathlib import Path

import pytest

from adapters.mcp_stdio import McpStdioAdapter
from app.main import build_gateway
from core.binding import BINDING_NOT_CALLABLE
from core.models import Entry

ROOT = Path(__file__).resolve().parent.parent
FIXTURE = "tests.fixtures.slow_mcp_server"


def _entry(log_path: Path, *, ident: str = "tool:fake.echo", **env_overrides: str) -> Entry:
    env = {
        "AIO_TEST_SPAWN_LOG": str(log_path),
        "AIO_TEST_STARTUP_DELAY": "0.05",
        "PYTHONIOENCODING": "utf-8",
    }
    env.update(env_overrides)
    return Entry.from_dict(
        {
            "id": ident,
            "kind": "tool",
            "name": ident.split(":", 1)[1],
            "status": "promoted",
            "group": "fake",
            "use_when": "测试进程内 stdio 会话池",
            "sig": [{"p": "text", "t": "string", "req": True}],
            "exec_ref": {
                "adapter": "mcp_stdio",
                "command": "{python}",
                "args": ["-m", FIXTURE],
                "tool": "echo",
                "timeout": 20,
                "env": env,
            },
        }
    )


def _spawns(log_path: Path) -> list[dict]:
    if not log_path.exists():
        return []
    return [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        SYNCHRONIZE = 0x00100000
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE, False, int(pid))
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _kill_pid(pid: int) -> None:
    if os.name == "nt":
        import ctypes

        PROCESS_TERMINATE = 0x0001
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_TERMINATE, False, int(pid))
        if handle:
            try:
                kernel32.TerminateProcess(handle, 1)
            finally:
                kernel32.CloseHandle(handle)
        return
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def _wait_gone(pid: int, timeout: float = 5.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not _pid_alive(pid):
            return True
        time.sleep(0.05)
    return not _pid_alive(pid)


# ---------------------------------------------------------------------------
# a) 同一进程连调 5 次 -> 只 spawn 1 次，结果一致
# ---------------------------------------------------------------------------


def test_a_pool_reuses_one_session_for_five_calls(tmp_path: Path) -> None:
    log_path = tmp_path / "spawn-a.log"
    adapter = McpStdioAdapter(idle_ttl=30)
    entry = _entry(log_path)
    try:
        results = [adapter.invoke(entry, {"text": "hello"}) for _ in range(5)]
        assert adapter.pool is not None
        assert adapter.pool.active_count() == 1
    finally:
        adapter.close_all()

    assert [r.ok for r in results] == [True] * 5
    assert [r.output for r in results] == ["echo:hello"] * 5
    assert len(_spawns(log_path)) == 1


# ---------------------------------------------------------------------------
# b) 对照组：不开池，连调 5 次 -> spawn 5 次
# ---------------------------------------------------------------------------


def test_b_without_pool_spawns_once_per_call(tmp_path: Path) -> None:
    log_path = tmp_path / "spawn-b.log"
    adapter = McpStdioAdapter(use_pool=False)
    entry = _entry(log_path, AIO_TEST_STARTUP_DELAY="0")
    results = [adapter.invoke(entry, {"text": "hello"}) for _ in range(5)]

    assert adapter.pool is None
    assert [r.ok for r in results] == [True] * 5
    assert [r.output for r in results] == ["echo:hello"] * 5
    assert len(_spawns(log_path)) == 5


# ---------------------------------------------------------------------------
# c) 杀掉池里的子进程 -> 自动重连 1 次成功；再次失败只报错不无限重试
# ---------------------------------------------------------------------------


def test_c_dead_session_is_replaced_once_and_call_succeeds(tmp_path: Path) -> None:
    log_path = tmp_path / "spawn-c.log"
    adapter = McpStdioAdapter(idle_ttl=30)
    entry = _entry(log_path, AIO_TEST_STARTUP_DELAY="0")
    try:
        first = adapter.invoke(entry, {"text": "before"})
        assert first.ok, first.stderr
        spawns = _spawns(log_path)
        assert len(spawns) == 1
        old_pid = int(spawns[0]["pid"])

        _kill_pid(old_pid)
        assert _wait_gone(old_pid), "被杀的子进程应退出"

        second = adapter.invoke(entry, {"text": "after"})
        assert second.ok, second.stderr
        assert second.output == "echo:after"
        spawns = _spawns(log_path)
        assert len(spawns) == 2
        assert int(spawns[1]["pid"]) != old_pid
    finally:
        adapter.close_all()


def test_c2_reconnect_failure_is_reported_without_infinite_retry(tmp_path: Path) -> None:
    log_path = tmp_path / "spawn-c2.log"
    adapter = McpStdioAdapter(idle_ttl=30)
    entry = _entry(log_path, AIO_TEST_STARTUP_DELAY="0", AIO_TEST_EXIT_IMMEDIATELY="1")
    try:
        result = adapter.invoke(entry, {"text": "never"})
    finally:
        adapter.close_all()

    assert not result.ok
    assert result.stage == "connect"
    assert len(_spawns(log_path)) == 2  # 首次 + 一次重试，不无限重试
    assert adapter.pool is not None and adapter.pool.active_count() == 0


# ---------------------------------------------------------------------------
# d) TTL 到期 -> 旧进程已 wait 掉；再调 spawn 计数 +1
# ---------------------------------------------------------------------------


def test_d_idle_ttl_closes_and_waits_old_process(tmp_path: Path) -> None:
    log_path = tmp_path / "spawn-d.log"
    adapter = McpStdioAdapter(idle_ttl=0.4)
    entry = _entry(log_path, AIO_TEST_STARTUP_DELAY="0")
    try:
        first = adapter.invoke(entry, {"text": "one"})
        assert first.ok, first.stderr
        old_pid = int(_spawns(log_path)[0]["pid"])

        assert _wait_gone(old_pid, timeout=4.0), "TTL 到期后旧子进程应被关闭并 wait 掉"

        second = adapter.invoke(entry, {"text": "two"})
        assert second.ok, second.stderr
        assert second.output == "echo:two"
        spawns = _spawns(log_path)
        assert len(spawns) == 2
        assert int(spawns[1]["pid"]) != old_pid
    finally:
        adapter.close_all()


# ---------------------------------------------------------------------------
# e) close_all 后系统里没有遗留子进程（按 pid 查）
# ---------------------------------------------------------------------------


def test_e_close_all_leaves_no_child_processes(tmp_path: Path) -> None:
    log_path = tmp_path / "spawn-e.log"
    adapter = McpStdioAdapter(idle_ttl=30)
    entry_a = _entry(log_path, ident="tool:fake.echo.a", AIO_TEST_STARTUP_DELAY="0")
    entry_b = _entry(log_path, ident="tool:fake.echo.b", AIO_TEST_STARTUP_DELAY="0")
    try:
        assert adapter.invoke(entry_a, {"text": "a"}).ok
        assert adapter.invoke(entry_b, {"text": "b"}).ok
        spawns = _spawns(log_path)
        assert len(spawns) == 2
        pids = [int(item["pid"]) for item in spawns]
        assert all(_pid_alive(pid) for pid in pids)
        assert adapter.pool is not None and adapter.pool.active_count() == 2
    finally:
        adapter.close_all()

    assert adapter.pool is not None and adapter.pool.active_count() == 0
    assert all(_wait_gone(pid) for pid in pids), f"close_all 后仍有遗留子进程: {pids}"


# ---------------------------------------------------------------------------
# f) 授权拒绝路径不走池：review@2 调 shell.run -> BINDING_NOT_CALLABLE 且 0 spawn
# ---------------------------------------------------------------------------

_CAPABILITIES = """
[[capability]]
id = "repo.read-file"
name = "read a repo file"
when = "读取仓库里的一个文本文件并返回正文"
inputs = ["path"]
outputs = ["text"]
provider = "tool:file.read"
cost = "low"
evidence = "text matches path"
kind = "tool"
side_effect = "read"
deps = []
version_summary = "rev1"

[[capability]]
id = "repo.run-shell"
name = "run a shell command"
when = "需要在本机执行一条命令并取回标准输出时"
inputs = ["text"]
outputs = ["stdout"]
provider = "tool:shell.run"
cost = "medium"
evidence = "exit code plus stdout"
kind = "tool"
side_effect = "write"
deps = []
version_summary = "rev1"
"""

_OBJECTS = """
[policy]
minimal_default = ["repo.read-file"]

[[provider]]
provider_id = "tool:file.read"
capability_id = "repo.read-file"
adapter = "mcp_stdio"
host = "local"
contract_version = "1.0"
data_scope = "local-only"
health = "unknown"
valid_until = 0.0

[[provider]]
provider_id = "tool:shell.run"
capability_id = "repo.run-shell"
adapter = "mcp_stdio"
host = "local"
contract_version = "1.0"
data_scope = "local-only"
health = "unknown"
valid_until = 0.0

[[profile]]
profile_id = "review"
revision = 2
base_capabilities = ["repo.read-file", "repo.run-shell"]
callable_capabilities = ["repo.read-file"]
discovery_collections = []
provider_policy = "local-only"
default_budget_micros = 1000
workspace_mode = "read-only"
model_policy = "review-default"
instructions_ref = "review.md"
"""


def test_f_binding_denied_never_spawns_or_uses_pool(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("AIMCP_PROFILE", raising=False)
    monkeypatch.delenv("AIMCP_BINDING", raising=False)
    log_path = tmp_path / "spawn-f.log"

    def _catalog_entry(ident: str) -> Entry:
        entry = _entry(log_path, ident=ident, AIO_TEST_STARTUP_DELAY="0")
        return entry

    catalog = tmp_path / "catalog.jsonl"
    catalog.write_text(
        "\n".join(
            json.dumps(e.to_dict(), ensure_ascii=False)
            for e in (_catalog_entry("tool:file.read"), _catalog_entry("tool:shell.run"))
        )
        + "\n",
        encoding="utf-8",
    )
    capabilities = tmp_path / "capabilities.toml"
    capabilities.write_text(_CAPABILITIES, encoding="utf-8")
    objects = tmp_path / "capability_objects.toml"
    objects.write_text(_OBJECTS, encoding="utf-8")

    gateway = build_gateway(
        catalog_path=catalog,
        gaps_path=tmp_path / "gaps.db",
        availability_path=None,
        skills_dir=None,
        encoder_mode="hashing",
        capability_objects_path=objects,
        capabilities_path=capabilities,
        default_profile="review@2",
    )
    outcome = gateway.call("tool:shell.run", {"text": "echo hi"})
    assert not outcome.ok
    assert outcome.failure is not None
    assert outcome.failure.detail["binding"] == BINDING_NOT_CALLABLE

    entry = gateway.catalog.get("tool:shell.run")
    assert entry is not None
    adapter = gateway.adapters.resolve(entry)
    assert isinstance(adapter, McpStdioAdapter)
    assert adapter.pool is not None
    assert adapter.pool.active_count() == 0
    assert _spawns(log_path) == [], "授权拒绝路径不应起任何工具进程"
    adapter.close_all()
