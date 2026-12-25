"""CU-22：两个真实调用洞。

① adapters/mcp_stdio.py 的默认超时 5s 短于服务器冷启动（实测 12.0s），
   任何第一次真调用都必然 stage=timeout。默认值改成 30s，per-entry 的
   ``timeout`` 仍然优先。
② ``--profile`` 不带 ``--capability-objects`` 时，身份被静默丢成匿名，
   调用照跑。CLI 必须启动即拒（INVALID_ARGS），而不是等调用时才报。

这里不真起 mcp 服务器：用内存里的 mcp 假包记录传给 ClientSession 的
read_timeout_seconds 与 asyncio.wait_for 的 timeout，直接验证两个超时口子。
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
import tomllib
import types
from datetime import timedelta
from pathlib import Path

import pytest

from adapters.mcp_stdio import McpStdioAdapter
from app.main import main
from core.models import Entry


class _Recorder:
    def __init__(self) -> None:
        self.read_timeout: timedelta | None = None
        self.wait_for_timeout: float | None = None
        self.called: list[tuple[str, dict]] = []


class _FakeResult:
    def __init__(self, text: str = "hi") -> None:
        self.content = [{"type": "text", "text": text}]
        self.isError = False


def _install_fake_mcp(monkeypatch: pytest.MonkeyPatch, recorder: _Recorder) -> None:
    """把 ``mcp`` / ``mcp.client`` / ``mcp.client.stdio`` 换成内存假包。

    适配器在 ``_call()`` 里才 import，所以 sys.modules 里放了假的就能接住。
    """

    mcp = types.ModuleType("mcp")
    client = types.ModuleType("mcp.client")
    stdio = types.ModuleType("mcp.client.stdio")

    class StdioServerParameters:
        def __init__(self, command, args, env=None, cwd=None):
            self.command = command
            self.args = args
            self.env = env
            self.cwd = cwd

    class _StreamCM:
        async def __aenter__(self):
            return ("read", "write")

        async def __aexit__(self, *exc):
            return False

    def stdio_client(params):
        return _StreamCM()

    class ClientSession:
        def __init__(self, read, write, read_timeout_seconds=None):
            recorder.read_timeout = read_timeout_seconds
            self._read_timeout = read_timeout_seconds

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def initialize(self):
            return None

        async def call_tool(self, name, arguments=None):
            recorder.called.append((name, dict(arguments or {})))
            return _FakeResult()

    mcp.ClientSession = ClientSession
    stdio.StdioServerParameters = StdioServerParameters
    stdio.stdio_client = stdio_client
    mcp.client = client
    client.stdio = stdio
    monkeypatch.setitem(sys.modules, "mcp", mcp)
    monkeypatch.setitem(sys.modules, "mcp.client", client)
    monkeypatch.setitem(sys.modules, "mcp.client.stdio", stdio)

    real_wait_for = asyncio.wait_for

    def spy_wait_for(coro, timeout=None):
        recorder.wait_for_timeout = timeout
        return real_wait_for(coro, timeout=timeout)

    monkeypatch.setattr(asyncio, "wait_for", spy_wait_for)


def _entry(**exec_ref_overrides) -> Entry:
    ref = {
        "adapter": "mcp_stdio",
        "command": "{python}",
        "args": ["-m", "servers.shell_server"],
        "tool": "shell.run",
    }
    ref.update(exec_ref_overrides)
    return Entry.from_dict(
        {
            "id": "tool:shell.run",
            "kind": "tool",
            "name": "shell.run",
            "status": "promoted",
            "exec_ref": ref,
        }
    )


# ---------------------------------------------------------------------------
# ① 超时：默认值够冷启动，per-entry 仍然优先
# ---------------------------------------------------------------------------


def test_stdio_default_timeout_covers_cold_start(monkeypatch: pytest.MonkeyPatch) -> None:
    """没写 timeout 的条目按 30s 走（旧值 5s < 实测冷启动 12.0s）。"""

    recorder = _Recorder()
    _install_fake_mcp(monkeypatch, recorder)

    result = McpStdioAdapter().invoke(_entry(), {"cmd": "echo hi"})

    assert result.ok, result.stderr
    assert result.output == "hi"
    assert recorder.read_timeout == timedelta(seconds=30)
    assert recorder.wait_for_timeout == 31.0  # read timeout + 1s 收尾
    assert recorder.called == [("shell.run", {"cmd": "echo hi"})]


def test_stdio_per_entry_timeout_still_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    """exec_ref 里显式写 timeout 时，默认值不覆盖它。"""

    recorder = _Recorder()
    _install_fake_mcp(monkeypatch, recorder)

    result = McpStdioAdapter().invoke(_entry(timeout=45), {"cmd": "echo hi"})

    assert result.ok, result.stderr
    assert recorder.read_timeout == timedelta(seconds=45)
    assert recorder.wait_for_timeout == 46.0


# ---------------------------------------------------------------------------
# ② --profile 没有对象表：启动即拒，不回落匿名
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _clean_identity_env(monkeypatch: pytest.MonkeyPatch) -> None:
    # 宿主环境里可能已经带着这两个变量；测试只看命令行参数。
    monkeypatch.delenv("CAPABILITY_OBJECTS", raising=False)
    monkeypatch.delenv("AIMCP_PROFILE", raising=False)
    monkeypatch.delenv("AIMCP_BINDING", raising=False)


def test_profile_without_object_table_fails_at_startup(capsys) -> None:
    code = main(["--encoder", "hashing", "--profile", "review@2", "--search", "foo"])

    out = capsys.readouterr().out
    assert code == 2
    payload = json.loads(out)
    assert payload["code"] == "INVALID_ARGS"
    assert payload["detail"]["field"] == "profile"
    assert "--capability-objects" in payload["detail"]["expected"]
    assert payload["detail"]["got"] == "review@2"


def test_profile_failure_happens_before_the_call_runs(capsys) -> None:
    """必须是启动失败：不能先起 server 再在调用阶段撞超时。

    旧行为下这条命令会真去执行（然后吃满 5s 超时）；现在应当立刻返回，
    并且 stdout 是 INVALID_ARGS 而不是 EXEC_FAILED。
    """

    started = time.monotonic()
    code = main(
        [
            "--encoder",
            "hashing",
            "--profile",
            "review@2",
            "--call",
            "tool:shell.run",
            "--args",
            '{"cmd":"echo hi"}',
        ]
    )
    elapsed = time.monotonic() - started

    out = capsys.readouterr().out
    assert code == 2
    assert json.loads(out)["code"] == "INVALID_ARGS"
    assert "EXEC_FAILED" not in out
    assert elapsed < 5.0


def test_empty_profile_without_object_table_still_starts(capsys, tmp_path: Path) -> None:
    """只有“给了 --profile”才拒；没身份的老用法（未绑定、最小默认集）照旧。"""

    code = main(
        [
            "--encoder",
            "hashing",
            "--gaps",
            str(tmp_path / "gaps.db"),
            "--search",
            "删除一个 pod",
        ]
    )

    out = capsys.readouterr().out
    assert code == 0
    assert "INVALID_ARGS" not in out


def test_profile_with_object_table_still_starts(capsys, tmp_path: Path) -> None:
    """带上对象表时，--profile 不该被上面的启动校验误伤。"""

    root = Path(__file__).resolve().parent.parent
    objects = tomllib.loads(
        (root / "data" / "capability_objects.toml").read_text(encoding="utf-8")
    )
    coding_revision = next(
        profile["revision"]
        for profile in objects["profile"]
        if profile["profile_id"] == "coding"
    )
    code = main(
        [
            "--encoder",
            "hashing",
            "--dry-run",
            "--gaps",
            str(tmp_path / "gaps.db"),
            "--capability-objects",
            str(root / "data" / "capability_objects.toml"),
            "--profile",
            f"coding@{coding_revision}",
        ]
    )

    out = capsys.readouterr().out
    assert code == 0
    assert "INVALID_ARGS" not in out
