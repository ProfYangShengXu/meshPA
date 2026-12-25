"""A45: host metrics sampling, separate SQLite store and ``cli host``.

All host/GPU interactions are injected: no test requires a real GPU, real
PowerShell, or psutil.  The suite also pins the probe-skipping optimisation for
tickets already waiting for human review.
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
from types import SimpleNamespace

import pytest

from xys_superagent.adapters import host_stats
from xys_superagent.adapters.host_stats import (
    HostMetricsStore,
    aggregate_gpu_samples,
    load_host_samples,
    parse_gpu_samples,
    sample_host,
)
from xys_superagent.app.build import ConfigError, MetricsOptions, read_metrics
from xys_superagent.app.cli import main
from xys_superagent.app.loop import Loop
from xys_superagent.core.types import (
    REPORT_READY,
    Report,
    Stage,
)

from conftest import (
    FakeExecutor,
    ScriptedSource,
    make_app,
    make_event,
)


class Clock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = float(now)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += float(seconds)
        return self.now


class FakePopen:
    def __init__(self, stdout: str = "", *, returncode: int = 0, error=None) -> None:
        self.stdout = stdout
        self.stderr = ""
        self.returncode = returncode
        self.error = error
        self.killed = False
        self.commands: list[list[str]] = []

    def communicate(self, timeout=None):
        if self.error is not None:
            raise self.error
        return self.stdout, self.stderr

    def kill(self) -> None:
        self.killed = True


def _fake_psutil(percent: float = 12.34, mem_percent: float = 91.5):
    memory = SimpleNamespace(
        total=16 * 1024**3,
        used=int(14.4 * 1024**3),
        available=int(1.6 * 1024**3),
        percent=mem_percent,
    )
    calls: list[tuple] = []

    def cpu_percent(interval=None):
        calls.append(("cpu", interval))
        return percent

    return SimpleNamespace(
        virtual_memory=lambda: memory,
        cpu_percent=cpu_percent,
        process_iter=lambda attrs=None: [],
    )


# -- parsing and aggregation -------------------------------------------------


def test_a45_gpu_parser_and_top_instances_are_deterministic():
    text = "\n".join(
        [
            "pid_15232_luid_0x0_0x1_phys_0_eng_0_engtype_3d\t5.46",
            "pid_14700_luid_0x0_0x1_phys_0_eng_0_engtype_3d\t0.24",
            "pid_14700_luid_0x0_0x1_phys_0_eng_1_engtype_3d\t0.10",
            "pid_124392_luid_0x0_0x1_phys_0_eng_0_engtype_3d\t0.33",
            "bad line without value",
            "pid_1_luid_0x0_0x1_phys_0_eng_0_engtype_copy\tNaN",
            "pid_2_luid_0x0_0x1_phys_0_eng_0_engtype_copy\t-1.0",
        ]
    )
    rows = parse_gpu_samples(text)
    assert rows == [
        ("pid_15232_luid_0x0_0x1_phys_0_eng_0_engtype_3d", 5.46),
        ("pid_14700_luid_0x0_0x1_phys_0_eng_0_engtype_3d", 0.24),
        ("pid_14700_luid_0x0_0x1_phys_0_eng_1_engtype_3d", 0.10),
        ("pid_124392_luid_0x0_0x1_phys_0_eng_0_engtype_3d", 0.33),
        ("pid_2_luid_0x0_0x1_phys_0_eng_0_engtype_copy", 0.0),
    ]
    # Same pid+engtype is summed for the total (0.34 for 14700), while the top
    # instance list uses raw instance names.
    total, top = aggregate_gpu_samples(rows)
    assert total == 6.13
    assert [item["instance"].split("_")[1] for item in top] == [
        "15232",
        "124392",
        "14700",
    ]
    assert top[0]["pct"] == 5.46
    assert len(top) <= 3


def test_a45_sample_host_parses_cpu_mem_gpu_and_procs():
    ps = _fake_psutil()
    popen = FakePopen(
        "pid_10_luid_0x0_0x1_phys_0_eng_0_engtype_3d\t7.5\n"
        "pid_11_luid_0x0_0x1_phys_0_eng_0_engtype_3d\t2.5\n"
    )
    calls = []

    def fake_popen(command, **kwargs):
        calls.append((command, kwargs))
        return popen

    sample = sample_host(
        gpu=True,
        psutil_module=ps,
        popen=fake_popen,
        platform_name="Windows",
        timeout_s=5.0,
        now=1234.5,
        include_procs=False,
    )
    assert sample is not None
    assert sample["ts"] == 1234.5
    assert sample["cpu_pct"] == 12.34
    assert sample["mem_pct"] == 91.5
    assert sample["mem_total_mb"] == 16384.0
    assert sample["mem_used_mb"] == pytest.approx(14745.6, abs=0.1)
    assert sample["gpu_pct"] == 10.0
    assert sample["gpu_engine_top"][0]["pct"] == 7.5
    assert sample["procs"] == {}
    assert calls and calls[0][0][0] == "powershell.exe"
    assert "GPU Engine(*)" in calls[0][0][-1]
    assert calls[0][1]["text"] is True


def test_a45_sample_host_gpu_disabled_timeout_and_missing_psutil():
    ps = _fake_psutil()

    def fail_popen(*args, **kwargs):  # pragma: no cover - asserted not called
        raise AssertionError("popen must not be called when gpu=False")

    disabled = sample_host(
        gpu=False,
        psutil_module=ps,
        popen=fail_popen,
        platform_name="Windows",
        include_procs=False,
    )
    assert disabled is not None
    assert disabled["gpu_pct"] is None
    assert disabled["gpu_engine_top"] == []

    timed_out = FakePopen(error=subprocess.TimeoutExpired(["powershell.exe"], 0.01))
    slow = sample_host(
        gpu=True,
        psutil_module=ps,
        popen=lambda *a, **k: timed_out,
        platform_name="Windows",
        timeout_s=0.01,
        include_procs=False,
    )
    assert slow is not None
    assert slow["gpu_pct"] is None
    assert slow["gpu_engine_top"] == []
    assert timed_out.killed is True

    assert sample_host(psutil_module=None, gpu=False) is None


def test_a45_sample_host_collects_tracked_processes():
    ps = _fake_psutil()

    class FakeProc:
        def __init__(self, pid, name, cmdline, rss):
            self.info = {"pid": pid, "name": name, "cmdline": cmdline}
            self._rss = rss

        def memory_info(self):
            return SimpleNamespace(rss=self._rss)

        def cmdline(self):
            return list(self.info.get("cmdline") or [])

        def cpu_percent(self, interval=None):
            return 1.5

    procs = [
        FakeProc(146804, "python.exe", ["python", "-m", "contactor.cli", "serve"], 65 * 1024**2),
        FakeProc(111976, "vmmemWSL", [], 793 * 1024**2),
        FakeProc(999, "unrelated.exe", ["not-in-the-list"], 1 * 1024**2),
    ]
    ps.process_iter = lambda attrs=None: procs
    sample = sample_host(
        gpu=False, psutil_module=ps, platform_name="Windows", include_procs=True
    )
    assert sample is not None
    assert set(sample["procs"]) == {"contactor", "vmmemWSL"}
    assert sample["procs"]["contactor"]["pid"] == 146804
    assert sample["procs"]["vmmemWSL"]["rss_mb"] == 793.0


# -- separate store, retention and read-only loading -------------------------


def _sample(ts: float, mem: float = 93.1) -> dict:
    return {
        "ts": ts,
        "cpu_pct": 15.0,
        "mem_pct": mem,
        "mem_used_mb": 14599.0,
        "mem_total_mb": 15688.0,
        "gpu_pct": 5.5,
        "gpu_engine_top": [{"instance": "pid_1_eng_0_engtype_3d", "pct": 5.5}],
        "procs": {"contactor": {"pid": 146804, "rss_mb": 65.0, "cpu_pct": 1.0}},
    }


def test_a45_store_schema_roundtrip_and_retention(tmp_path):
    db = tmp_path / "host_metrics.db"
    now = 10 * 86400.0
    with HostMetricsStore(db, retention_days=7.0, clock=lambda: now) as store:
        # 8 days old relative to now: inserted then pruned by the same write.
        assert store.record(_sample(now - 8 * 86400.0, mem=99.0), now=now) is True
        assert store.recent() == []
        # Exactly on the 7-day cutoff is kept (delete is strictly ts < now-7d).
        boundary = _sample(now - 7 * 86400.0, mem=91.0)
        recent = _sample(now - 100.0, mem=93.1)
        assert store.record(boundary, now=now) is True
        assert store.record(recent, now=now) is True
        rows = store.recent(limit=10)
    assert [row["ts"] for row in rows] == [boundary["ts"], recent["ts"]]
    assert rows[-1]["gpu_engine_top"] == recent["gpu_engine_top"]
    assert rows[-1]["procs"] == recent["procs"]
    assert rows[-1]["mem_pct"] == 93.1

    connection = sqlite3.connect(db)
    try:
        columns = [row[1] for row in connection.execute("PRAGMA table_info(host_sample)")]
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
    finally:
        connection.close()
    assert columns == [
        "ts",
        "cpu_pct",
        "mem_pct",
        "mem_used_mb",
        "mem_total_mb",
        "gpu_pct",
        "gpu_top",
        "procs",
    ]
    assert "host_sample" in tables
    assert "records" not in tables, "host metrics must not touch the ledger schema"


def test_a45_load_host_samples_is_read_only_and_missing_is_empty(tmp_path):
    assert load_host_samples(tmp_path / "absent.db") == []
    db = tmp_path / "host_metrics.db"
    with HostMetricsStore(db) as store:
        store.record(_sample(100.0), now=200.0)
        store.record(_sample(200.0), now=300.0)
    before = db.read_bytes()
    rows = load_host_samples(db, limit=1)
    assert len(rows) == 1
    assert rows[0]["ts"] == 200.0
    assert db.read_bytes() == before


# -- config, CLI and loop integration ---------------------------------------


def test_a45_read_metrics_defaults_and_validation():
    defaults = read_metrics({})
    assert defaults.gpu is True
    assert defaults.db == "prod/host_metrics.db"
    assert defaults.sample_interval_s == 30.0
    assert defaults.retention_days == 7.0
    configured = read_metrics(
        {"metrics": {"gpu": False, "db": "tmp/m.db", "sample_interval_s": 5}}
    )
    assert configured.gpu is False
    assert configured.db == "tmp/m.db"
    assert configured.sample_interval_s == 5.0
    with pytest.raises(ConfigError):
        read_metrics({"metrics": {"gpu": "yes"}})
    with pytest.raises(ConfigError):
        read_metrics({"metrics": {"sample_interval_s": 0}})


def test_a45_cli_host_json_and_text_structure(tmp_path, capsys, monkeypatch):
    db = tmp_path / "host_metrics.db"
    with HostMetricsStore(db) as store:
        store.record(_sample(1000.0, mem=91.0), now=2000.0)
        store.record(_sample(2000.0, mem=92.0), now=3000.0)
    config = tmp_path / "config.toml"
    config.write_text(
        f'[metrics]\ndb = "{db.as_posix()}"\ngpu = false\n', encoding="utf-8"
    )

    assert main(["host", "--config", str(config), "--limit", "2", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert isinstance(payload, list)
    assert [row["ts"] for row in payload] == [1000.0, 2000.0]
    assert set(payload[0]) == {
        "ts",
        "cpu_pct",
        "mem_pct",
        "mem_used_mb",
        "mem_total_mb",
        "gpu_pct",
        "gpu_engine_top",
        "procs",
    }

    monkeypatch.setattr(
        host_stats,
        "sample_host",
        lambda *, gpu=True: {
            "ts": 3000.0,
            "cpu_pct": 20.0,
            "mem_pct": 93.5,
            "mem_used_mb": 14668.0,
            "mem_total_mb": 15688.0,
            "gpu_pct": 50.0,
            "gpu_engine_top": [],
            "procs": {},
        },
    )
    assert main(["host", "--config", str(config), "--limit", "1"]) == 0
    out = capsys.readouterr().out.strip().splitlines()
    assert len(out) == 2
    assert "cpu=15.0%" in out[0] and "mem=92.0%" in out[0]
    assert "cpu=20.0%" in out[-1] and "mem=93.5%" in out[-1]
    assert "gpu=50.0%" in out[-1]
    assert out[-1].startswith("当前 ")


class CountingExecutor(FakeExecutor):
    def __init__(self, reports=None) -> None:
        super().__init__(reports)
        self.probes = 0

    def deliver(self, assignment, message):
        if message.intent == "probe":
            self.probes += 1
        return super().deliver(assignment, message)


def test_a45_loop_sampling_is_throttled_and_errors_never_break_pass(
    store, tmp_path, monkeypatch
):
    clock = Clock(1000.0)
    db = tmp_path / "host.db"
    source = ScriptedSource([make_event("e1")])
    app = make_app(store, {"s": source}, FakeExecutor(), clock=clock)
    app.metrics = MetricsOptions(
        db=str(db), gpu=False, sample_interval_s=30.0, enabled=True
    )
    calls = []

    def fake_sample(*, gpu=True):
        calls.append((clock.now, gpu))
        return _sample(clock.now)

    monkeypatch.setattr(host_stats, "sample_host", fake_sample)
    loop = Loop(app)
    loop.pass_once()
    loop.pass_once()
    assert len(calls) == 1, "second pass within 30s is throttled"
    assert len(load_host_samples(db)) == 1

    clock.advance(31.0)
    loop.pass_once()
    assert len(calls) == 2
    assert len(load_host_samples(db)) == 2

    # Exceptions from the sampler/storage are swallowed and never fail a pass.
    monkeypatch.setattr(
        host_stats, "sample_host", lambda *, gpu=True: (_ for _ in ()).throw(RuntimeError("boom"))
    )
    clock.advance(31.0)
    source2 = ScriptedSource(
        [make_event("e2", source_id="file2", thread="thread-2")]
    )
    app.sources = {"s": source2}
    app.source_ids = {"s": source2.source_id}
    stats = loop.pass_once()
    assert stats.tickets_created == 1


def test_a45_host_pressure_is_edge_triggered_and_resets_on_fall(
    store, tmp_path, monkeypatch
):
    clock = Clock(1000.0)
    db = tmp_path / "host.db"
    app = make_app(
        store, {"s": ScriptedSource([])}, FakeExecutor(), clock=clock
    )
    app.metrics = MetricsOptions(
        db=str(db), gpu=False, sample_interval_s=30.0, enabled=True
    )
    state = {"mem": 95.0}

    def fake_sample(*, gpu=True):
        return _sample(clock.now, mem=state["mem"])

    monkeypatch.setattr(host_stats, "sample_host", fake_sample)
    loop = Loop(app)

    loop.pass_once()
    assert [r for r in store.since(None) if r.kind == "host_pressure"] == []
    clock.advance(30.0)
    loop.pass_once()
    pressures = [r for r in store.since(None) if r.kind == "host_pressure"]
    assert len(pressures) == 1
    assert pressures[0].key == "host_pressure:mem_pct:1000000"
    assert pressures[0].payload["metric"] == "mem_pct"
    assert pressures[0].payload["threshold"] == 90.0

    # Still high: no duplicate record in the same episode.
    clock.advance(30.0)
    loop.pass_once()
    assert len([r for r in store.since(None) if r.kind == "host_pressure"]) == 1

    # Fall below threshold resets the active edge.
    state["mem"] = 80.0
    clock.advance(30.0)
    loop.pass_once()
    state["mem"] = 95.0
    clock.advance(30.0)
    loop.pass_once()
    assert len([r for r in store.since(None) if r.kind == "host_pressure"]) == 1
    clock.advance(30.0)
    loop.pass_once()
    pressures = [r for r in store.since(None) if r.kind == "host_pressure"]
    assert len(pressures) == 2
    assert pressures[1].key == "host_pressure:mem_pct:1120000"


def test_a45_loop_skips_probes_for_ready_tickets_waiting_review(store):
    clock = Clock(1000.0)
    executor = CountingExecutor()
    loop = Loop(
        make_app(
            store,
            {"s": ScriptedSource([make_event("e1")])},
            executor,
            clock=clock,
        )
    )
    loop.pass_once()
    ticket = next(iter(loop.tickets.values()))
    assert ticket.assignment == "A1"
    assert executor.probes == 1

    executor.reports["A1"] = [Report(status=REPORT_READY, summary="done", at=clock.now)]
    clock.advance(1.0)
    loop.pass_once()
    assert ticket.stage is Stage.WAITING_REVIEW
    probes_at_review = executor.probes
    assert probes_at_review == 2

    clock.advance(1.0)
    loop.pass_once()
    assert executor.probes == probes_at_review, "waiting_review ticket is not probed again"


def test_a45_ready_with_background_still_probes(store):
    clock = Clock(1000.0)
    executor = CountingExecutor(
        {"A1": [Report(status=REPORT_READY, summary="building", background_running=True)]}
    )
    loop = Loop(
        make_app(
            store,
            {"s": ScriptedSource([make_event("e1")])},
            executor,
            clock=clock,
        )
    )
    loop.pass_once()
    ticket = next(iter(loop.tickets.values()))
    assert ticket.stage is Stage.WAITING_REVIEW
    probes_after_first = executor.probes
    clock.advance(1.0)
    loop.pass_once()
    assert executor.probes == probes_after_first + 1, (
        "background work after ready must remain observable"
    )
