#!/usr/bin/env python3
"""T-F-1 through the real pass loop, plus the T-F-5 'delete the selection' red.

Usage:
    python3 scripts/tf_loop_evidence.py --label normal --source /mnt/d/code/xys-superagent-prototype
    python3 scripts/tf_loop_evidence.py --label broken --source /mnt/.tf-work/broken
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path("/mnt/d/code/xys-superagent-prototype")
MCP = Path("/mnt/c/Users/45140/OneDrive/Desktop/code/All_in_one_mcp")
CAPS = ROOT / "capabilities.toml"
OBJECTS = MCP / "data" / "capability_objects.toml"
CATALOG = MCP / "data" / "skills" / "index" / "catalog.json"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--label", required=True)
    parser.add_argument("--source", default=str(ROOT))
    parser.add_argument("--work", default="")
    args = parser.parse_args()
    work = Path(args.work) if args.work else Path(f"/mnt/.tf-work/loop-{args.label}")
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    events = work / "events.jsonl"
    events.write_text(
        "\n".join(
            json.dumps(row, ensure_ascii=False)
            for row in [
                {
                    "external_id": "tf-1-coding",
                    "actor": "alice",
                    "actor_kind": "person",
                    "text": f"WRITE {work}/tf1-coding.txt",
                    "summary": f"WRITE {work}/tf1-coding.txt",
                    "workspace": str(work),
                    "scope_paths": [str(work)],
                    "mentions_agent": True,
                    "profile": "coding",
                    "agent": "coding-agent",
                    "thread": "tf1",
                },
                {
                    "external_id": "tf-1-review",
                    "actor": "alice",
                    "actor_kind": "person",
                    "text": f"WRITE {work}/tf1-review.txt",
                    "summary": f"WRITE {work}/tf1-review.txt",
                    "workspace": str(work),
                    "scope_paths": [str(work)],
                    "mentions_agent": True,
                    "profile": "review",
                    "agent": "review-agent",
                    "thread": "tf2",
                },
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    config = work / "config.toml"
    config.write_text(
        f'''[app]
database = "{work}/ledger.db"
poll_interval_s = 0.2
host = "superagent"

[policy]
allowed_people = ["alice"]
agent_name = "xys_superagent"
allowed_actions = ["read", "write", "commit", "test"]
max_rounds = 2
allowed_scope_roots = ["/mnt"]
default_scope_paths = ["."]
default_executor = "dsh"

[sources.local]
kind = "file"
path = "{events}"
workspace = "{work}"

[executor]
kind = "session"
instance_id = "dsh-loop"
command = [
  "python3",
  "{ROOT}/scripts/dsh_session_host.py",
  "--mcp-root", "{MCP}",
  "--capabilities", "{CAPS}",
  "--capability-objects", "{OBJECTS}",
  "--instance-id", "dsh-loop",
]
cwd = "{ROOT}"

[profiles]
objects = "{OBJECTS}"
catalog = "{CATALOG}"
default = "coding"
''',
        encoding="utf-8",
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = str(args.source)
    completed = subprocess.run(
        [sys.executable, "-m", "xys_superagent.app.cli", "run", "--config", str(config), "--max-passes", "6"],
        cwd=str(args.source),
        env=env,
        capture_output=True,
        text=True,
    )
    sys.path.insert(0, str(args.source))
    from xys_superagent.adapters.store_sqlite import SqliteStore

    store = SqliteStore(str(work / "ledger.db"))
    bound = {}
    for record in store.since(None):
        if record.kind == "session_bound":
            payload = dict(record.payload)
            bound[payload.get("ticket_id")] = payload
    store.close()
    tickets = []
    import sqlite3

    con = sqlite3.connect(work / "ledger.db")
    con.row_factory = sqlite3.Row
    # tickets are rebuilt from batch records; read the latest snapshot per id.
    latest = {}
    for row in con.execute("select payload from records where kind='batch'"):
        payload = json.loads(row["payload"])
        for ticket in payload.get("tickets", []):
            latest[ticket["id"]] = ticket
    con.close()
    for ticket in latest.values():
        tprops = bound.get(ticket["id"], {})
        tickets.append(
            {
                "id": ticket["id"],
                "profile_field": ticket.get("profile"),
                "agent_field": ticket.get("agent"),
                "bound_profile": tprops.get("profile_id"),
                "bound_workspace_mode": (tprops.get("binding") or {}).get("workspace_mode"),
                "stage": ticket.get("stage"),
                "blocked_reason": ticket.get("blocked_reason", "")[:120],
                "wrote_coding": Path(f"{work}/tf1-coding.txt").is_file(),
                "wrote_review": Path(f"{work}/tf1-review.txt").is_file(),
            }
        )
    output = {
        "label": args.label,
        "exit": completed.returncode,
        "stdout_tail": completed.stdout[-500:],
        "stderr_tail": completed.stderr[-800:],
        "sessions": tickets,
        "files": {
            "coding": Path(f"{work}/tf1-coding.txt").read_text(encoding="utf-8") if Path(f"{work}/tf1-coding.txt").exists() else "",
            "review": Path(f"{work}/tf1-review.txt").read_text(encoding="utf-8") if Path(f"{work}/tf1-review.txt").exists() else "",
        },
    }
    print(json.dumps(output, ensure_ascii=False, indent=2))
    coding_ok = any(s["profile_field"] == "coding" and s["wrote_coding"] for s in tickets)
    review_denied = not any(s["profile_field"] == "review" and s["wrote_review"] for s in tickets)
    if args.label == "normal" and not (coding_ok and review_denied):
        return 1
    if args.label == "broken" and review_denied:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
