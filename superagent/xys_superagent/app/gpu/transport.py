"""Transports between the local ``gpu`` CLI and the runner on the GPU host.

The CLI never shells out from ad-hoc places: every remote operation goes
through one transport object, which makes the failure branches (unreachable,
lost reply, connection dropped mid-download) injectable in tests.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from typing import Any, Mapping


class GpuError(RuntimeError):
    pass


class TransportUnreachable(GpuError):
    """The SSH transport itself failed; the remote state is unknown."""


class RemoteNotFound(GpuError):
    pass


class RemoteConflict(GpuError):
    def __init__(self, message: str, detail: Mapping[str, Any] | None = None) -> None:
        super().__init__(message)
        self.detail = dict(detail or {})


class RemoteError(GpuError):
    def __init__(self, message: str, exit_code: int = 1, stderr: str = "") -> None:
        super().__init__(message)
        self.exit_code = exit_code
        self.stderr = stderr


class Transport:
    """Protocol implemented by SSHTransport and by the in-process test double."""

    def submit(self, spec: Mapping[str, Any]) -> dict:  # pragma: no cover - interface
        raise NotImplementedError

    def status(self, job_id: str) -> dict:  # pragma: no cover - interface
        raise NotImplementedError

    def cancel(self, job_id: str) -> dict:  # pragma: no cover - interface
        raise NotImplementedError

    def download(self, job_id: str, relpath: str, offset: int, target: str) -> int:  # pragma: no cover
        raise NotImplementedError


def _parse_stdout(stdout: bytes) -> dict:
    text = stdout.decode("utf-8", "replace").strip()
    if not text:
        raise RemoteError("remote produced no JSON")
    # The remote scripts print exactly one JSON document; tolerate a prefix line.
    line = text.splitlines()[-1]
    try:
        payload = json.loads(line)
    except ValueError as exc:
        raise RemoteError("remote produced non-JSON output: %s" % (exc,), stderr=text) from exc
    if not isinstance(payload, dict):
        raise RemoteError("remote JSON is not an object")
    return payload


class SSHTransport(Transport):
    script_dir = None  # set from remote_root by callers

    def __init__(
        self,
        remote: str,
        remote_root: str,
        ssh_key: str | None = None,
        port: int = 22,
        python: str = "python3",
        connect_timeout: int = 8,
        timeout: float = 60.0,
    ) -> None:
        self.remote = remote
        self.remote_root = remote_root
        self.ssh_key = ssh_key
        self.port = int(port)
        self.python = python
        self.connect_timeout = int(connect_timeout)
        self.timeout = timeout

    def _ssh_argv(self) -> list[str]:
        argv = [
            "ssh",
            "-p",
            str(self.port),
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=%d" % self.connect_timeout,
            "-o",
            "StrictHostKeyChecking=accept-new",
        ]
        if self.ssh_key:
            argv += ["-i", os.path.expanduser(self.ssh_key)]
        argv.append(self.remote)
        return argv

    def _remote_command(self, script: str, args: list[str]) -> str:
        parts = [self.python, os.path.join(self.remote_root, script)]
        parts += [str(arg) for arg in args]
        return " ".join(shlex.quote(part) for part in parts)

    def _run(self, script: str, args: list[str], payload: Mapping[str, Any] | None = None) -> subprocess.CompletedProcess:
        argv = self._ssh_argv() + [self._remote_command(script, args)]
        data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        try:
            return subprocess.run(argv, input=data, capture_output=True, timeout=self.timeout)
        except subprocess.TimeoutExpired as exc:
            raise TransportUnreachable("ssh %s timed out after %.0fs" % (self.remote, self.timeout)) from exc
        except OSError as exc:
            raise TransportUnreachable("cannot run ssh: %s" % (exc,)) from exc

    # -- protocol -----------------------------------------------------------
    def submit(self, spec: Mapping[str, Any]) -> dict:
        result = self._run("submit.py", ["--job-root", self.remote_root], spec)
        if result.returncode == 0:
            return _parse_stdout(result.stdout)
        if result.returncode in (255, 254):
            raise TransportUnreachable(result.stderr.decode("utf-8", "replace").strip())
        if result.returncode == 3:
            detail = _parse_stdout(result.stdout)
            raise RemoteConflict("same job_id with different input", detail)
        detail = ""
        try:
            detail = _parse_stdout(result.stdout).get("error", "")
        except RemoteError:
            detail = result.stderr.decode("utf-8", "replace").strip()
        raise RemoteError("submit failed: %s" % (detail or result.returncode), result.returncode, detail)

    def status(self, job_id: str) -> dict:
        result = self._run("status.py", ["--job-root", self.remote_root, "--job-id", job_id, "--with-result"])
        if result.returncode == 0:
            return _parse_stdout(result.stdout)
        if result.returncode in (255, 254):
            raise TransportUnreachable(result.stderr.decode("utf-8", "replace").strip())
        if result.returncode == 4:
            raise RemoteNotFound(job_id)
        raise RemoteError("status failed for %s" % job_id, result.returncode, result.stderr.decode("utf-8", "replace"))

    def cancel(self, job_id: str) -> dict:
        result = self._run(
            "cancel.py",
            ["--job-root", self.remote_root, "--job-id", job_id, "--requested-by", "gpu-cli"],
        )
        if result.returncode in (0, 2):
            return _parse_stdout(result.stdout)
        if result.returncode in (255, 254):
            raise TransportUnreachable(result.stderr.decode("utf-8", "replace").strip())
        if result.returncode == 4:
            raise RemoteNotFound(job_id)
        raise RemoteError("cancel failed for %s" % job_id, result.returncode, result.stderr.decode("utf-8", "replace"))

    def download(self, job_id: str, relpath: str, offset: int, target: str) -> int:
        argv = self._ssh_argv() + [
            self._remote_command(
                "artifact.py",
                ["--job-root", self.remote_root, "--job-id", job_id, "--path", relpath, "--offset", str(offset)],
            )
        ]
        try:
            process = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        except OSError as exc:
            raise TransportUnreachable("cannot run ssh: %s" % (exc,)) from exc
        mode = "ab" if offset else "wb"
        written = 0
        try:
            with open(target, mode) as handle:
                assert process.stdout is not None
                while True:
                    chunk = process.stdout.read(1 << 20)
                    if not chunk:
                        break
                    handle.write(chunk)
                    written += len(chunk)
                handle.flush()
                os.fsync(handle.fileno())
        finally:
            stderr = process.stderr.read() if process.stderr is not None else b""
            code = process.wait()
        if code in (255, 254):
            raise TransportUnreachable(stderr.decode("utf-8", "replace").strip())
        if code != 0:
            raise RemoteError("artifact download failed: %s" % relpath, code, stderr.decode("utf-8", "replace"))
        return written


class LocalTransport(Transport):
    """Run the same remote scripts on a local directory (tests / dry runs)."""

    def __init__(
        self,
        script_dir: str,
        job_root: str | None = None,
        python: str | None = None,
        timeout: float = 60.0,
    ) -> None:
        self.script_dir = script_dir
        self.root = job_root or script_dir
        self.remote_root = self.root
        self.python = python or sys.executable
        self.timeout = timeout

    def _run(self, script: str, args: list[str], payload: Mapping[str, Any] | None = None) -> subprocess.CompletedProcess:
        argv = [self.python, os.path.join(self.script_dir, script)] + args
        data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        try:
            return subprocess.run(argv, input=data, capture_output=True, timeout=self.timeout)
        except subprocess.TimeoutExpired as exc:
            raise TransportUnreachable("local runner timed out") from exc
        except OSError as exc:
            raise TransportUnreachable("cannot run local runner: %s" % (exc,)) from exc

    submit = SSHTransport.submit
    status = SSHTransport.status
    cancel = SSHTransport.cancel

    def download(self, job_id: str, relpath: str, offset: int, target: str) -> int:
        argv = [
            self.python,
            os.path.join(self.script_dir, "artifact.py"),
            "--job-root",
            self.root,
            "--job-id",
            job_id,
            "--path",
            relpath,
            "--offset",
            str(offset),
        ]
        try:
            process = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        except OSError as exc:
            raise TransportUnreachable("cannot run local runner: %s" % (exc,)) from exc
        mode = "ab" if offset else "wb"
        written = 0
        try:
            with open(target, mode) as handle:
                assert process.stdout is not None
                while True:
                    chunk = process.stdout.read(1 << 20)
                    if not chunk:
                        break
                    handle.write(chunk)
                    written += len(chunk)
                handle.flush()
                os.fsync(handle.fileno())
        finally:
            stderr = process.stderr.read() if process.stderr is not None else b""
            code = process.wait()
        if code in (255, 254):
            raise TransportUnreachable(stderr.decode("utf-8", "replace").strip())
        if code != 0:
            raise RemoteError("artifact download failed: %s" % relpath, code, stderr.decode("utf-8", "replace"))
        return written
