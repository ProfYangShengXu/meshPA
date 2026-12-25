"""Loopback-only, read-only Superagent monitor."""
import argparse
import json
import sqlite3
import time
import tomllib
from collections import Counter
from contextlib import closing
from datetime import date, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

WEB = Path(__file__).resolve().parent
HOME = Path("C:/Users/45140")
DESK = HOME / "OneDrive/Desktop"
OPS = DESK / "项目/中台"
AIO = DESK / "code/All_in_one_mcp/data/capability_objects.toml"
DB = dict(ledger=WEB.parent/"prod/ledger.db", tasks=HOME/"AppData/Local/contactor/tasks.db",
          ops=OPS/"ops.db", evidence=OPS/"evidence/asset_index.db",
          sample=OPS/"metrics/evidence/sample_metrics.db")


def connect(name):
    c = sqlite3.connect(DB[name].as_uri()+"?mode=ro", uri=True, timeout=1)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA query_only=ON")
    return closing(c)


def rows(c, sql, args=()):
    return [dict(r) for r in c.execute(sql, args)]


def decode(s):
    try:
        return json.loads(s)
    except (TypeError, ValueError):
        return s


BASE = """SELECT t.payload FROM tickets t JOIN triggers g USING(source_id,external_id)
          WHERE t.source_id='inbox' AND g.actor='yang'"""


def ticket(c, tid):
    row = c.execute(BASE+" AND t.id=?", (tid,)).fetchone()
    if not row:
        raise LookupError
    return json.loads(row[0])


def profile(t, attempt):
    if not attempt or not attempt.get("observed_binding_id"):
        return "未绑定"
    return t.get("profile") or "已绑定 · 名称未知"


def graph(q):
    with connect("ledger") as c:
        tickets = [json.loads(r[0]) for r in c.execute(BASE)]
        attempts = {}
        for r in c.execute("SELECT payload FROM records WHERE kind='workflow_attempt' ORDER BY seq DESC LIMIT 5000"):
            a = json.loads(r[0])
            attempts.setdefault(a.get("ticket_id"), a)
    result = []
    for t in sorted(tickets, key=lambda x: x["created_at"], reverse=True):
        item = {k:t.get(k) for k in ("id","thread","agent","stage","created_at","workspace")}
        item["profile"] = profile(t, attempts.get(t["id"]))
        item["title"] = (t.get("work_summary") or "").strip()[:130]
        result.append(item)
    return dict(tickets=result, stages=Counter(t["stage"] for t in result),
                agents=Counter(t["agent"] for t in result), at=time.time())


def events(c, tid, before):
    data = rows(c, """SELECT seq,kind,at,payload FROM records
        WHERE seq<? AND kind NOT IN ('batch','pass')
        AND json_extract(payload,'$.ticket_id')=? ORDER BY seq DESC LIMIT 101""", (before, tid))
    for r in data:
        r["payload"] = decode(r["payload"])
    return dict(events=data[:100], more=len(data)>100)


def detail(q):
    tid = q["id"]
    with connect("ledger") as c:
        t = ticket(c, tid)
        timeline = events(c, tid, int(q.get("before", 2**63-1)))
        if "before" in q:
            return timeline
        attempts = [json.loads(r[0]) for r in c.execute("""SELECT payload FROM records
            WHERE kind='workflow_attempt' AND json_extract(payload,'$.ticket_id')=?
            ORDER BY seq DESC LIMIT 100""", (tid,))]
    with connect("tasks") as c:
        tasks = rows(c, """SELECT taskId,state,agent,error,createdAt,updatedAt,visitedAgents,
            delegationDepth,artifacts FROM tasks WHERE contextId=? ORDER BY createdAt""", (tid,))
        for task in tasks:
            for k in ("error","visitedAgents","artifacts"):
                task[k] = decode(task[k])
    return dict(ticket=t, attempts=attempts, tasks=tasks, **timeline)


def messages(q):
    tid = q["id"]
    with connect("ledger") as c:
        ticket(c, tid)
    with connect("tasks") as c:
        data = rows(c, """SELECT m.messageId,m.taskId,m.role,m.ts,m.parts FROM messages m
            JOIN tasks t ON t.taskId=m.taskId WHERE t.contextId=?
            AND (m.ts,m.messageId)<(?,?) ORDER BY m.ts DESC,m.messageId DESC LIMIT 51""",
            (tid, float(q.get("ts","inf")), q.get("cursor","")))
    for r in data:
        r["parts"] = decode(r["parts"])
    return dict(messages=data[:50][::-1], more=len(data)>50)


def profiles(q):
    return dict(profiles=tomllib.loads(AIO.read_text("utf-8-sig"))["profile"])


def operations(q):
    days = 30 if q.get("days")=="30" else 7
    today = date.today()
    trend = {str(today-timedelta(days=i)):{} for i in reversed(range(days))}
    latest = {}
    with connect("ops") as c:
        counts = {t:c.execute("SELECT count(*) FROM "+t).fetchone()[0] for t in
                  "session message tool_call dispatch delivery artifact cu_run tool_alias".split()}
        for table, field in [("session","started_at"),("message","ts"),("tool_call","ts")]:
            latest[table] = c.execute(f"SELECT max({field}) FROM {table}").fetchone()[0]
            for day, n in c.execute(f"""SELECT date({field},'unixepoch','localtime'),count(*)
                FROM {table} WHERE {field}>=unixepoch(?,'utc') GROUP BY 1""", (next(iter(trend)),)):
                if day in trend:
                    trend[day][table] = n
        states = {t:dict(c.execute("SELECT state,count(*) FROM "+t+" GROUP BY state"))
                  for t in ("dispatch","delivery")}
        artifacts = rows(c,"SELECT ticket_id,path,bytes,event_ts FROM artifact ORDER BY event_ts DESC LIMIT 20")
        runs = rows(c,"""SELECT cu_id,repo,exit_code,test_summary,started_at,ended_at
                         FROM cu_run ORDER BY started_at DESC LIMIT 20""")
    return dict(latest=latest, counts=counts, trend=trend, artifacts=artifacts, runs=runs, **states)


def evaluation(q):
    out = {}
    for key in ("evidence","sample"):
        try:
            with connect(key) as c:
                if key=="sample":
                    out["samples"] = rows(c,"SELECT day,definition_version,source,created_at FROM metric_snapshot LIMIT 10")
                else:
                    out.update(runs=rows(c,"SELECT * FROM run ORDER BY started_at DESC LIMIT 100"),
                               grades=rows(c,"SELECT * FROM grade ORDER BY created_at DESC LIMIT 100"),
                               assets=rows(c,"SELECT * FROM asset ORDER BY created_at DESC LIMIT 100"),
                               links=rows(c,"SELECT * FROM run_asset LIMIT 500"),
                               counts={t:c.execute("SELECT count(*) FROM "+t).fetchone()[0]
                                       for t in "asset run grade run_asset link external_ref".split()},
                               size=DB[key].stat().st_size)
        except (sqlite3.Error,OSError):
            out[key+"_error"] = DB[key].name+" 未接入"
    return out


API = dict(graph=graph, ticket=detail, messages=messages, profiles=profiles, ops=operations, evaluation=evaluation)
FILES = {"/":"index.html","/index.html":"index.html","/assets/app.js":"assets/app.js","/assets/style.css":"assets/style.css"}


class Handler(BaseHTTPRequestHandler):
    def send(self, status, data, mime="application/json"):
        if not isinstance(data, bytes):
            data = json.dumps(data, ensure_ascii=False, allow_nan=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", mime+"; charset=utf-8")
        self.send_header("Cache-Control","no-store")
        self.send_header("Content-Security-Policy","default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'")
        self.send_header("X-Content-Type-Options","nosniff")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        port = self.server.server_port
        if self.headers.get("Host") not in (f"127.0.0.1:{port}", f"localhost:{port}") or self.headers.get("Sec-Fetch-Site")=="cross-site":
            return self.send(403, {"error":"仅限本机"})
        u = urlsplit(self.path)
        try:
            if u.path in FILES:
                f = WEB/FILES[u.path]
                return self.send(200,f.read_bytes(),{".html":"text/html",".js":"text/javascript",".css":"text/css"}[f.suffix])
            if not u.path.startswith("/api/") or u.path[5:] not in API:
                raise LookupError
            self.send(200,API[u.path[5:]](dict(parse_qsl(u.query))))
        except LookupError:
            self.send(404,{"error":"路径或工单不存在"})
        except (ValueError,OverflowError):
            self.send(400,{"error":"参数或数据格式错误"})
        except (OSError,sqlite3.Error) as e:
            self.send(503,{"error":str(e)})


if __name__=="__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--port",type=int,default=8788)
    server = ThreadingHTTPServer(("127.0.0.1",parser.parse_args().port),Handler)
    print(f"http://127.0.0.1:{server.server_port}",flush=True)
    server.serve_forever()

