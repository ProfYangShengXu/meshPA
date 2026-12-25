"""superagent 的 cli executor：只读地探一个 contactor 任务的状态，不执行工作。

ticket 的 summary 形如 ``watch:<taskId>``；本脚本把它翻译成一次 contactor 状态读取，
打印一行快照作为报告正文。退出码 0 = 探测成功（不表示任务成功）。
"""
import json
import os
import sqlite3
import sys

TASKS_DB = r"C:\Users\45140\AppData\Local\contactor\tasks.db"


def main() -> int:
    summary = os.environ.get("XYS_SUMMARY", "")
    task_id = summary.split(":", 1)[1].strip() if ":" in summary else ""
    if not task_id:
        print("probe: summary 里没有 taskId（期望 watch:<taskId>）")
        return 2

    uri = "file:" + TASKS_DB.replace("\\", "/") + "?mode=ro"
    try:
        con = sqlite3.connect(uri, uri=True, timeout=20)
    except Exception as exc:  # noqa: BLE001
        print(f"probe: 打不开 tasks.db: {exc}")
        return 3

    try:
        row = con.execute(
            "select state, agent, contextId, updatedAt, error from tasks where taskId = ?",
            (task_id,),
        ).fetchone()
        if row is None:
            print(f"probe: 找不到任务 {task_id}")
            return 4
        state, agent, ctx, updated, err = row
        msg = con.execute(
            "select role, parts from messages where taskId = ? order by ts desc limit 1",
            (task_id,),
        ).fetchone()
    finally:
        con.close()

    snippet = ""
    if msg:
        role, parts = msg
        try:
            text = " ".join(p.get("text", "") for p in json.loads(parts) if isinstance(p, dict))
        except Exception:  # noqa: BLE001
            text = ""
        snippet = f"{role}: {' '.join(text.split())[:200]}"

    errmsg = ""
    if err:
        try:
            errmsg = " error=" + str(json.loads(err).get("message", ""))[:120]
        except Exception:  # noqa: BLE001
            errmsg = " error=" + str(err)[:120]

    print(f"{task_id[:12]} state={state} agent={agent} ctx={ctx}{errmsg}")
    if snippet:
        print(snippet)
    # ★ 需要人看的三种状态 ⇒ 用非零退出码让票据进入“等人”阶段（notify 才会推）。
    #   working 仍然返回 0（健康态，不打扰）。
    if state in ("input-required", "completed", "failed", "canceled"):
        print(f"NEEDS_HUMAN: {state}")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
