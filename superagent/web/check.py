"""With no arguments, start and stop a private test instance."""
import argparse
import json
import subprocess
import sys
from pathlib import Path
from time import perf_counter
from urllib.request import urlopen
from urllib.parse import quote


def check(port):
    def get(path, *keys):
        start = perf_counter()
        with urlopen(f"http://127.0.0.1:{port}/api/"+path, timeout=10) as r:
            assert r.status == 200
            data = json.load(r)
        assert all(k in data for k in keys), path
        print(path, "200", round(1000*(perf_counter()-start)), "ms")
        return data

    graph = get("graph","tickets","agents","stages")
    assert len(graph["tickets"]) == sum(graph["stages"].values()) > 0
    for t in graph["tickets"]:
        suffix = "?id="+quote(t["id"])
        m = get("messages"+suffix,"messages","more")
        if m["messages"]:
            break
    assert 0 < len(m["messages"]) <= 50
    assert [x["ts"] for x in m["messages"]] == sorted(x["ts"] for x in m["messages"])
    d = get("ticket"+suffix,"ticket","events","tasks","attempts")
    assert d["ticket"]["id"] == t["id"] and d["tasks"]
    assert all(e["kind"] not in ("batch","pass") for e in d["events"])
    assert get("profiles","profiles")["profiles"]
    for days in (7,30):
        o = get(f"ops?days={days}","counts","trend","delivery","dispatch","artifacts","runs")
        assert len(o["trend"]) == days and sum(o["delivery"].values()) == o["counts"]["delivery"]
    e = get("evaluation","runs","grades","assets","counts")
    assert "samples" in e or "sample_error" in e
    print("PASS",len(graph["tickets"]),"tickets")


if __name__=="__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--port",type=int)
    port = parser.parse_args().port
    if port:
        check(port)
    else:
        with subprocess.Popen([sys.executable,"-B",str(Path(__file__).with_name("serve.py")),"--port","0"],
                              stdout=subprocess.PIPE,text=True) as proc:
            try:
                check(int(proc.stdout.readline().strip().split(":")[-1]))
            finally:
                proc.terminate()

