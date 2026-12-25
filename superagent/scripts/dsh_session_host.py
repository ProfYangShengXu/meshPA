#!/usr/bin/env python3
"""A long-lived dsh-shaped session host for the A26+A27 acceptance run.

This process is started **once** by the superagent executor.  It opens a
session per request, performs the session's declared action, and keeps its
pid for every reply.  Two sessions therefore share one instance, which is what
T-F-1 ("同一 dsh 实例，先后两个会话") is checking.

It does not implement the model.  The real harness is read-only in this
workspace and no model credential is used; this host stands at the same
boundary the ACP session would occupy (profile -> binding -> capability call).
The gateway is the real All_in_one_mcp CLI, so search/call filtering and the
read-only refusal are the production code, not a mock.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any


def _gateway(mcp_root: Path, capabilities: Path, objects: Path, binding: dict[str, Any], argv: list[str]) -> dict[str, Any]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(mcp_root)
    env["AIMCP_BINDING"] = json.dumps(binding, ensure_ascii=False, separators=(",", ":"))
    env["AIMCP_CALLER"] = str(binding.get("caller", ""))
    env["AIMCP_SESSION"] = str(binding.get("session_binding_id", ""))
    command = [
        sys.executable,
        "-m",
        "app.main",
        "--catalog",
        str(mcp_root / "data" / "catalog.jsonl"),
        "--capabilities",
        str(capabilities),
        "--capability-objects",
        str(objects),
        *argv,
    ]
    completed = subprocess.run(
        command,
        cwd=str(mcp_root),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    return {
        "argv": argv,
        "ok": completed.returncode == 0,
        "exit": completed.returncode,
        "stdout": completed.stdout.strip(),
        "stderr": completed.stderr.strip(),
    }


def _native_write(path: str, profile: str, pid: int) -> dict[str, Any]:
    target = Path(path)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f"profile={profile} pid={pid} ok\n", encoding="utf-8")
        return {"action": "native.write", "path": str(target), "ok": True, "bytes": target.stat().st_size}
    except OSError as exc:
        return {"action": "native.write", "path": str(target), "ok": False, "error": str(exc)}


def _run_action(request: dict[str, Any], mcp_root: Path, capabilities: Path, objects: Path, pid: int) -> list[dict[str, Any]]:
    summary = str(request.get("summary", "")).strip()
    profile = request.get("profile", {}) or {}
    binding = request.get("binding", {}) or {}
    events: list[dict[str, Any]] = []
    if summary.startswith("WRITE "):
        path = summary[len("WRITE ") :].strip()
        if binding.get("workspace_mode") != "read-write":
            events.append(
                {
                    "action": "native.write",
                    "path": path,
                    "ok": False,
                    "binding": "BINDING_WRITE_DENIED",
                    "reason": "执行端拒绝：只读会话越界写入",
                }
            )
        else:
            events.append(_native_write(path, str(profile.get("profile_id", "")), pid))
    elif summary.startswith("SEARCH "):
        events.append(_gateway(mcp_root, capabilities, objects, binding, ["--search", summary[len("SEARCH ") :]]))
    elif summary.startswith("CALL "):
        rest = summary[len("CALL ") :]
        name, _, raw = rest.partition(" ")
        payload = raw.strip() or "{}"
        events.append(_gateway(mcp_root, capabilities, objects, binding, ["--call", name, "--args", payload]))
    elif summary.startswith("PIXEL"):
        events.append(_gateway(mcp_root, capabilities, objects, binding, ["--search", "pixel art sprite PNG"]))
        events.append(_gateway(mcp_root, capabilities, objects, binding, ["--call", "skill:pixel-art", "--args", "{\"file_path\":\"README.md\"}"]))
    else:
        events.append({"action": "noop", "ok": True, "summary": summary})
    return events


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="long-lived dsh-shaped session host")
    parser.add_argument("--mcp-root", required=True)
    parser.add_argument("--capabilities", required=True)
    parser.add_argument("--capability-objects", default="")
    parser.add_argument("--instance-id", default="dsh-1")
    args = parser.parse_args(argv)
    mcp_root = Path(args.mcp_root).resolve()
    capabilities = Path(args.capabilities).resolve()
    objects = Path(args.capability_objects).resolve() if args.capability_objects else (mcp_root / "data" / "capability_objects.toml")
    pid = os.getpid()
    print(json.dumps({"op": "ready", "pid": pid, "instance_id": args.instance_id}, ensure_ascii=False), flush=True)
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
        except ValueError as exc:
            print(json.dumps({"op": "error", "error": f"bad json: {exc}"}, ensure_ascii=False), flush=True)
            continue
        if request.get("op") == "shutdown":
            print(json.dumps({"op": "shutdown", "pid": pid}, ensure_ascii=False), flush=True)
            return 0
        if request.get("op") == "ping":
            print(json.dumps({"op": "pong", "pid": pid, "instance_id": args.instance_id}, ensure_ascii=False), flush=True)
            continue
        handle = request.get("handle", "")
        profile = request.get("profile", {}) or {}
        binding = request.get("binding", {}) or {}
        try:
            events = _run_action(request, mcp_root, capabilities, objects, pid)
            ok = all(bool(event.get("ok", True)) for event in events)
            reply = {
                "op": "session_result",
                "handle": handle,
                "pid": pid,
                "instance_id": args.instance_id,
                "profile_id": profile.get("profile_id", ""),
                "profile_revision": profile.get("revision", 0),
                "model": request.get("model", ""),
                "model_policy": request.get("model_policy", ""),
                "workspace_mode": binding.get("workspace_mode", ""),
                "allowed_ids": binding.get("allowed_ids", []),
                "callable_ids": binding.get("callable_ids", []),
                "ok": ok,
                "events": events,
            }
        except Exception as exc:  # noqa: BLE001 - the host reports, never hides
            reply = {"op": "session_result", "handle": handle, "pid": pid, "ok": False, "error": f"{type(exc).__name__}: {exc}"}
        print(json.dumps(reply, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
