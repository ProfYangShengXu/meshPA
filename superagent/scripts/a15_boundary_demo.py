"""A15 · 读一次执行记录里的边界标记（strong / degraded=path_guard）。

用法:
    python scripts/a15_boundary_demo.py

输出四段：strong 下越界写失败、strong 记录、path_guard 下越界写失败、
path_guard 下白名单内写成功。没有任何平台假设：Windows 上 strong 那段会
自动跳过（没有 bwrap），只打印 path_guard 两段。
"""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from xys_superagent.adapters.exec_cli import CliExecutor  # noqa: E402
from xys_superagent.adapters.exec_sandbox import BwrapSandbox  # noqa: E402
from xys_superagent.core.ticket import Mandate  # noqa: E402
from xys_superagent.core.types import Message, WorkRef  # noqa: E402


def run_case(workspace: Path, code: str, sandbox: BwrapSandbox) -> tuple[str, str, dict]:
    executor = CliExecutor(
        [sys.executable, "-c", code],
        cwd=str(workspace),
        sandbox=sandbox,
        env={"LC_ALL": "C"},
    )
    try:
        handle = executor.hand_off(
            Mandate(scope_paths=(".",)),
            WorkRef(workspace="demo", scope_paths=(".",), summary="a15-demo"),
        )
        deadline = time.time() + 30
        while time.time() < deadline:
            delivery = executor.deliver(handle, Message(intent="probe"))
            if delivery.report is not None and delivery.report.status != "progress":
                break
            time.sleep(0.02)
        assert delivery.report is not None
        report = delivery.report
        return report.status, report.summary, dict(report.boundary or {})
    finally:
        executor.close()


def main() -> int:
    root = Path(tempfile.mkdtemp(prefix="a15-demo-"))
    workspace = root / "ws"
    outside = root / "outside"
    workspace.mkdir()
    outside.mkdir()
    evil = outside / "evil.txt"

    outside_code = f"from pathlib import Path; Path({str(evil)!r}).write_text('pwned')"
    inside_code = (
        "from pathlib import Path; "
        "Path('ok.txt').write_text('ok'); print('ok')"
    )

    if shutil.which("bwrap"):
        status, summary, boundary = run_case(
            workspace, outside_code, BwrapSandbox(writable=(str(workspace),))
        )
        print("=== strong (bwrap) | outside write ===")
        print("status:", status, "| exists:", evil.exists())
        print("summary tail:", summary.splitlines()[-1][:160])
        print("boundary:", json.dumps(boundary, ensure_ascii=False))

    degraded = BwrapSandbox(
        writable=(str(workspace),), engine="definitely-not-bwrap-xyz"
    )
    status, summary, boundary = run_case(workspace, outside_code, degraded)
    print("=== degraded=path_guard | outside write ===")
    print("status:", status, "| exists:", evil.exists())
    print("summary tail:", summary.splitlines()[-1][:160])
    print("boundary:", json.dumps(boundary, ensure_ascii=False))

    status, summary, boundary = run_case(workspace, inside_code, degraded)
    print("=== degraded=path_guard | inside write ===")
    print("status:", status, "| ok.txt:", (workspace / "ok.txt").read_text())
    print("summary:", summary.replace("\n", " | ")[:160])
    print("boundary:", json.dumps(boundary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
