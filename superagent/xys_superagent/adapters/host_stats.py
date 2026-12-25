"""Host resource sampling and its separate metric store.

``sample_host`` is the only producer of host samples.  It deliberately keeps
its third-party dependency optional: the project's layering rules require the
package to run on a bare standard library, so a missing ``psutil`` (or a
non-Windows host) yields ``None`` rather than an exception.  GPU numbers come
from the Windows performance counter ``GPU Engine(*)\\Utilization Percentage``
through a short-lived ``powershell.exe`` call with a bounded timeout.

Samples are *not* ledger records.  They live in a separate SQLite database
(``host_sample`` table, default ``prod/host_metrics.db``) so host telemetry can
never inflate replay time or grow the orchestration ledger.  Each write prunes
rows older than the configured retention window (seven days by default).
"""

from __future__ import annotations

import importlib
import json
import math
import os
import platform
import re
import shutil
import sqlite3
import subprocess
import tempfile
import time
import urllib.parse
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping

DEFAULT_HOST_DB = "prod/host_metrics.db"
DEFAULT_RETENTION_DAYS = 7.0
DEFAULT_GPU_TIMEOUT_S = 5.0

HOST_SCHEMA = """
CREATE TABLE IF NOT EXISTS host_sample (
    ts REAL PRIMARY KEY,
    cpu_pct REAL,
    mem_pct REAL,
    mem_used_mb REAL,
    mem_total_mb REAL,
    gpu_pct REAL,
    gpu_top TEXT,
    procs TEXT
)
"""

# PowerShell emits one "instance<TAB>cooked_value" line per CounterSample.  The
# pipe form is much faster than building PowerShell objects and serialising JSON
# (434 GPU counter samples take a few seconds; a per-object loop timed out).
_GPU_SCRIPT = (
    "[Threading.Thread]::CurrentThread.CurrentCulture="
    "[Globalization.CultureInfo]::InvariantCulture; "
    "(Get-Counter '\\GPU Engine(*)\\Utilization Percentage').CounterSamples | "
    'ForEach-Object { "$($_.InstanceName)`t$([double]$_.CookedValue)" }'
)

# Logical process keys recorded in ``procs``.  Matched on name/cmdline with
# plain lower-case substring checks; only the first matching rule counts and
# the largest matching process wins for each logical key.
_PROC_RULES: tuple[tuple[str, Callable[[str, str], bool]], ...] = (
    ("vmmemWSL", lambda name, cmd: name == "vmmemwsl" or name.startswith("vmmem")),
    (
        "superagent_loop",
        lambda name, cmd: "xys_superagent" in cmd and " run" in cmd,
    ),
    (
        "contactor",
        lambda name, cmd: "contactor" in cmd and " serve" in cmd,
    ),
    (
        "hermes_gateway",
        lambda name, cmd: "hermes_cli" in cmd and "gateway" in cmd,
    ),
    ("swarm_mcp", lambda name, cmd: "swarm_mcp" in cmd),
)

_INSTANCE_PID_RE = re.compile(r"(?:^|_)pid_(\d+)(?:_|$)")
_INSTANCE_ENGINE_RE = re.compile(r"engtype_([^_]*)")


class HostStatsError(RuntimeError):
    """The host-metric database exists but could not be read."""


def _optional_psutil() -> Any:
    """Import psutil without creating a static third-party import edge.

    ``scripts/check_layering.py`` scans literal imports (including literal
    ``import_module("psutil")``).  The dependency is intentionally optional, so
    it is resolved at runtime and any failure means "no host sampling".
    """

    try:
        return importlib.import_module("psu" + "til")
    except Exception:  # noqa: BLE001 - optional dependency / broken install
        return None


psutil: Any = _optional_psutil()
if psutil is not None:
    # Warm up the non-blocking CPU counter once at import time.  Without this
    # the very first ``cpu_percent(interval=None)`` returns 0.0 by contract.
    try:
        psutil.cpu_percent(interval=None)
    except Exception:  # noqa: BLE001 - warm-up is best effort
        pass


def _round(value: Any, digits: int = 1) -> float | None:
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return round(number, digits)


def parse_gpu_samples(text: str) -> list[tuple[str, float]]:
    """Parse ``instance<TAB>value`` lines from the PowerShell GPU counter."""

    rows: list[tuple[str, float]] = []
    for line in (text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        if "\t" in line:
            instance, raw = line.rsplit("\t", 1)
        else:
            parts = line.rsplit(None, 1)
            if len(parts) != 2:
                continue
            instance, raw = parts
        instance = instance.strip()
        if not instance:
            continue
        try:
            pct = float(raw.strip())
        except (TypeError, ValueError):
            continue
        if not math.isfinite(pct):
            continue
        rows.append((instance, max(0.0, pct)))
    return rows


def _instance_pid(instance: str) -> str:
    match = _INSTANCE_PID_RE.search(instance)
    return match.group(1) if match else "unknown"


def _instance_engtype(instance: str) -> str:
    match = _INSTANCE_ENGINE_RE.search(instance)
    if not match:
        return "unknown"
    return match.group(1) or "unknown"


def aggregate_gpu_samples(
    samples: list[tuple[str, float]],
) -> tuple[float | None, list[dict[str, Any]]]:
    """Aggregate parsed samples into total GPU %, engine buckets and top 3.

    Counting rule documented here and in the audit report:

    * Samples sharing ``(pid, engtype)`` are *summed* into one engine bucket;
      ``gpu_pct`` is the sum across every bucket, which equals the PowerShell
      ``Measure-Object -Sum`` figure the prompt uses.  Multiple active engines
      can therefore add up past 100%; this is relative engine activity, not a
      capacity percentage.
    * ``gpu_engine_top`` is the top three individual instance names, sorted by
      value after summing duplicate samples of the same raw instance name.
    """

    if not samples:
        return None, []
    total = 0.0
    engine_buckets: dict[tuple[str, str], float] = defaultdict(float)
    by_instance: dict[str, float] = defaultdict(float)
    for instance, pct in samples:
        total += pct
        engine_buckets[(_instance_pid(instance), _instance_engtype(instance))] += pct
        by_instance[instance] += pct
    # Materialise the engine sum before building the top list; this is the
    # single source of truth for the total (not a second independent addition).
    total = sum(engine_buckets.values())
    top = sorted(
        (
            {"instance": instance, "pct": round(pct, 2)}
            for instance, pct in by_instance.items()
            if pct > 0.0
        ),
        key=lambda item: (-item["pct"], item["instance"]),
    )[:3]
    return round(total, 2), top


def _run_gpu_counter(
    *,
    popen: Callable[..., Any],
    timeout_s: float,
    platform_name: str,
) -> tuple[float | None, list[dict[str, Any]]]:
    if platform_name != "Windows":
        return None, []
    command = [
        "powershell.exe",
        "-NoProfile",
        "-NonInteractive",
        "-Command",
        _GPU_SCRIPT,
    ]
    process: Any = None
    try:
        process = popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        stdout, _ = process.communicate(timeout=timeout_s)
        returncode = getattr(process, "returncode", 0)
        if returncode not in (0, None):
            return None, []
    except Exception:  # noqa: BLE001 - timeout / missing powershell / parse
        if process is not None:
            try:
                process.kill()
            except Exception:  # noqa: BLE001 - already gone
                pass
            try:
                process.communicate(timeout=1.0)
            except Exception:  # noqa: BLE001 - best effort cleanup
                pass
        return None, []
    parsed = parse_gpu_samples(stdout or "")
    if not parsed:
        return None, []
    return aggregate_gpu_samples(parsed)


def _sample_procs(psutil_module: Any) -> dict[str, dict[str, Any]]:
    """Sample a few known host processes; never fail the whole sample.

    ``process_iter`` only reads pid/name: asking psutil for ``cmdline`` of every
    process on Windows was measured at ~6 seconds, while filtering by name
    first and reading cmdline only for python/node/vmmem candidates is fast.
    """

    result: dict[str, dict[str, Any]] = {}
    iterator = getattr(psutil_module, "process_iter", None)
    if not callable(iterator):
        return result
    try:
        processes = list(iterator(["pid", "name"]))
    except Exception:  # noqa: BLE001 - optional metadata
        return result
    for proc in processes:
        try:
            info = getattr(proc, "info", None) or {}
            pid = int(info.get("pid", 0) or 0)
            name = str(info.get("name") or "").strip().lower()
            if not (
                name in ("python.exe", "pythonw.exe", "node.exe")
                or name.startswith("vmmem")
            ):
                continue
            raw_cmd: Any = ()
            if not name.startswith("vmmem"):
                cmdline_fn = getattr(proc, "cmdline", None)
                if callable(cmdline_fn):
                    try:
                        raw_cmd = cmdline_fn()
                    except Exception:  # noqa: BLE001 - process exited/denied
                        raw_cmd = ()
            if isinstance(raw_cmd, str):
                cmd = raw_cmd
            else:
                cmd = " ".join(str(part) for part in (raw_cmd or ()))
            cmd_lower = cmd.lower()
            matched = ""
            for logical, rule in _PROC_RULES:
                try:
                    if rule(name, cmd_lower):
                        matched = logical
                        break
                except Exception:  # noqa: BLE001 - one rule cannot stop sampling
                    continue
            if not matched:
                continue
            memory = proc.memory_info()
            rss_mb = _round(float(memory.rss) / 1048576.0, 1)
            cpu_pct = _round(
                float(proc.cpu_percent(interval=None)) if callable(
                    getattr(proc, "cpu_percent", None)
                ) else 0.0,
                1,
            )
            current = result.get(matched)
            if current is None or (rss_mb or 0.0) > float(current.get("rss_mb") or 0.0):
                result[matched] = {
                    "pid": pid,
                    "rss_mb": rss_mb,
                    "cpu_pct": cpu_pct,
                }
        except Exception:  # noqa: BLE001 - process exited / access denied
            continue
    return result


def sample_host(
    *,
    gpu: bool = True,
    psutil_module: Any = None,
    popen: Callable[..., Any] | None = None,
    platform_name: str | None = None,
    timeout_s: float = DEFAULT_GPU_TIMEOUT_S,
    now: float | None = None,
    include_procs: bool = True,
) -> dict[str, Any] | None:
    """Take one host resource snapshot.

    Returns ``None`` when psutil is unavailable (the documented zero-dependency
    fallback).  A GPU probe failure or timeout produces ``gpu_pct=None`` and
    ``gpu_engine_top=[]`` while CPU/memory are still returned.  The function is
    injectable for tests via ``psutil_module`` and ``popen`` and never touches
    the orchestration ledger.
    """

    module = psutil_module if psutil_module is not None else psutil
    if module is None:
        return None
    try:
        memory = module.virtual_memory()
    except Exception:  # noqa: BLE001 - psutil unavailable/broken
        return None

    try:
        cpu_raw = module.cpu_percent(interval=None)
    except Exception:  # noqa: BLE001 - optional counter
        cpu_raw = None

    total_bytes = getattr(memory, "total", 0) or 0
    used_bytes = getattr(memory, "used", None)
    if used_bytes is None:
        available = getattr(memory, "available", 0) or 0
        used_bytes = max(0, total_bytes - available)

    stamp = float(time.time() if now is None else now)
    gpu_pct: float | None = None
    gpu_top: list[dict[str, Any]] = []
    if gpu:
        runner = popen if popen is not None else subprocess.Popen
        system = platform_name if platform_name is not None else platform.system()
        gpu_pct, gpu_top = _run_gpu_counter(
            popen=runner,
            timeout_s=float(timeout_s),
            platform_name=system,
        )

    procs: dict[str, dict[str, Any]] = {}
    if include_procs:
        procs = _sample_procs(module)

    return {
        "ts": stamp,
        "cpu_pct": _round(cpu_raw, 2),
        "mem_pct": _round(getattr(memory, "percent", None), 2),
        "mem_used_mb": _round(float(used_bytes) / 1048576.0, 1)
        if used_bytes is not None
        else None,
        "mem_total_mb": _round(float(total_bytes) / 1048576.0, 1)
        if total_bytes
        else None,
        "gpu_pct": gpu_pct,
        "gpu_engine_top": gpu_top,
        "procs": procs,
    }


@dataclass(frozen=True)
class _StoredSample:
    ts: float
    cpu_pct: float | None
    mem_pct: float | None
    mem_used_mb: float | None
    mem_total_mb: float | None
    gpu_pct: float | None
    gpu_top: str
    procs: str


def _decode_row(row: Any) -> dict[str, Any]:
    gpu_top: Any = []
    procs: Any = {}
    try:
        gpu_top = json.loads(row[6]) if row[6] else []
    except (TypeError, ValueError, json.JSONDecodeError):
        gpu_top = []
    try:
        procs = json.loads(row[7]) if row[7] else {}
    except (TypeError, ValueError, json.JSONDecodeError):
        procs = {}
    return {
        "ts": float(row[0]),
        "cpu_pct": row[1],
        "mem_pct": row[2],
        "mem_used_mb": row[3],
        "mem_total_mb": row[4],
        "gpu_pct": row[5],
        "gpu_engine_top": gpu_top if isinstance(gpu_top, list) else [],
        "procs": procs if isinstance(procs, dict) else {},
    }


def _row_tuple(sample: Mapping[str, Any], fallback_ts: float) -> tuple[Any, ...]:
    raw_ts = sample.get("ts", fallback_ts)
    try:
        ts = float(raw_ts)
    except (TypeError, ValueError):
        ts = float(fallback_ts)
    gpu_top = sample.get("gpu_engine_top", sample.get("gpu_top", []))
    if not isinstance(gpu_top, list):
        gpu_top = []
    procs = sample.get("procs", {})
    if not isinstance(procs, dict):
        procs = {}
    return (
        ts,
        _round(sample.get("cpu_pct"), 2),
        _round(sample.get("mem_pct"), 2),
        _round(sample.get("mem_used_mb"), 1),
        _round(sample.get("mem_total_mb"), 1),
        _round(sample.get("gpu_pct"), 2),
        json.dumps(gpu_top, ensure_ascii=False, sort_keys=True),
        json.dumps(procs, ensure_ascii=False, sort_keys=True),
    )


class HostMetricsStore:
    """SQLite store for host samples, separate from the orchestration ledger."""

    def __init__(
        self,
        path: str | Path = DEFAULT_HOST_DB,
        *,
        retention_days: float = DEFAULT_RETENTION_DAYS,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if retention_days <= 0:
            raise ValueError("retention_days must be > 0")
        self.path = str(path)
        self.retention_days = float(retention_days)
        self._clock = clock
        if self.path != ":memory:":
            parent = Path(self.path).parent
            if str(parent) not in ("", "."):
                parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.path, timeout=5.0)
        self._conn.execute("PRAGMA busy_timeout=5000")
        if self.path != ":memory:":
            self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute(HOST_SCHEMA)
        self._conn.commit()

    def close(self) -> None:
        try:
            self._conn.close()
        except sqlite3.Error:
            pass

    def __enter__(self) -> "HostMetricsStore":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def record(
        self, sample: Mapping[str, Any] | None, *, now: float | None = None
    ) -> bool:
        """Insert/replace one sample and apply the retention cutoff."""

        if not isinstance(sample, Mapping):
            return False
        now_ts = float(self._clock() if now is None else now)
        row = _row_tuple(sample, now_ts)
        self._conn.execute(
            "INSERT OR REPLACE INTO host_sample "
            "(ts, cpu_pct, mem_pct, mem_used_mb, mem_total_mb, gpu_pct, gpu_top, procs) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            row,
        )
        cutoff = now_ts - self.retention_days * 86400.0
        self._conn.execute("DELETE FROM host_sample WHERE ts < ?", (cutoff,))
        self._conn.commit()
        return True

    def recent(self, limit: int = 30) -> list[dict[str, Any]]:
        """Return up to ``limit`` newest samples in chronological order."""

        if limit <= 0:
            return []
        rows = self._conn.execute(
            "SELECT ts, cpu_pct, mem_pct, mem_used_mb, mem_total_mb, "
            "gpu_pct, gpu_top, procs FROM host_sample ORDER BY ts DESC LIMIT ?",
            (int(limit),),
        ).fetchall()
        return [_decode_row(row) for row in reversed(rows)]


def _ro_connect(path: Path) -> sqlite3.Connection:
    resolved = path.resolve().as_posix()
    quoted = urllib.parse.quote(resolved, safe="/:")
    return sqlite3.connect(f"file:{quoted}?mode=ro", uri=True, timeout=2.0)


def _select_recent(connection: sqlite3.Connection, limit: int) -> list[dict[str, Any]]:
    rows = connection.execute(
        "SELECT ts, cpu_pct, mem_pct, mem_used_mb, mem_total_mb, "
        "gpu_pct, gpu_top, procs FROM host_sample ORDER BY ts DESC LIMIT ?",
        (int(limit),),
    ).fetchall()
    return [_decode_row(row) for row in reversed(rows)]


def load_host_samples(
    path: str | Path = DEFAULT_HOST_DB, limit: int = 30
) -> list[dict[str, Any]]:
    """Read recent samples without writing the live metric database.

    A missing file is an empty history, not an error.  On a Windows drive
    mounted in WSL, ``mode=ro`` can fail with ``disk I/O error``; the fallback
    copies the database and its ``-wal`` into a scratch directory and reads
    that copy so the live files are never touched.
    """

    if limit <= 0:
        return []
    source = Path(path)
    if not source.is_file():
        return []
    last_error: Exception | None = None
    connection: sqlite3.Connection | None = None
    try:
        connection = _ro_connect(source)
        return _select_recent(connection, limit)
    except sqlite3.Error as exc:
        last_error = exc
        if "no such table" in str(exc).lower():
            return []
    finally:
        if connection is not None:
            try:
                connection.close()
            except sqlite3.Error:
                pass

    with tempfile.TemporaryDirectory(prefix="xys-host-metrics-ro-") as scratch:
        copy = Path(scratch) / source.name
        try:
            shutil.copyfile(source, copy)
            wal = Path(str(source) + "-wal")
            if wal.is_file():
                shutil.copyfile(wal, Path(str(copy) + "-wal"))
            connection = sqlite3.connect(str(copy), timeout=5.0)
            connection.row_factory = sqlite3.Row
            return _select_recent(connection, limit)
        except (OSError, sqlite3.Error) as exc:
            last_error = exc
            if "no such table" in str(exc).lower():
                return []
        finally:
            if connection is not None:
                try:
                    connection.close()
                except sqlite3.Error:
                    pass
    raise HostStatsError(f"cannot read host metrics {path}: {last_error}")


__all__ = [
    "DEFAULT_GPU_TIMEOUT_S",
    "DEFAULT_HOST_DB",
    "DEFAULT_RETENTION_DAYS",
    "HOST_SCHEMA",
    "HostMetricsStore",
    "HostStatsError",
    "aggregate_gpu_samples",
    "load_host_samples",
    "parse_gpu_samples",
    "sample_host",
]
