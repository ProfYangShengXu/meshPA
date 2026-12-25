"""监控循环（可推送版）。

每 90 秒读一次被盯任务的状态：
  · 状态变了 → 追加一条 superagent 事件（进台账）+ 直接推一条 QQ（可见）
  · 每 60 分钟 → 推一条心跳（证明监控还活着）
superagent 仍负责记账与建票；推送走 hermes send，因为只读探针不会进"等人"阶段，
它内置的 notify 在这个场景永远不会触发。

只读被测任务，不重跑任何工作。
"""
import json
import os
import sqlite3
import subprocess
import sys
import time

ROOT = r"D:\code\xys-superagent-prototype"
CFG = "track/config.toml"
TASKS_DB = r"C:\Users\45140\AppData\Local\contactor\tasks.db"
EVENTS = os.path.join(ROOT, "track", "events.jsonl")
STATE = os.path.join(ROOT, "track", "last_state.json")
LOG = os.path.join(ROOT, "track", "loop.log")
TARGET = "qqbot"

WATCH = {
    "39531bad699c4791": ("dsh E2E 跑测录屏 v3", "ece3200"),
    "a925236bdd0a4109": ("designer Sculta 3D 转像素资产", "ece3200-art"),
}
# 动态发现：这两个 agent 上任何非终态任务也一起盯，任务 id 换了不用改代码
DISCOVER_AGENTS = ("dsh", "dsh2", "dsh-glm", "dsh-glm-v1", "designer")
LIVE_STATES = ("submitted", "working", "input-required")
HEARTBEAT_S = 60 * 60


def log(msg: str) -> None:
    line = f"[{time.strftime('%m-%d %H:%M:%S')}] {msg}"
    print(line, flush=True)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def push(text: str) -> None:
    try:
        p = subprocess.run(["hermes", "send", "-t", TARGET, text],
                           capture_output=True, timeout=60)
        out = ((p.stdout or b"") + (p.stderr or b"")).decode("utf-8", "replace").strip()
        log(f"push rc={p.returncode} {out[:120]}")
    except Exception as exc:  # noqa: BLE001
        log(f"push ERR {exc}")


def states() -> dict[str, str]:
    out = {}
    try:
        con = sqlite3.connect(f"file:{TASKS_DB}?mode=ro", uri=True, timeout=15)
        for tid in list(WATCH):
            row = con.execute("SELECT state FROM tasks WHERE taskId=?", (tid,)).fetchone()
            out[tid] = row[0] if row else "missing"
        # 动态发现：dsh / designer 上还在跑的任务也一起盯
        q = ("SELECT taskId, agent, state FROM tasks "
             "WHERE agent IN (%s) AND state IN (%s) ORDER BY updatedAt DESC LIMIT 12"
             % (",".join("?" * len(DISCOVER_AGENTS)), ",".join("?" * len(LIVE_STATES))))
        for tid, agent, st in con.execute(q, (*DISCOVER_AGENTS, *LIVE_STATES)):
            if tid not in out:
                out[tid] = st
                WATCH.setdefault(tid, (f"{agent} 任务 {tid[:8]}", agent))
        con.close()
    except Exception as exc:  # noqa: BLE001
        log(f"db ERR {exc}")
    return out


def append_event(tid: str, state: str, name: str, workspace: str) -> None:
    ev = {
        "external_id": f"watch-{tid}-{state}-{int(time.time())}",
        "actor": "yang", "actor_kind": "person",
        "text": f"{name} 状态变成 {state}（taskId {tid}）。只读。",
        "summary": f"watch:{tid}",
        "workspace": workspace, "scope_paths": ["."], "mentions_agent": True,
        "thread": f"thread-{tid[:8]}", "created_at": int(time.time()),
    }
    with open(EVENTS, "a", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(ev, ensure_ascii=False) + "\n")
    log(f"event += {name} -> {state}")


def superagent_pass() -> None:
    try:
        p = subprocess.run(
            [sys.executable, "-m", "xys_superagent.app.cli", "run", "--config", CFG, "--max-passes", "1"],
            cwd=ROOT, capture_output=True, timeout=180,
        )
        msg = ((p.stdout or b"") + (p.stderr or b"")).decode("utf-8", "replace").strip()
        if msg:
            log(f"sa: {msg[:160]}")
    except Exception as exc:  # noqa: BLE001
        log(f"sa ERR {exc}")


def main():
    prev = {}
    try:
        prev = json.load(open(STATE, encoding="utf-8"))
    except Exception:  # noqa: BLE001
        pass
    # 首次运行：把当前状态当作基线，不推"从无到有"
    if not prev:
        prev = states()
        json.dump(prev, open(STATE, "w", encoding="utf-8"), ensure_ascii=False)
        log("baseline seeded")
    log("loop start; watch=" + ",".join(WATCH))
    start = time.time()
    last_beat = time.time()
    while True:
        cur = states()
        for tid, st in cur.items():
            if prev.get(tid) != st:
                name, ws = WATCH[tid]
                append_event(tid, st, name, ws)
                push(f"[监控] {name}：{prev.get(tid, '?')} → {st}\n" 
                     f"任务 {tid}\n时间 {time.strftime('%m-%d %H:%M')}")
        if cur != prev:
            json.dump(cur, open(STATE, "w", encoding="utf-8"), ensure_ascii=False)
            prev = cur
        log(f"tick {cur}")
        superagent_pass()
        if time.time() - last_beat > HEARTBEAT_S:
            mins = int((time.time() - start) // 60)
            push(f"[监控心跳] {mins} 分钟，当前：" +
                 "，".join(f"{WATCH[k][0]}={v}" for k, v in cur.items()))
            last_beat = time.time()
        if time.time() - start > 12 * 3600:
            log("12h cap")
            return 0
        time.sleep(90)


if __name__ == "__main__":
    sys.exit(main())
