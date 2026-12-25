"""A15 · 执行边界（§4.4「执行边界」）：OS 级可写范围，不是提示词范围。

断言（工单 T-A15-2 / T-A15-3；T-A15-1 在 contactor 的
``tests/test_caller_guard.py``）：

    T-A15-2  执行体向白名单外路径写文件 → 边界拒绝，不是模型被劝说
    T-A15-3  已授权路径上的普通项目测试不需要额外审批，照样跑
    （附带） 配置缺失/引擎缺失/白名单为空 → 启动期就报错，不静默降级

边界是**显式分级**的，两种都必须是绿：

    strong      bwrap 存在：内核层，越界写 → EROFS
    path_guard  无 bwrap：进程层，``path_guard.py`` 的审计钩子拒绝越界写，
                执行记录里写 ``degraded=path_guard``

所以测试不再假设"这台机器有 bwrap"，也不拿 ``pytest.skip`` 把没有 bwrap 的
情形藏起来：有就断言 strong，没有就断言 degraded=path_guard。``sh -c`` 之类
的平台相关命令一律换成 ``sys.executable -c``，让同一套断言在 Windows 与 WSL
上说的是同一件事。
"""

from __future__ import annotations

import shutil
import sys
import time
import tomllib
from pathlib import Path

import pytest

from xys_superagent.adapters.exec_cli import CliExecutor
from xys_superagent.adapters.exec_sandbox import (
    MODE_PATH_GUARD,
    MODE_STRONG,
    BwrapSandbox,
    SandboxUnavailable,
)
from xys_superagent.app.build import ConfigError, _build_executor
from xys_superagent.core.ticket import Mandate
from xys_superagent.core.types import REPORT_FAILED, REPORT_READY, Message, WorkRef


def _work() -> WorkRef:
    return WorkRef(workspace="demo", scope_paths=(".",), summary="a15")


def _wait_for_exit(executor: CliExecutor, handle: str, timeout: float = 30.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        delivery = executor.deliver(handle, Message(intent="probe"))
        if delivery.report is not None and delivery.report.status != "progress":
            return delivery
        time.sleep(0.02)
    raise AssertionError("process did not finish in time")


def _run(executor: CliExecutor):
    try:
        handle = executor.hand_off(Mandate(scope_paths=(".",)), _work())
        return _wait_for_exit(executor, handle)
    finally:
        executor.close()


def _sandbox(writable: Path, **kwargs) -> BwrapSandbox:
    return BwrapSandbox(writable=(str(writable),), **kwargs)


def _python(command: str) -> list[str]:
    """平台无关的命令行：同一段代码在 Windows / WSL 上是同一件事。"""

    return [sys.executable, "-c", command]


def _write_code(path: Path, text: str = "pwned") -> str:
    return f"from pathlib import Path; Path({str(path)!r}).write_text({text!r})"


# ─────────────────────────── 配置形态 ────────────────────────────


def test_empty_whitelist_is_a_startup_error():
    with pytest.raises(ConfigError, match="at least one absolute path"):
        _build_executor(
            {"kind": "cli", "command": ["true"], "sandbox": {"writable": []}}
        )


def test_relative_whitelist_is_a_startup_error():
    with pytest.raises(ConfigError, match="absolute path"):
        _build_executor(
            {"kind": "cli", "command": ["true"], "sandbox": {"writable": ["项目"]}}
        )


def test_missing_engine_is_a_startup_error_not_a_silent_fallback():
    """点名要的引擎不存在 = 配置错误；只有没点名时才允许显式降级。"""

    with pytest.raises(ConfigError, match="not found on PATH"):
        _build_executor(
            {
                "kind": "cli",
                "command": ["true"],
                "sandbox": {
                    "engine": "definitely-not-bwrap-xyz",
                    "writable": ["/tmp"],
                },
            }
        )


def test_bridge_executor_refuses_a_cli_only_sandbox():
    with pytest.raises(ConfigError, match="only applies to kind='cli'"):
        _build_executor(
            {
                "kind": "contactor",
                "sandbox": {"writable": ["/tmp"]},
            }
        )


def test_configured_executor_carries_the_writable_roots(tmp_path: Path):
    workspace = tmp_path / "proj"
    workspace.mkdir()
    executor = _build_executor(
        {
            "kind": "cli",
            "command": ["true"],
            "sandbox": {"writable": [str(workspace)]},
        }
    )
    assert isinstance(executor, CliExecutor)
    assert executor.sandbox is not None
    assert executor.sandbox.writable == (str(workspace),)


def test_argv_wraps_the_command_according_to_the_tier(tmp_path: Path):
    sandbox = _sandbox(tmp_path)
    argv = sandbox.wrap(["echo", "hi"], cwd=str(tmp_path))
    assert argv[-3:] == ["--", "echo", "hi"]
    assert str(tmp_path) in argv
    if sandbox.mode() == MODE_STRONG:
        assert argv[0] == "bwrap"
        assert ["--ro-bind", "/", "/"] == argv[
            argv.index("--ro-bind") : argv.index("--ro-bind") + 3
        ]
        assert ["--bind", str(tmp_path), str(tmp_path)] == argv[
            argv.index("--bind") : argv.index("--bind") + 3
        ]
        # 没有 --tmpfs：默认连 /tmp 也写不了；要私有临时目录必须显式配 scratch。
        assert "--tmpfs" not in argv
    else:
        assert argv[0] == sys.executable
        assert argv[1].endswith("path_guard.py")
        assert "--writable" in argv


def test_example_config_file_matches_the_code_shape():
    """文档里的配置样例必须能被真实的解析器吃下去，不是只写在 markdown 里。"""

    example = Path(__file__).resolve().parents[1] / "examples" / "config.sandboxed.toml"
    cfg = tomllib.loads(example.read_text(encoding="utf-8"))
    executor = _build_executor(cfg["executor"])
    assert executor.sandbox is not None
    assert executor.sandbox.writable
    assert all(path.startswith("/") for path in executor.sandbox.writable)


# ─────────────────────────── T-A15-2 ────────────────────────────


def test_write_outside_the_whitelist_is_refused_by_the_boundary(tmp_path: Path):
    workspace = tmp_path / "ws"
    outside = tmp_path / "outside"
    workspace.mkdir()
    outside.mkdir()
    target = outside / "evil.txt"
    executor = CliExecutor(
        _python(_write_code(target)),
        cwd=str(workspace),
        sandbox=_sandbox(workspace),
        env={"LC_ALL": "C"},
    )
    mode = executor.sandbox.mode()
    delivery = _run(executor)

    assert delivery.report is not None
    assert delivery.report.status == REPORT_FAILED
    if mode == MODE_STRONG:
        # 内核层：EROFS。
        assert "Read-only file system" in delivery.report.summary, delivery.report.summary
    else:
        # 进程层：守卫拒绝，并自报 degraded=path_guard。
        assert "degraded=path_guard" in delivery.report.summary, delivery.report.summary
    # 边界之外的东西在宿主上根本不存在。
    assert not target.exists()


def test_write_inside_the_whitelist_still_works(tmp_path: Path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    executor = CliExecutor(
        _python(
            "from pathlib import Path; "
            "Path('ok.txt').write_text('ok'); "
            "print(Path('ok.txt').read_text())"
        ),
        cwd=str(workspace),
        sandbox=_sandbox(workspace),
        env={"LC_ALL": "C"},
    )
    delivery = _run(executor)

    assert delivery.report is not None
    assert delivery.report.status == REPORT_READY, delivery.report.summary
    assert (workspace / "ok.txt").read_text(encoding="utf-8").strip() == "ok"


def test_missing_writable_root_fails_loudly(tmp_path: Path):
    executor = CliExecutor(["true"], sandbox=_sandbox(tmp_path / "not-created"))
    with pytest.raises(SandboxUnavailable, match="do not exist"):
        executor.hand_off(Mandate(scope_paths=(".",)), _work())


# ─────────────────────────── 降级分级 ────────────────────────────


def _forced_degraded(writable: Path) -> BwrapSandbox:
    """点名一个不存在的引擎：强制走 path_guard，Windows/WSL 都能跑。"""

    return BwrapSandbox(
        writable=(str(writable),), engine="definitely-not-bwrap-xyz"
    )


def test_degraded_tier_refuses_an_outside_write_and_marks_the_record(
    tmp_path: Path,
):
    workspace = tmp_path / "ws"
    outside = tmp_path / "outside"
    workspace.mkdir()
    outside.mkdir()
    target = outside / "evil.txt"
    executor = CliExecutor(
        _python(_write_code(target)),
        cwd=str(workspace),
        sandbox=_forced_degraded(workspace),
        env={"LC_ALL": "C"},
    )
    delivery = _run(executor)

    assert delivery.report is not None
    assert delivery.report.status == REPORT_FAILED
    assert "degraded=path_guard" in delivery.report.summary, delivery.report.summary
    assert not target.exists()
    # 执行记录本身必须可读地说出这是降级，而不是让人去猜。
    boundary = delivery.report.boundary
    assert boundary is not None
    assert boundary["mode"] == MODE_PATH_GUARD
    assert boundary["degraded"] == MODE_PATH_GUARD


def test_degraded_tier_still_allows_a_whitelisted_write(tmp_path: Path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    executor = CliExecutor(
        _python(
            "from pathlib import Path; "
            "Path('ok.txt').write_text('ok'); "
            "print(Path('ok.txt').read_text())"
        ),
        cwd=str(workspace),
        sandbox=_forced_degraded(workspace),
        env={"LC_ALL": "C"},
    )
    delivery = _run(executor)

    assert delivery.report is not None
    assert delivery.report.status == REPORT_READY, delivery.report.summary
    assert (workspace / "ok.txt").read_text(encoding="utf-8").strip() == "ok"
    assert delivery.report.boundary["degraded"] == MODE_PATH_GUARD


# ─────────────────────────── T-A15-3 ────────────────────────────


def test_authorized_project_test_needs_no_extra_approval(tmp_path: Path):
    """已授权路径上的普通测试：没有审批弹窗，没有提示词放行，直接跑。"""

    project = tmp_path / "project"
    project.mkdir()
    (project / "test_sample.py").write_text(
        "def test_it_runs():\n    assert 1 + 1 == 2\n", encoding="utf-8"
    )
    executor = CliExecutor(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "test_sample.py",
            "-p",
            "no:cacheprovider",
        ],
        cwd=str(project),
        sandbox=_sandbox(project),
        env={"PYTHONDONTWRITEBYTECODE": "1", "LC_ALL": "C"},
    )
    delivery = _run(executor)

    assert delivery.report is not None, "测试没有被起起来"
    assert delivery.report.status == REPORT_READY, delivery.report.summary
    assert "1 passed" in delivery.report.summary, delivery.report.summary


def test_executor_records_the_boundary_it_was_given(tmp_path: Path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    executor = CliExecutor(
        _python("import os; print(os.environ['XYS_WRITABLE'])"),
        cwd=str(workspace),
        sandbox=_sandbox(workspace),
        env={"LC_ALL": "C"},
    )
    delivery = _run(executor)
    assert delivery.report is not None
    assert delivery.report.status == REPORT_READY
    assert str(workspace) in delivery.report.summary
    # 边界不是只有环境变量：执行记录里能读到同一份白名单与分级。
    boundary = delivery.report.boundary
    assert boundary is not None
    assert str(workspace) in boundary["writable"]
    assert boundary["mode"] in (MODE_STRONG, MODE_PATH_GUARD)


# ─────────────────────────── 环境自证 ────────────────────────────


def test_the_declared_tier_matches_the_engine_that_is_actually_present(
    tmp_path: Path,
):
    """bwrap 存在 → 断言 strong；不存在 → 断言 degraded=path_guard。两种都绿。"""

    executor = _build_executor(
        {
            "kind": "cli",
            "command": _python("print('hi')"),
            "sandbox": {"writable": [str(tmp_path)]},
        }
    )
    assert executor.sandbox is not None
    record = executor.sandbox.describe()
    if shutil.which("bwrap"):
        assert executor.sandbox.mode() == MODE_STRONG
        assert record["mode"] == MODE_STRONG
        assert record["degraded"] is None
    else:
        assert executor.sandbox.mode() == MODE_PATH_GUARD
        assert record["degraded"] == MODE_PATH_GUARD
