#!/usr/bin/env python3
"""A26+A27 closing evidence: T-F-1 .. T-F-5, raw output.

Run from the repository root:

    python3 scripts/tf_profiles.py

Every assertion prints the executable fact it checked.  The gateway is the real
All_in_one_mcp CLI; the session host is one long-lived process, so the pid in
two different sessions is the same.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from xys_superagent.adapters.capabilities_toml import load_capabilities
from xys_superagent.adapters.exec_session import SessionExecutor
from xys_superagent.app.profile_runtime import ProfileRuntime, load_runtime
from xys_superagent.core.profiles import ProfileError
from xys_superagent.core.ticket import Mandate
from xys_superagent.core.types import Message, WorkRef

MCP_ROOT = Path(os.environ.get("ALL_IN_ONE_MCP", "/mnt/c/Users/45140/OneDrive/Desktop/code/All_in_one_mcp"))
CAPABILITIES = ROOT / "capabilities.toml"
OBJECTS = MCP_ROOT / "data" / "capability_objects.toml"
CATALOG = MCP_ROOT / "data" / "skills" / "index" / "catalog.json"
WORK = Path("/mnt/.tf-work")
CODING_FILE = WORK / "tf1-coding.txt"
REVIEW_FILE = WORK / "tf1-review.txt"


def runtime(objects: Path = OBJECTS) -> ProfileRuntime:
    return load_runtime(
        capabilities=load_capabilities(CAPABILITIES),
        objects_path=objects,
        catalog_path=CATALOG,
    )


def executor(objects: Path = OBJECTS, instance_id: str = "dsh-1") -> SessionExecutor:
    command = [
        sys.executable,
        str(ROOT / "scripts" / "dsh_session_host.py"),
        "--mcp-root",
        str(MCP_ROOT),
        "--capabilities",
        str(CAPABILITIES),
        "--capability-objects",
        str(objects),
        "--instance-id",
        instance_id,
    ]
    return SessionExecutor(command, instance_id=instance_id, cwd=str(ROOT))


def run(executor_: SessionExecutor, lease, summary: str) -> dict:
    work = WorkRef(workspace=str(WORK), scope_paths=(str(WORK),), summary=summary, dispatch_key=summary)
    handle = executor_.hand_off_session(Mandate(scope_paths=(str(WORK),)), work, lease)
    delivery = executor_.deliver(handle, Message(intent="probe"))
    assert delivery.report is not None
    return json.loads(delivery.report.summary)


def show(label: str, payload: dict) -> None:
    print(f"\n--- {label} ---")
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def main() -> int:
    WORK.mkdir(parents=True, exist_ok=True)
    CODING_FILE.unlink(missing_ok=True)
    REVIEW_FILE.unlink(missing_ok=True)
    rt = runtime()
    ex = executor()
    failures: list[str] = []

    # T-F-1: same instance, coding writes, review is refused by the executor.
    coding = rt.lease_for(session_binding_id="tf1:coding", profile_id="coding", caller="superagent", agent_id="coding-agent")
    review = rt.lease_for(session_binding_id="tf1:review", profile_id="review", caller="superagent", agent_id="review-agent")
    first = run(ex, coding, f"WRITE {CODING_FILE}")
    second = run(ex, review, f"WRITE {REVIEW_FILE}")
    show("T-F-1a coding session (expect ok=true)", first)
    show("T-F-1b review session (expect BINDING_WRITE_DENIED)", second)
    same_pid = first.get("pid") == second.get("pid")
    if not first.get("ok") or not CODING_FILE.is_file():
        failures.append("T-F-1 coding could not write")
    if second.get("ok") or not same_pid:
        failures.append("T-F-1 review wrote, or the two sessions had different pids")
    print(f"\nT-F-1 pids: coding={first.get('pid')} review={second.get('pid')} same_instance={same_pid}")

    # T-F-2: review discovers the write tool, but call is refused.
    search = run(ex, review, "SEARCH 写一个 CSV 文件")
    call = run(ex, review, 'CALL tool:csv.write {"path":"/mnt/.tf-work/should-not-exist.csv","rows":[["a"]]}')
    show("T-F-2a review search (expect csv.write visible)", search)
    show("T-F-2b review call (expect BINDING_NOT_CALLABLE)", call)
    visible = json.dumps(search.get("events", []), ensure_ascii=False)
    if "tool:csv.write" not in visible:
        failures.append("T-F-2 write tool was not discoverable")
    if "BINDING_NOT_CALLABLE" not in json.dumps(call, ensure_ascii=False) or Path("/mnt/.tf-work/should-not-exist.csv").exists():
        failures.append("T-F-2 write call was not refused")

    # T-F-3: profile revision moved on; the old binding is stale, never silently upgraded.
    old = rt.lease_for(session_binding_id="tf3:old", profile_id="coding", caller="superagent", agent_id="coding-agent")
    bumped = WORK / "objects-rev3.toml"
    text = OBJECTS.read_text(encoding="utf-8")
    text = text.replace('profile_id = "coding"\nrevision = 2', 'profile_id = "coding"\nrevision = 3')
    bumped.write_text(text, encoding="utf-8")
    stale_rt = runtime(bumped)
    try:
        stale_rt.validate_lease(old)
        local_stale = False
    except ProfileError as exc:
        local_stale = exc.code == "PROFILE_STALE"
        show("T-F-3a host validation (expect PROFILE_STALE)", {"code": exc.code, "detail": exc.detail})
    ex3 = executor(bumped, instance_id="dsh-3")
    stale_call = run(ex3, old, 'CALL tool:file.read {"path":"/mnt/.tf-work/tf1-coding.txt"}')
    ex3.close()
    show("T-F-3b gateway call with old binding (expect BINDING_PROFILE_STALE)", stale_call)
    if not local_stale or "BINDING_PROFILE_STALE" not in json.dumps(stale_call, ensure_ascii=False):
        failures.append("T-F-3 old binding was not refused")

    # T-F-4: designer runs a pixel task; model is MiniMax and the surface has no code tools.
    designer = rt.lease_for(session_binding_id="tf4:designer", profile_id="designer", caller="superagent", agent_id="designer-agent")
    pixel = run(ex, designer, "PIXEL")
    show("T-F-4 designer session (expect MiniMax-M4, no code tools)", pixel)
    surface = json.dumps(designer.allowed_ids, ensure_ascii=False)
    if pixel.get("model") != "minimax/MiniMax-M4":
        failures.append("T-F-4 model is not the MiniMax route")
    if "tool:csv.write" in surface or "tool:shell.run" in surface:
        failures.append("T-F-4 designer surface contains a code-write tool")

    # T-F-5: break the profile selection; T-F-1 must go red.
    class Broken(ProfileRuntime):
        def select(self, *, profile_id: str = "", agent_id: str = ""):
            return self.table.select(profile_id="", agent_id="coding-agent", default="coding")

    broken = Broken(rt.table, rt.capabilities, catalog_digest=rt.catalog_digest, registry=rt.registry)
    broken_review = broken.lease_for(session_binding_id="tf5:review", profile_id="review", caller="superagent", agent_id="review-agent")
    broken_result = run(ex, broken_review, f"WRITE {REVIEW_FILE}")
    show("T-F-5 review session with profile selection bypassed (expect ok=true = T-F-1 red)", broken_result)
    if not broken_result.get("ok"):
        failures.append("T-F-5 did not go red; the selection may not be on the path")

    ex.close()
    print("\n=== RESULT ===")
    if failures:
        for item in failures:
            print("FAIL:", item)
        return 1
    print("T-F-1..T-F-5: all expected outcomes observed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
