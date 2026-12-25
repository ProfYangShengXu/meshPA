"""Deliver one rendered notification through an external command.

The transport is deliberately not built here: the command already exists and
already knows the platform credentials.  This adapter only knows the argv
shape, so replacing it with any other sender is one config edit.
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path

from ..core.notify import Packet, label_for

#: Every notification is attributed in the subject, not only in the body: a
#: chat preview may show the subject alone.
SUBJECT_PREFIX = "[系统] superagent"


@dataclass(frozen=True)
class SendResult:
    ok: bool
    note: str = ""


class HermesChannel:
    """Call ``hermes send --to <target> --subject <subject>`` and pipe the body.

    The body goes over stdin rather than ``--file``: the command may be a
    Windows binary while the outbox lives on a POSIX path, and a native
    executable cannot open ``/mnt/...``.  stdin has no such boundary.
    """

    def __init__(
        self,
        command: str = "hermes",
        target: str = "",
        *,
        timeout_s: float = 15.0,
        subject_prefix: str = SUBJECT_PREFIX,
    ) -> None:
        if not isinstance(command, str) or not command.strip():
            raise ValueError("channel.command must be a non-empty string")
        if not isinstance(target, str):
            raise ValueError("channel.target must be a string")
        self.command = command
        self.target = target
        self.timeout_s = timeout_s
        self.subject_prefix = subject_prefix

    def subject_for(self, packet: Packet) -> str:
        return f"{self.subject_prefix} · {label_for(packet.stage)}"

    def send(self, packet: Packet, body_path: str | Path) -> SendResult:
        """Send the already-rendered body.  Never raises; failures are returned."""

        try:
            body = Path(body_path).read_text(encoding="utf-8")
        except OSError as exc:
            return SendResult(False, f"cannot read body: {exc}")
        argv = [
            self.command,
            "send",
            "--to",
            self.target,
            "--subject",
            self.subject_for(packet),
        ]
        try:
            completed = subprocess.run(
                argv,
                input=body,
                capture_output=True,
                text=True,
                timeout=self.timeout_s,
            )
        except FileNotFoundError:
            return SendResult(False, f"command not found: {self.command}")
        except subprocess.TimeoutExpired:
            return SendResult(False, f"timed out after {self.timeout_s:g}s")
        except OSError as exc:
            return SendResult(False, f"cannot run {self.command}: {exc}")
        if completed.returncode != 0:
            detail = (completed.stderr or completed.stdout).strip()
            last = detail.splitlines()[-1][:200] if detail else ""
            return SendResult(False, f"exit {completed.returncode}: {last}")
        return SendResult(True, completed.stdout.strip()[:200])


__all__ = ["HermesChannel", "SendResult", "SUBJECT_PREFIX"]
