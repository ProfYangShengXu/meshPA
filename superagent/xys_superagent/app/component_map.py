"""组件 → 地址映射：读表、验活、生成文档。

The map (``data/component_map.toml``) is the single source; the Markdown page is
generated from it so the human-readable list cannot drift away from the table.
Verification is deliberately shallow -- "does this path exist / does this port
accept a connection" -- because the failure mode we care about is *a wrong
address*, not "is the service healthy".

Absent services are reported as ``down`` (with the probe used), not as errors:
``dsh.web`` needs a manual start and being closed is normal.

Every entry also carries a ``host`` (``windows`` / ``wsl`` / ``remote``, default
``windows``).  One map has to be readable from both machines, so a path that
belongs to the *other* host is not an error: ``check`` only probes this host and
reports the rest as ``skipped`` with ``detail = "other host: <host>"``.  That is
why the same table is green on Windows and on WSL -- each side only owns its
own half, and cross-host rows never turn into ``missing``.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

KINDS = frozenset({"path", "wsl_path", "url", "command", "remote"})
VERIFIES = frozenset({"exists", "wsl_exists", "tcp", "which", "unverified"})
#: 条目归哪台机器所有。
#: ``remote`` 是第三种：既不在 Windows 也不在 WSL（GPU 机、VPS）。
HOSTS = frozenset({"windows", "wsl", "remote"})
#: 老数据没有 ``host`` 也照样读得出来：缺省就是 Windows（表最初就是为它写的）。
DEFAULT_HOST = "windows"
DEFAULT_PATH = Path(__file__).resolve().parents[2] / "data" / "component_map.toml"
REQUIRED_KEYS = ("id", "name", "kind", "address", "verify", "owner")
WSL_DISTRO = "Ubuntu"

#: ``doctor`` 的整体探活预算。单个探针自己有 timeout（tcp 1.5s、wsl 15s），但
#: 条目一多就会叠成几十秒；过了这条线没探完的条目记 ``unknown``，不许把
#: doctor 挂死。``unknown`` 不是 ``missing``：它只说“没验出来”，不动退出码。
DOCTOR_TIMEOUT_S = 30.0


class MapError(RuntimeError):
    """The map itself is malformed (bad kind, duplicate id, missing field)."""


@dataclass(frozen=True)
class Component:
    id: str
    name: str
    kind: str
    address: str
    verify: str
    owner: str
    host: str = DEFAULT_HOST
    scope: str = "local"
    notes: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "kind": self.kind,
            "host": self.host,
            "address": self.address,
            "verify": self.verify,
            "owner": self.owner,
            "scope": self.scope,
            "notes": self.notes,
        }


def current_host() -> str:
    """Which machine this process is running on -- the gate for ``host``."""

    return "windows" if os.name == "nt" else "wsl"


def load(path: str | Path = DEFAULT_PATH) -> list[Component]:
    target = Path(path)
    if not target.exists():
        raise MapError(f"map not found: {target}")
    try:
        data = tomllib.loads(target.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise MapError(f"{target} is not valid TOML: {exc}") from exc

    rows = data.get("component") or []
    if not isinstance(rows, list) or not rows:
        raise MapError("map must contain at least one [[component]]")
    out: list[Component] = []
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            raise MapError("[[component]] must be a table")
        missing = [key for key in REQUIRED_KEYS if not str(row.get(key) or "").strip()]
        if missing:
            raise MapError(f"component {row.get('id')!r} missing {', '.join(missing)}")
        kind = str(row["kind"])
        verify = str(row["verify"])
        if kind not in KINDS:
            raise MapError(f"{row['id']}: unknown kind {kind!r} (allowed: {sorted(KINDS)})")
        if verify not in VERIFIES:
            raise MapError(f"{row['id']}: unknown verify {verify!r} (allowed: {sorted(VERIFIES)})")
        host = str(row.get("host") or DEFAULT_HOST).strip()
        if host not in HOSTS:
            raise MapError(f"{row['id']}: unknown host {host!r} (allowed: {sorted(HOSTS)})")
        ident = str(row["id"])
        if ident in seen:
            raise MapError(f"duplicate id {ident!r}: one address per id, ids never get reused")
        seen.add(ident)
        out.append(
            Component(
                id=ident,
                name=str(row["name"]),
                kind=kind,
                address=str(row["address"]),
                verify=verify,
                owner=str(row["owner"]),
                host=host,
                scope=str(row.get("scope") or "local"),
                notes=str(row.get("notes") or ""),
            )
        )
    return out


# ---------------------------------------------------------------------------
# 探针
# ---------------------------------------------------------------------------


def _probe_exists(address: str) -> tuple[str, str]:
    ok = Path(address).exists()
    return ("ok" if ok else "missing", "path exists" if ok else "path not found")


def _probe_wsl(address: str) -> tuple[str, str]:
    if current_host() == "wsl":
        # 已经在发行版里：路径就在眼前，直接看，不要再绕一次 wsl.exe。
        ok = Path(address).exists()
        return ("ok", "wsl path exists") if ok else ("missing", "wsl path not found")
    argv = ["wsl.exe", "-d", WSL_DISTRO, "-u", "root", "--", "test", "-e", address]
    try:
        proc = subprocess.run(argv, capture_output=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return "unknown", f"wsl probe failed: {type(exc).__name__}"
    return ("ok", "wsl path exists") if proc.returncode == 0 else ("missing", "wsl path not found")


def _probe_tcp(address: str, timeout: float = 1.5) -> tuple[str, str]:
    parsed = urlparse(address if "//" in address else f"//{address}")
    host, port = parsed.hostname, parsed.port
    if not host or not port:
        return "unknown", "address has no host:port"
    try:
        with socket.create_connection((host, port), timeout):
            return "ok", f"tcp {host}:{port} accepted"
    except OSError as exc:
        return "down", f"tcp {host}:{port} refused/timeout ({type(exc).__name__})"


def _probe_which(address: str) -> tuple[str, str]:
    found = shutil.which(address)
    return ("ok", f"resolved to {found}") if found else ("missing", "not on PATH")


PROBES: dict[str, Callable[[str], tuple[str, str]]] = {
    "exists": _probe_exists,
    "wsl_exists": _probe_wsl,
    "tcp": _probe_tcp,
    "which": _probe_which,
}


def _probe_within(
    probe: Callable[[str], tuple[str, str]], address: str, budget: float, total: float
) -> tuple[str, str]:
    """Run one probe in a daemon thread and give up after ``budget`` seconds.

    The per-probe timeouts (tcp 1.5s, wsl 15s) bound a single probe; this bounds
    the *whole* run.  An abandoned probe keeps running in the background and we
    report ``unknown`` -- the point is that ``doctor`` never hangs.
    """

    box: dict[str, tuple[str, str]] = {}

    def run() -> None:
        try:
            box["result"] = probe(address)
        except Exception as exc:  # noqa: BLE001 - a broken probe is a "not verified"
            box["result"] = ("unknown", f"probe raised {type(exc).__name__}: {exc}")

    worker = threading.Thread(target=run, name="component-probe", daemon=True)
    worker.start()
    worker.join(budget)
    if worker.is_alive():
        return "unknown", f"no answer within the {total:g}s budget (abandoned, not missing)"
    return box.get("result") or ("unknown", "probe returned nothing")


def check(
    components: list[Component] | None = None,
    *,
    path: str | Path = DEFAULT_PATH,
    probe_remote: bool = False,
    probes: dict[str, Callable[[str], tuple[str, str]]] | None = None,
    timeout: float | None = None,
    host: str | None = None,
) -> list[dict[str, Any]]:
    """Probe the components that belong to *this* host; ``timeout`` caps the run.

    Entries owned by another host come back as ``skipped`` with
    ``detail = "other host: <host>"``: a Windows path is not broken inside WSL,
    it is just not ours.  Only ``missing`` on a local entry says "wrong
    address", so cross-host rows never touch the exit code.  ``host``
    overrides the detection (tests use it to stand in for the other machine);
    the probe actually run is still the local one.
    """

    items = components if components is not None else load(path)
    current = current_host() if host is None else host
    if current not in HOSTS:
        raise MapError(f"unknown host {current!r} (allowed: {sorted(HOSTS)})")
    table = dict(PROBES if probes is None else probes)
    deadline = None if timeout is None else time.monotonic() + timeout
    out: list[dict[str, Any]] = []
    for item in items:
        remote = item.host == "remote" or item.scope == "remote"
        ours = item.host == current or (remote and probe_remote)
        if item.verify == "unverified":
            status, detail = "unverified", "no probe declared"
        elif not ours:
            status = "skipped"
            detail = (
                "other host: remote（要真验加 --probe-remote）"
                if remote
                else f"other host: {item.host}"
            )
        else:
            probe = table.get(item.verify)
            if probe is None:
                status, detail = "unknown", f"no probe for {item.verify!r}"
            elif deadline is None:
                status, detail = probe(item.address)
            else:
                budget = deadline - time.monotonic()
                if budget <= 0:
                    status = "unknown"
                    detail = f"{timeout:g}s budget used up before this probe"
                else:
                    status, detail = _probe_within(probe, item.address, budget, timeout)
        out.append({**item.as_dict(), "status": status, "detail": detail})
    return out


def summarize(report: list[dict[str, Any]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for row in report:
        counts[row["status"]] = counts.get(row["status"], 0) + 1
    return dict(sorted(counts.items()))


def doctor_section(
    *, path: str | Path | None = None, timeout: float = DOCTOR_TIMEOUT_S
) -> tuple[str, str]:
    """The ``doctor`` one-liner for this map: ``(OK|FAIL, detail)``.

    Only ``missing`` is a failure -- an address that is written down and is not
    there.  ``down`` (service closed), ``unverified`` (declared), ``unknown``
    (probe ran out of budget) and ``skipped`` (another host's entry, or a
    ``remote`` one without ``--probe-remote``) are readings, not errors, so
    cross-host entries never turn red just because they were not probed.
    """

    target = DEFAULT_PATH if path is None else path
    try:
        report = check(load(target), timeout=timeout)
    except MapError as exc:
        return "FAIL", f"map unreadable: {exc}"
    counts = summarize(report)
    tally = " ".join(f"{key}={value}" for key, value in counts.items())
    missing = [row["id"] for row in report if row["status"] == "missing"]
    detail = f"{len(report)} 条 {tally}；第一个 missing: {missing[0] if missing else '无'}"
    return ("FAIL" if missing else "OK"), detail


# ---------------------------------------------------------------------------
# 生成文档（不手改）
# ---------------------------------------------------------------------------


def render_markdown(
    report: list[dict[str, Any]],
    *,
    generated_at: float | None = None,
    host: str | None = None,
) -> str:
    # 0 is a real timestamp (epoch), not "missing": tests render both sides the
    # same way so the only differing line is the one they drop.
    moment = time.time() if generated_at is None else generated_at
    stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(moment))
    seen_on = current_host() if host is None else host
    lines = [
        "# A31 · 组件与地址映射",
        "",
        "> 本页由 `python -m xys_superagent.app.component_map --write` 生成，**不要手改**。",
        f"> 生成时间：{stamp}；真源：`data/component_map.toml`。",
        f"> 状态取自**本机**（host=`{seen_on}`）探活；其它宿主的条目记 `skipped`，跨主机不算 `missing`。",
        "> 判据：`path`/`wsl_path` 要存在，`url` 要能建立 TCP，`unverified` 是明确标注的未验证项。",
        "",
        "| id | 组件 | 主机 | 地址 | 探针 | 状态 | 归属 |",
        "|---|---|---|---|---|---|---|",
    ]
    icon = {"ok": "✅ ok", "missing": "❌ missing", "down": "⏸ down", "skipped": "– skipped",
            "unverified": "⚠ unverified", "unknown": "? unknown"}
    for row in report:
        lines.append(
            f"| `{row['id']}` | {row['name']} | {row['host']} | `{row['address']}` | "
            f"{row['verify']} | {icon.get(row['status'], row['status'])} | {row['owner']} |"
        )
    counts = summarize(report)
    lines += [
        "",
        "## 计数",
        "",
        "```",
        " ".join(f"{k}={v}" for k, v in counts.items()),
        "```",
        "",
        "## 维护规则",
        "",
        "1. **地址只在这一份 TOML 里改**；文档与探针都从它派生。",
        "2. 加组件 = 加一条 `[[component]]`，并跑一次 `--check`；新增的 `missing` 就是这次改动要解决的问题。",
        "3. `down` 不等于坏：`dsh.web` 要手动起，关着是常态；`missing` 才说明地址写错了。",
        "4. `host` 决定这条归谁：`windows` / `wsl` / `remote`（缺省 `windows`）。本机只探自己的那几条，"
        "别的宿主记 `skipped`，**不算 `missing`** —— 一张表两边都能跑。",
        "5. `remote` 条目默认 `skipped`，要真验得加 `--probe-remote`（会尝试连，不会自动 ssh 登录）。",
        "6. 删除组件时同步删条目；**不要**为了“留个纪念”把死地址留在表里 —— 那会让每一次 check 都带一条噪声。",
        "",
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m xys_superagent.app.component_map")
    parser.add_argument("--map", default=str(DEFAULT_PATH))
    parser.add_argument("--check", action="store_true", help="探活并打印 JSON 报告")
    parser.add_argument("--write", metavar="MD", nargs="?", const="docs/A31-组件与地址映射.md",
                        help="用当前探活结果重写文档")
    parser.add_argument("--probe-remote", action="store_true", help="也探 remote 条目")
    args = parser.parse_args(argv)

    try:
        components = load(args.map)
    except MapError as exc:
        print(json.dumps({"error": "BAD_MAP", "detail": str(exc)}, ensure_ascii=False))
        return 2

    report = check(components, probe_remote=args.probe_remote)
    if args.write:
        target = Path(args.write)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(render_markdown(report), encoding="utf-8")
    if args.check or not args.write:
        print(json.dumps({"summary": summarize(report), "items": report}, ensure_ascii=False, indent=1))
    if args.write:
        print(f"wrote {args.write}", file=sys.stderr)
    # missing is the only status that means "the address is wrong".
    return 0 if not any(row["status"] == "missing" for row in report) else 1


if __name__ == "__main__":
    raise SystemExit(main())
