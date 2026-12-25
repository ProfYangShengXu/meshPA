"""CLI 适配器：argv 数组，绝不拼 shell 字符串。"""

from __future__ import annotations

import locale
import os
import subprocess
from typing import Any

from adapters.registry import decode_bytes, expand_command
from core.models import Entry, ExecutionResult


class CliAdapter:
    def invoke(self, entry: Entry, arguments: dict[str, Any], file_path: str | None = None) -> ExecutionResult:
        ref = entry.exec_ref
        command = expand_command(str(ref.get("command", "")))
        if not command:
            return ExecutionResult(False, stage="connect", stderr="CLI 条目缺少 command")
        argv: list[str] = [command]
        argv.extend(str(x) for x in (ref.get("prefix") or []))
        mapping = ref.get("arg_map")
        if mapping is None:
            mapping = [k for k in arguments if not k.startswith("_")]
        for key in mapping:
            if key not in arguments:
                continue
            value = arguments[key]
            if value is None:
                continue
            if isinstance(value, (list, tuple)):
                argv.extend(_stringify(x) for x in value)
            else:
                argv.append(_stringify(value))
        argv.extend(str(x) for x in (ref.get("extra_args") or []))
        timeout = float(ref.get("timeout", 5))
        env = dict(os.environ)
        # 子进程的 stdout 是管道，Windows 下默认按 cp936 编码；统一成 UTF-8。
        env.setdefault("PYTHONIOENCODING", "utf-8")
        env.setdefault("PYTHONUTF8", "1")
        try:
            proc = subprocess.run(
                argv,
                shell=False,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=timeout,
                check=False,
                cwd=ref.get("cwd") or None,
                env=env,
            )
        except FileNotFoundError as exc:
            return ExecutionResult(False, stage="connect", stderr=f"{command}: {exc}", retryable=False)
        except subprocess.TimeoutExpired:
            return ExecutionResult(False, stage="timeout", stderr=f"命令超时（{timeout:g}s）", retryable=True)
        except OSError as exc:
            return ExecutionResult(False, stage="connect", stderr=str(exc), retryable=False)
        stdout = _decode(proc.stdout)
        stderr = _decode(proc.stderr)
        if proc.returncode != 0:
            return ExecutionResult(
                False,
                output=stdout,
                stderr=stderr or stdout,
                stage="call",
                retryable=False,
                exit_code=proc.returncode,
            )
        return ExecutionResult(True, output=stdout, stderr=stderr, exit_code=0)


def _decode(data: bytes) -> str:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        try:
            return data.decode(locale.getpreferredencoding(False) or "utf-8")
        except UnicodeDecodeError:
            return data.decode("utf-8", errors="replace")


def _stringify(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)
