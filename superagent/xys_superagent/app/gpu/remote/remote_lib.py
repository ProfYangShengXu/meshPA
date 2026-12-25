"""Shared helpers for the GPU job runner (Python 3.8, stdlib only).

The runner owns exactly one directory tree:

    <root>/jobs/<job_id>/{request,receipt,status,cancel_request,cancel_ack,result}.json
    <root>/jobs/<job_id>/work/        cwd of the job command
    <root>/jobs/<job_id>/artifacts/   files the worker publishes
    <root>/jobs/<job_id>/worker.log   detached worker stdout/stderr

Every JSON file is written to a sibling temp file, fsynced and renamed, so a
reader never sees a half-written record.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time

RUNNER_VERSION = "a6-1"
JOB_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
TERMINAL = ("succeeded", "failed", "cancelled")
IS_WINDOWS = os.name == "nt"


def now() -> float:
    return time.time()


def iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def validate_job_id(job_id: str) -> None:
    if not isinstance(job_id, str) or not JOB_ID_RE.match(job_id):
        raise ValueError("invalid job_id: %r" % (job_id,))


def atomic_write_json(path: str, obj) -> None:
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    tmp = "%s.tmp.%d" % (path, os.getpid())
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(obj, handle, ensure_ascii=False, sort_keys=True)
        handle.flush()
        os.fsync(handle.fileno())
    # Windows refuses to replace a file another process still has open; the
    # reader below retries too, and both sides give the other a short window.
    deadline = time.time() + 2.0
    while True:
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if not IS_WINDOWS or time.time() >= deadline:
                raise
            time.sleep(0.02)


def read_json(path: str, default=None):
    # On Windows an open() can collide for a moment with the sibling rename
    # that publishes the same file; retry instead of reporting the record as
    # missing (a missing status.json would hide a live worker).
    deadline = time.time() + 2.0
    while True:
        try:
            with open(path, "r", encoding="utf-8") as handle:
                return json.load(handle)
        except PermissionError:
            if not IS_WINDOWS or time.time() >= deadline:
                return default
            time.sleep(0.02)
        except (OSError, ValueError):
            return default


def sha256_file(path: str, chunk_size: int = 1 << 20) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def spec_digest(spec) -> str:
    """Digest of everything that makes two submits the same request."""
    fields = (
        "run_id",
        "command",
        "input_sha256",
        "budget_seconds",
        "cuda_visible_devices",
        "heartbeat_seconds",
    )
    payload = {key: spec.get(key) for key in fields}
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def job_dir(root: str, job_id: str) -> str:
    validate_job_id(job_id)
    return os.path.join(root, "jobs", job_id)


def job_file(root: str, job_id: str, name: str) -> str:
    return os.path.join(job_dir(root, job_id), name)


# --------------------------------------------------------------------------
# Process identity and group membership.
#
# On POSIX these questions are answered from /proc.  Windows has no /proc and
# no Unix process groups, so the same questions are answered from the Win32
# process table (a Toolhelp32 snapshot) and process handles.  ``worker_pgid``
# is only recorded where the platform really has a process group; elsewhere it
# is ``None`` and cancellation falls back to the pid tree.
# --------------------------------------------------------------------------

if IS_WINDOWS:  # pragma: no cover - exercised by the A6f suite on Windows
    import ctypes
    from ctypes import wintypes

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    _PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    _PROCESS_TERMINATE = 0x0001
    _STILL_ACTIVE = 259
    _TH32CS_SNAPPROCESS = 0x00000002
    _INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

    class _PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    _kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    _kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    _kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    _kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    _kernel32.GetProcessTimes.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
    ]
    _kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

    def _win_process_table():
        """{pid: parent_pid} for every process the caller may inspect."""
        snapshot = _kernel32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
        if not snapshot or snapshot == _INVALID_HANDLE_VALUE:
            raise OSError("CreateToolhelp32Snapshot failed")
        table = {}
        entry = _PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
        try:
            more = _kernel32.Process32FirstW(snapshot, ctypes.byref(entry))
            while more:
                table[int(entry.th32ProcessID)] = int(entry.th32ParentProcessID)
                more = _kernel32.Process32NextW(snapshot, ctypes.byref(entry))
        finally:
            _kernel32.CloseHandle(snapshot)
        return table

    def _win_creation_ticks(pid: int) -> int:
        """Process creation time; the Windows analogue of /proc start ticks."""
        handle = _kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            raise OSError(ctypes.get_last_error(), "OpenProcess failed")
        try:
            created = wintypes.FILETIME()
            exited = wintypes.FILETIME()
            kernel = wintypes.FILETIME()
            user = wintypes.FILETIME()
            if not _kernel32.GetProcessTimes(
                handle, ctypes.byref(created), ctypes.byref(exited), ctypes.byref(kernel), ctypes.byref(user)
            ):
                raise OSError(ctypes.get_last_error(), "GetProcessTimes failed")
            return (int(created.dwHighDateTime) << 32) | int(created.dwLowDateTime)
        finally:
            _kernel32.CloseHandle(handle)

    def _win_exit_code(pid: int) -> int:
        handle = _kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            raise OSError(ctypes.get_last_error(), "OpenProcess failed")
        try:
            code = wintypes.DWORD(0)
            if not _kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                raise OSError(ctypes.get_last_error(), "GetExitCodeProcess failed")
            return int(code.value)
        finally:
            _kernel32.CloseHandle(handle)


def process_group_id(pid=None):
    """This process's (or *pid*'s) process group, or None when there is none.

    Returning None is deliberate: a fabricated group id would point the
    cancellation code at the wrong processes.
    """
    getpgid = getattr(os, "getpgid", None)
    if getpgid is None:
        return None
    try:
        return getpgid(os.getpid() if pid is None else int(pid))
    except OSError:
        return None


def _stat_fields(pid: int):
    with open("/proc/%d/stat" % pid, "r", encoding="utf-8") as handle:
        data = handle.read()
    close = data.rfind(")")
    return data[close + 2:].split()


def process_start_ticks(pid: int) -> int:
    if IS_WINDOWS:
        return _win_creation_ticks(int(pid))
    return int(_stat_fields(pid)[19])


def process_alive(pid, start_ticks=None) -> bool:
    """True only for a live (non-zombie) process, optionally with matching start time."""
    if not pid:
        return False
    if IS_WINDOWS:
        try:
            if _win_exit_code(int(pid)) != _STILL_ACTIVE:
                return False
            if start_ticks is not None and int(start_ticks) != _win_creation_ticks(int(pid)):
                return False
            return True
        except (OSError, TypeError, ValueError):
            return False
    try:
        fields = _stat_fields(int(pid))
    except (OSError, ValueError, IndexError):
        return False
    if fields[0] == "Z":
        return False
    if start_ticks is not None:
        try:
            if int(start_ticks) != int(fields[19]):
                return False
        except (TypeError, ValueError):
            return False
    return True


def tree_members(pid):
    """*pid* plus every live descendant, from the Windows process table."""
    if not pid:
        return []
    if not IS_WINDOWS:
        raise RuntimeError("tree_members is the Windows fallback for killpg")
    try:
        table = _win_process_table()
    except OSError:
        return []
    children = {}
    for child, parent in table.items():
        children.setdefault(parent, []).append(child)
    members = []
    seen = set()
    pending = [int(pid)]
    while pending:
        current = pending.pop()
        if current in seen:
            continue
        seen.add(current)
        members.append(current)
        pending.extend(children.get(current, ()))
    return [member for member in members if process_alive(member)]


def group_members(pgid: int):
    """Live (non-zombie) processes in *pgid*, used as cancellation evidence.

    Windows has no process groups: there *pgid* is the worker pid and the
    members are the worker plus its descendants.
    """
    if not pgid:
        return []
    if IS_WINDOWS:
        return tree_members(pgid)
    members = []
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            fields = _stat_fields(int(entry))
        except (OSError, ValueError, IndexError):
            continue
        if fields[0] == "Z":
            continue
        try:
            if int(fields[2]) == int(pgid):
                members.append(int(entry))
        except (TypeError, ValueError):
            continue
    return members


def terminate_tree(pid):
    """Windows fallback for ``killpg``: terminate *pid* and its descendants."""
    if not IS_WINDOWS:
        raise RuntimeError("terminate_tree is the Windows fallback for killpg")
    members = tree_members(int(pid))
    if not members:
        raise ProcessLookupError(int(pid))
    for target in reversed(members):
        handle = _kernel32.OpenProcess(_PROCESS_TERMINATE, False, target)
        if not handle:
            continue
        try:
            _kernel32.TerminateProcess(handle, 1)
        finally:
            _kernel32.CloseHandle(handle)
    return "TREE_TERMINATE"


def shell_command(command: str):
    """What ``Popen(..., shell=IS_WINDOWS)`` needs to run a job command.

    POSIX runs the command under bash (the GPU host).  Windows needs the raw
    command line: handing cmd.exe a pre-split argv re-escapes the quotes that
    the command itself contains.
    """
    if IS_WINDOWS:
        return command
    return ["/bin/bash", "-c", command]


def collect_artifacts(artifacts_dir: str):
    files = []
    if not os.path.isdir(artifacts_dir):
        return files
    for base, _dirs, names in os.walk(artifacts_dir):
        for name in names:
            path = os.path.join(base, name)
            if not os.path.isfile(path):
                continue
            rel = os.path.relpath(path, artifacts_dir).replace(os.sep, "/")
            files.append({"path": rel, "size": os.path.getsize(path), "sha256": sha256_file(path)})
    files.sort(key=lambda item: item["path"])
    return files
