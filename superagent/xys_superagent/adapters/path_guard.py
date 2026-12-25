"""Process-level path guard — the *degraded* execution boundary (A15).

When bubblewrap is not available the boundary cannot be a mount namespace, but
it must not silently disappear either.  This module is the second, explicitly
degraded tier: a plain Python process that installs an audit hook
(``sys.addaudithook``) and refuses to open anything for writing outside the
declared writable roots.  Every refusal carries the literal marker
``degraded=path_guard`` so a reader of the execution record can tell the two
tiers apart.

Honest scope of this tier (recorded, never claimed as "strong"):
    * it mediates **Python-level** file operations (``open``, rename, remove,
      mkdir, chmod, truncate) of the guarded interpreter;
    * it does **not** mediate writes performed by arbitrary native children
      that the command starts itself.  On Windows that is the best a
      process-level guard can do without a kernel filter; the marker says so.

Usage (the executor builds this argv)::

    python -m ... path_guard.py --writable ROOT [--writable ROOT] -- CMD...

Exit status mirrors the guarded command.  A refused write raises
``PermissionError`` inside the guarded code, so the command fails instead of
succeeding with a boundary that is not there.
"""

from __future__ import annotations

import os
import runpy
import subprocess
import sys
import traceback

#: The literal marker the record must carry for the degraded tier.
DEGRADED_MARKER = "path_guard"

_WRITE_FLAGS = (
    os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
)


class PathGuardViolation(PermissionError):
    """A write outside the declared roots was refused by the path guard."""


def _is_write(mode: object, flags: object) -> bool:
    if isinstance(mode, str) and any(ch in mode for ch in "wax+"):
        return True
    if isinstance(flags, int):
        return bool(flags & _WRITE_FLAGS)
    return False


def _resolve(path: str) -> str:
    if not os.path.isabs(path):
        path = os.path.join(os.getcwd(), path)
    return os.path.normcase(os.path.realpath(os.path.abspath(path)))


def _inside(real: str, roots: tuple[str, ...]) -> bool:
    for root in roots:
        try:
            if os.path.commonpath((root, real)) == root:
                return True
        except ValueError:  # different drive on Windows
            continue
    return False


def _check(path: object, roots: tuple[str, ...]) -> None:
    if isinstance(path, int) or path is None:
        return  # already-open descriptor or fd-only call
    try:
        text = os.fsdecode(path)
    except (TypeError, UnicodeDecodeError):
        return
    real = _resolve(text)
    if not _inside(real, roots):
        raise PathGuardViolation(
            f"path_guard: degraded={DEGRADED_MARKER}: refusing a write outside "
            f"the writable roots: {text}"
        )


def install(roots: tuple[str, ...]) -> None:
    """Install the audit hook.  Must be called before the guarded code runs."""

    normalized = tuple(_resolve(root) for root in roots)

    def hook(event: str, args: tuple[object, ...]) -> None:
        if event == "open":
            _path, mode, flags = args
            if _is_write(mode, flags):
                _check(_path, normalized)
        elif event in ("os.rename", "os.replace"):
            if len(args) >= 2:
                _check(args[1], normalized)
        elif event in ("os.remove", "os.rmdir", "os.mkdir", "os.truncate", "os.chmod"):
            if args:
                _check(args[0], normalized)

    sys.addaudithook(hook)


def _writable_roots(argv: list[str]) -> tuple[tuple[str, ...], list[str]]:
    roots: list[str] = []
    rest = list(argv)
    while rest:
        if rest[0] == "--writable":
            if len(rest) < 2:
                raise SystemExit("path_guard: --writable needs a value")
            roots.append(rest[1])
            rest = rest[2:]
        elif rest[0] == "--":
            rest = rest[1:]
            break
        else:
            break
    return tuple(roots), rest


def _same_interpreter(exe: str) -> bool:
    return os.path.normcase(os.path.realpath(exe)) == os.path.normcase(
        os.path.realpath(sys.executable)
    )


def _run_inline(code: str, filename: str = "<path_guard -c>") -> int:
    """Run the guarded code in this process, so the hook actually sees it."""

    globals_ = {
        "__name__": "__main__",
        "__builtins__": __builtins__,
        "__file__": filename,
    }
    try:
        exec(compile(code, filename, "exec"), globals_)
    except SystemExit as exc:
        code_value = exc.code
        if code_value is None:
            return 0
        if isinstance(code_value, int):
            return code_value
        print(code_value, file=sys.stderr)
        return 1
    except BaseException:  # noqa: BLE001 - the command failed, report it
        traceback.print_exc()
        return 1
    return 0


def _run_path(script: str) -> int:
    try:
        runpy.run_path(script, run_name="__main__")
    except SystemExit as exc:
        code_value = exc.code
        if code_value is None:
            return 0
        if isinstance(code_value, int):
            return code_value
        print(code_value, file=sys.stderr)
        return 1
    except BaseException:  # noqa: BLE001
        traceback.print_exc()
        return 1
    return 0


def run(command: list[str]) -> int:
    """Run ``command``; Python ``-c`` / script commands run under the hook."""

    if not command:
        print("path_guard: no command given", file=sys.stderr)
        return 2

    if _same_interpreter(command[0]):
        # ``python -c CODE``: run in this process so the hook sees the writes.
        if len(command) >= 3 and command[1] == "-c":
            return _run_inline(command[2])
        if len(command) == 2 and command[1].endswith(".py") and os.path.isfile(
            command[1]
        ):
            return _run_path(command[1])

    # Anything else is a native process the hook cannot inspect.  It is still
    # run (fail-closed here would break ordinary project tests), but the
    # execution record says degraded=path_guard, so nobody reads it as strong.
    return subprocess.run(command).returncode


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    roots, command = _writable_roots(args)
    if not roots:
        print("path_guard: at least one --writable root is required", file=sys.stderr)
        return 2
    # Keep the guarded interpreter from writing .pyc files outside the roots.
    sys.dont_write_bytecode = True
    install(roots)
    return run(command)


if __name__ == "__main__":
    raise SystemExit(main())
