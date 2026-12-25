"""OS 级可写范围：只读根 + 项目级可写 bind（A15 · §4.4「执行边界」）。

原文要的是「执行端使用普通身份、项目级可写范围和独立工作区 …… 访问控制依赖
操作系统权限或隔离环境」。所以这里不做提示词约束，而是把子进程关进一个
*bubblewrap* 沙箱：

    根文件系统只读（--ro-bind / /）
    ++ 只有白名单里的目录是读写 bind（--bind <project> <project>）
    ++ 没有可写的 /tmp（要就显式写进白名单）
    == 越界写文件由内核返回 EROFS，不是由某句话拦下来

为什么是 bwrap 而不是"降 uid"：
    降 uid 需要机器上先有一个项目级账号，且目录属主/权限要跟着改；那是一次
    系统级变更，不该由一张票顺手做。bwrap 用 user namespace 做到同样的
    "非 root 可写范围"语义，且**不需要**预先改机器。降 uid 作为后续项单列
    （见 docs/exec-boundary.zh-CN.md 的未验证/未做清单）。

显式分级，而不是"有就用、没有就崩"：

    strong      内核层：Path 白名单由 bwrap 的 bind 决定，越界写 → EROFS
    path_guard  进程层：无 bwrap 时由 path_guard.py 的 Python 审计钩子拒绝
                越界写，并在执行记录里写 degraded=path_guard（绝不静默）
    == 两条路都"越界必失败"，区别写在记录里，让读的人知道是哪一级

失败必须响：白名单为空、路径不是绝对路径、点名要的引擎不存在、白名单路径
不存在 —— 一律抛错，绝不静默退回"不沙箱直接跑"。只有**没有点名引擎**、而
默认的 bwrap 恰好不在 PATH 时，才明确降到 path_guard，并把降级写进记录。
"""

from __future__ import annotations

import os
import shutil
import sys
from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Sequence

#: 沙箱可执行文件默认名字。测试与 Windows 上可以传绝对路径。
DEFAULT_ENGINE = "bwrap"

#: 强隔离：内核层（bwrap）。
MODE_STRONG = "strong"
#: 降级隔离：进程层（Python 路径守卫）。
MODE_PATH_GUARD = "path_guard"

#: path_guard 脚本与本模块同目录；用绝对路径启动，子进程无需 PYTHONPATH。
_PATH_GUARD = os.path.join(os.path.dirname(os.path.abspath(__file__)), "path_guard.py")


class SandboxUnavailable(RuntimeError):
    """沙箱起不来。调用方应当让任务失败，而不是降级成本机直跑。"""


@dataclass(frozen=True)
class BwrapSandbox:
    """把一条命令包进"只读根 + 可写白名单"的边界。

    引擎可用 → strong（bwrap）；不可用 → path_guard（进程层路径守卫）。
    ``engine_explicit`` 记录引擎是不是配置里点名的：点名了却不存在是配置
    错误；没点名则按可用性降级。
    """

    #: 允许写的根（绝对路径，可多个）。除此之外整个根都是只读。
    writable: tuple[str, ...]
    engine: str = DEFAULT_ENGINE
    #: 需要私有可写 /tmp 时显式给一个路径（默认不给：/tmp 也读不到写）。
    scratch: str | None = None
    #: engine 是否来自 `[executor.sandbox] engine = ...`（点名就必须有）。
    engine_explicit: bool = False

    def __post_init__(self) -> None:
        if not self.writable:
            raise ValueError(
                "sandbox.writable must list at least one absolute path; an empty "
                "whitelist would make the project itself unwritable"
            )
        for path in self.writable:
            if not isinstance(path, str) or not os.path.isabs(path):
                raise ValueError(
                    f"sandbox.writable entry {path!r} is not an absolute path"
                )
        if self.scratch is not None and not os.path.isabs(self.scratch):
            raise ValueError(f"sandbox.scratch {self.scratch!r} is not an absolute path")

    # -- 构造 ---------------------------------------------------------------

    @classmethod
    def from_config(cls, data: Mapping[str, Any]) -> "BwrapSandbox":
        writable = data.get("writable", ())
        if isinstance(writable, str):
            writable = [writable]
        if not isinstance(writable, (list, tuple)) or not all(
            isinstance(item, str) for item in writable
        ):
            raise ValueError("sandbox.writable must be a list of absolute paths")
        engine = data.get("engine", DEFAULT_ENGINE)
        if not isinstance(engine, str) or not engine.strip():
            raise ValueError("sandbox.engine must be a non-empty string")
        scratch = data.get("scratch") or None
        if scratch is not None and not isinstance(scratch, str):
            raise ValueError("sandbox.scratch must be a string")
        return cls(
            writable=tuple(writable),
            engine=engine,
            scratch=scratch,
            engine_explicit="engine" in data,
        )

    # -- 可用性与分级 -------------------------------------------------------

    def available(self) -> bool:
        return shutil.which(self.engine) is not None

    def mode(self) -> str:
        """当前会走哪一级：strong（bwrap）或 path_guard（进程层）。"""

        return MODE_STRONG if self.available() else MODE_PATH_GUARD

    def ensure_available(self) -> None:
        if not self.available():
            raise SandboxUnavailable(
                f"sandbox engine {self.engine!r} not found on PATH; refusing to run "
                "commands outside the declared writable roots. Install bubblewrap "
                "(apt install bubblewrap) or remove [executor.sandbox] consciously."
            )

    # -- 命令 ---------------------------------------------------------------

    def wrap(self, argv: Sequence[str], *, cwd: str | None = None) -> list[str]:
        """返回真正的 argv：strong → ``bwrap ... -- <argv>``；降级 → 守卫。"""

        missing = [p for p in self.writable if not os.path.isdir(p)]
        if missing:
            raise SandboxUnavailable(
                f"sandbox.writable has paths that do not exist: {missing}; "
                "refusing to start with a boundary that is not there"
            )
        if self.available():
            return self._wrap_strong(argv, cwd=cwd)
        return self._wrap_path_guard(argv)

    def _wrap_strong(self, argv: Sequence[str], *, cwd: str | None) -> list[str]:
        wrapped: list[str] = [
            self.engine,
            "--die-with-parent",
            "--ro-bind", "/", "/",
            "--dev", "/dev",
            "--proc", "/proc",
        ]
        if self.scratch:
            wrapped += ["--tmpfs", self.scratch]
        for path in self.writable:
            wrapped += ["--bind", path, path]
        target = cwd or os.getcwd()
        if not os.path.isdir(target):
            raise SandboxUnavailable(f"working directory {target!r} does not exist")
        wrapped += ["--chdir", target, "--"]
        wrapped += list(argv)
        return wrapped

    def _wrap_path_guard(self, argv: Sequence[str]) -> list[str]:
        """降级：Python 进程用审计钩子拒绝白名单外的写。

        ``cwd`` 交给 Popen 设置；守卫按进程当前目录解析相对路径，因此和
        强隔离那一支看到的是同一个工作目录。
        """

        wrapped: list[str] = [sys.executable, _PATH_GUARD]
        for path in self.writable:
            wrapped += ["--writable", path]
        wrapped += ["--"]
        wrapped += list(argv)
        return wrapped

    # -- 记录 ---------------------------------------------------------------

    def describe(self) -> dict[str, Any]:
        mode = self.mode()
        return {
            "mode": mode,
            "engine": self.engine if mode == MODE_STRONG else None,
            "writable": list(self.writable),
            "scratch": self.scratch,
            #: 读记录的人据此区分"强隔离"与"降级"，不用猜。
            "degraded": MODE_PATH_GUARD if mode == MODE_PATH_GUARD else None,
        }

    #: 兼容旧调用点（A15 之前的记录只用 describe）。
    record = describe

    def env(self) -> dict[str, str]:
        """交给执行体的环境变量：它自己能看到边界在哪（记录用，不是执法）。"""

        mode = self.mode()
        values = {
            "XYS_SANDBOX": self.engine if mode == MODE_STRONG else MODE_PATH_GUARD,
            "XYS_WRITABLE": os.pathsep.join(self.writable),
        }
        if mode == MODE_PATH_GUARD:
            values["XYS_DEGRADED"] = MODE_PATH_GUARD
        return values


def sandbox_from(data: Mapping[str, Any] | None) -> BwrapSandbox | None:
    """``[executor.sandbox]`` → 沙箱对象；没有这一节就返回 None。"""

    if data is None:
        return None
    return BwrapSandbox.from_config(data)


def writable_roots(paths: Iterable[str]) -> tuple[str, ...]:
    """去重且保序，给配置层做最小归一。"""

    seen: list[str] = []
    for path in paths:
        normalized = os.path.normpath(path)
        if normalized not in seen:
            seen.append(normalized)
    return tuple(seen)
