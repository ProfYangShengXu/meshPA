"""A31: the component → address map.

Five things are tested, in this order of importance:

1. the map covers every component named in the system review (§0);
2. every address that *claims* to be local actually resolves on this machine --
   and every address of the *other* host is `skipped`, never `missing`, so one
   map is green on Windows and on WSL;
3. the checker can tell "wrong address" (`missing`) from "service closed" (`down`)
   and from "belongs to the other host" (`skipped`) -- and `doctor` says so out
   loud, with a non-zero exit code only for a local `missing`;
4. the generated page cannot drift: it is compared with the map, line by line.
"""

from __future__ import annotations

import json
import re
import sys
import time
from pathlib import Path

import pytest

from xys_superagent.app import cli as cli_module
from xys_superagent.app import component_map as cm
from xys_superagent.app.cli import main as cli_main

ROOT = Path(__file__).resolve().parents[1]
MAP = ROOT / "data" / "component_map.toml"
PAGE = ROOT / "docs" / "A31-组件与地址映射.md"

#: ids that must stay in the map: removing one means the system lost a component
#: without anyone deciding to.  New components are added here deliberately.
REQUIRED = {
    "hermes.shell", "hermes.home", "hermes.channel.qq", "hermes.channel.feishu",
    "dsh.repo", "dsh.web", "contactor.bridge", "contactor.config", "contactor.db",
    "superagent.repo", "bb6.repo",
    "aio.gateway", "aio.catalog", "aio.objects",
    "pi.binary", "pi.mcp_config",
    "gpu.host", "vps.host",
}


def test_map_covers_every_known_component():
    ids = {item.id for item in cm.load(MAP)}
    assert REQUIRED <= ids, f"missing from the map: {sorted(REQUIRED - ids)}"


def test_local_addresses_really_resolve():
    report = cm.check(cm.load(MAP))
    missing = [row["id"] for row in report if row["status"] == "missing"]
    assert missing == [], f"地址写错了：{missing}"


def test_service_that_is_simply_off_is_down_not_missing():
    """dsh.web needs a manual start; closed is normal and must not read as an error.

    It is a Windows-side entry, so on WSL the honest reading is `skipped` -- and
    that is still not `missing`: the same map reads green on both machines.
    """

    row = {item["id"]: item for item in cm.check(cm.load(MAP))}["dsh.web"]
    assert row["status"] != "missing"
    if row["host"] == cm.current_host():
        assert row["status"] in {"ok", "down"}
    else:
        assert row["status"] == "skipped"
        assert row["detail"] == f"other host: {row['host']}"


def test_remote_entries_are_skipped_unless_asked():
    rows = {row["id"]: row for row in cm.check(cm.load(MAP))}
    assert rows["gpu.host"]["status"] in {"skipped", "unverified"}
    probed = {row["id"]: row for row in cm.check(cm.load(MAP), probe_remote=True)}
    assert probed["gpu.host"]["status"] in {"ok", "down", "unverified", "unknown"}


def test_host_defaults_to_windows_for_old_maps(tmp_path):
    """老表没有 `host` 字段：读出来必须是 `windows`，而且照样能探。"""

    legacy = tmp_path / "legacy.toml"
    legacy.write_text(
        '[[component]]\nid = "legacy"\nname = "旧地址"\nkind = "path"\n'
        f'address = "{_posix(tmp_path)}"\nverify = "exists"\nowner = "test"\n',
        encoding="utf-8",
    )
    component = cm.load(legacy)[0]
    assert component.host == cm.DEFAULT_HOST == "windows"
    assert component.as_dict()["host"] == "windows"

    row = cm.check(cm.load(legacy), host="windows")[0]
    assert (row["status"], row["host"]) == ("ok", "windows")
    # 同一条地址在 wsl 侧就是“别人的东西”：不探，也不算错
    assert cm.check(cm.load(legacy), host="wsl")[0]["status"] == "skipped"


def test_other_host_entries_are_skipped_not_missing(tmp_path):
    """跨主机的条目不是坏地址：`skipped` + detail，不进 `missing`、不动退出码。"""

    other = "wsl" if cm.current_host() == "windows" else "windows"
    kind, verify = ("wsl_path", "wsl_exists") if other == "wsl" else ("path", "exists")
    cross = tmp_path / "cross.toml"
    cross.write_text(
        f'[[component]]\nid = "other.side"\nname = "那边的东西"\nkind = "{kind}"\n'
        f'host = "{other}"\naddress = "/nope/definitely/not/here"\n'
        f'verify = "{verify}"\nowner = "test"\n\n'
        '[[component]]\nid = "here"\nname = "本机的东西"\nkind = "path"\n'
        f'host = "{cm.current_host()}"\n'
        f'address = "{_posix(tmp_path)}"\nverify = "exists"\nowner = "test"\n',
        encoding="utf-8",
    )

    report = {row["id"]: row for row in cm.check(cm.load(cross))}
    assert report["other.side"]["status"] == "skipped"
    assert report["other.side"]["detail"] == f"other host: {other}"
    assert report["here"]["status"] == "ok"
    assert [ident for ident, row in report.items() if row["status"] == "missing"] == []
    assert cm.doctor_section(path=cross)[0] == "OK"

    # 同一条地址当作“本机”的东西就必须真探：跨主机不是 missing 的借口
    flipped = cm.check(cm.load(cross), host=other)
    assert [row["id"] for row in flipped if row["status"] == "missing"] == ["other.side"]
    assert cm.doctor_section(path=cross)[0] == "OK", "doctor 不该在跨主机上变红"


def test_missing_address_is_reported_and_exit_code_is_1(tmp_path):
    bad = tmp_path / "map.toml"
    bad.write_text(
        '[[component]]\nid = "ghost"\nname = "不存在的路径"\nkind = "path"\n'
        f'host = "{cm.current_host()}"\n'
        'address = "C:\\\\nope\\\\nope"\nverify = "exists"\nowner = "test"\n',
        encoding="utf-8",
    )
    report = cm.check(cm.load(bad))
    assert report[0]["status"] == "missing"
    assert cm.main(["--map", str(bad), "--check"]) == 1


def test_duplicate_id_is_refused(tmp_path):
    bad = tmp_path / "dup.toml"
    row = (
        '[[component]]\nid = "same"\nname = "x"\nkind = "path"\n'
        'address = "{}"\nverify = "exists"\nowner = "t"\n'
    )
    bad.write_text(row.format("C:\\\\") + row.format("C:\\\\"), encoding="utf-8")
    with pytest.raises(cm.MapError) as exc:
        cm.load(bad)
    assert "duplicate id" in str(exc.value)


def test_unknown_kind_is_refused(tmp_path):
    bad = tmp_path / "kind.toml"
    bad.write_text(
        '[[component]]\nid = "x"\nname = "x"\nkind = "carrier-pigeon"\n'
        'address = "a"\nverify = "exists"\nowner = "t"\n',
        encoding="utf-8",
    )
    with pytest.raises(cm.MapError):
        cm.load(bad)


def test_rendered_page_is_generated_and_complete():
    components = cm.load(MAP)
    report = cm.check(components, probes={"exists": lambda a: ("ok", "stub")})
    page = cm.render_markdown(report, generated_at=1797220000)
    assert "不要手改" in page
    for item in components:
        assert f"`{item.id}`" in page
        assert f"| {item.host} |" in page, f"{item.id} 那一行没有主机列"
    assert "| id | 组件 | 主机 | 地址 | 探针 | 状态 | 归属 |" in page


def test_page_shows_a_host_column_and_covers_everything_on_both_sides():
    """一张表两个宿主：主机列必须写清“这条归谁”，且两边的页面都含全部条目。"""

    components = cm.load(MAP)
    stub = {name: (lambda address: ("ok", "stub")) for name in ("exists", "wsl_exists", "tcp", "which")}
    pages: dict[str, str] = {}
    for host in ("windows", "wsl"):
        report = cm.check(components, host=host, probes=stub)
        assert [row["id"] for row in report if row["status"] == "missing"] == []
        pages[host] = cm.render_markdown(report, generated_at=0, host=host)
        assert "| id | 组件 | 主机 | 地址 | 探针 | 状态 | 归属 |" in pages[host]
        for item in components:
            assert f"`{item.id}`" in pages[host], f"{item.id} 没出现在 {host} 那一份里"
            assert f"| `{item.id}` | {item.name} | {item.host} |" in pages[host]
    assert len(components) == 22, "A31 的条目数变了：新组件请在这里显式加一条"
    assert "| `dsh.repo` | dsh 执行体仓库 | wsl |" in pages["windows"]
    assert "| `hermes.shell` | Hermes 安装目录 | windows |" in pages["windows"]
    assert pages["windows"] != pages["wsl"], "两边看到的本机状态不该一样"


def test_markdown_is_in_sync_with_the_map():
    """The page is a build artefact: render it again and compare.

    One page is committed for two machines, so the *host-dependent* bits cannot
    be compared: the timestamp, which host the statuses came from, the status
    cells and the counts block.  (Windows calls `dsh.repo` skipped, WSL calls
    `hermes.shell` skipped -- comparing those across hosts would put the very
    cross-host redness back.)  Everything that belongs to the **map** -- ids,
    hosts, addresses, probes, owners, the rules -- is compared line by line, so
    an address edited without regenerating still fails here.
    """

    assert PAGE.exists(), "docs/A31 不存在：跑 python -m xys_superagent.app.component_map --write"
    expected = cm.render_markdown(cm.check(cm.load(MAP)), generated_at=0)
    stamp = "> 生成时间："
    assert stamp in expected, "渲染结果里应该有生成时间一行（本测试只忽略主机相关的几处）"

    host_dependent = re.compile(r"^(> 生成时间：|> 状态取自|(\w+=\d+)( \w+=\d+)*$)")

    def body(text: str) -> list[str]:
        out: list[str] = []
        for line in text.splitlines():
            if host_dependent.match(line):
                continue
            if line.startswith("| `"):
                # | id | 组件 | 主机 | 地址 | 探针 | 状态 | 归属 | -> 状态 是本机读数
                cells = line.split("|")
                cells[-3] = " 状态 "
                line = "|".join(cells)
            out.append(line)
        return out

    got, want = body(PAGE.read_text(encoding="utf-8")), body(expected)
    if got != want:
        drift = [
            f"  文档: {old}\n  生成: {new}"
            for old, new in zip(got, want)
            if old != new
        ][:5] or [
            f"  行数不同: 文档 {len(got)} vs 生成 {len(want)}"
        ]
        pytest.fail(
            "docs/A31 与 data/component_map.toml 不一致（改了表没重新生成？）：\n"
            + "\n".join(drift)
            + "\n跑：python -m xys_superagent.app.component_map --write"
        )


# ---------------------------------------------------------------------------
# doctor 的组件节：条数 / 状态计数 / 第一个 missing；有 missing 就非零退出
# ---------------------------------------------------------------------------


def _posix(path: Path | str) -> str:
    return str(path).replace("\\", "/")


def _doctor_config(tmp_path: Path) -> str:
    """A config whose only interesting outcome is the component section."""

    text = f'''
[app]
database = "{_posix(tmp_path / "doctor.db")}"
batch_size = 10

[policy]
allowed_people = ["alice"]
max_rounds = 3

[sources.local]
kind = "file"
path = "{_posix(ROOT / "examples" / "events.jsonl")}"
workspace = "demo"

[executor]
kind = "cli"
command = ["{_posix(sys.executable)}", "-c", "print('accepted')"]
'''
    config = tmp_path / "doctor.toml"
    config.write_text(text, encoding="utf-8")
    return str(config)


def _one_row_map(path: Path, ident: str, address: str) -> Path:
    """A one-row map that belongs to *this* host (so it is actually probed)."""

    path.write_text(
        f'[[component]]\nid = "{ident}"\nname = "{ident}"\nkind = "path"\n'
        f'host = "{cm.current_host()}"\n'
        f'address = "{address}"\nverify = "exists"\nowner = "test"\n',
        encoding="utf-8",
    )
    return path


def _section_line(output: str) -> str:
    return next((line for line in output.splitlines() if "组件地址" in line), "")


def test_doctor_prints_a_component_section(tmp_path, capsys):
    cli_main(["doctor", "--config", _doctor_config(tmp_path)])
    line = _section_line(capsys.readouterr().out)
    total = len(cm.load(MAP))
    assert line, "doctor 输出里没有「组件地址」这一节"
    assert line.split()[0] == "OK", line
    assert f"{total} 条" in line, line
    counts = {key: int(value) for key, value in re.findall(r"([a-z_]+)=(\d+)", line)}
    assert sum(counts.values()) == total, line
    assert counts.get("missing", 0) == 0, line
    assert "第一个 missing: 无" in line, line


def test_doctor_exit_code_is_nonzero_when_an_address_is_missing(
    tmp_path, capsys, monkeypatch
):
    """`missing` is the one status that means "the address is wrong".

    ``down`` (service closed) and ``unverified`` (declared) must stay green, or
    the section becomes noise nobody reads.  The layering check is stubbed out
    because it is a different doctor section with its own test.
    """

    monkeypatch.setattr(cli_module, "_run_script", lambda script, root: "clean")
    config = _doctor_config(tmp_path)

    monkeypatch.setattr(cm, "DEFAULT_PATH", _one_row_map(tmp_path / "ok.toml", "here", _posix(tmp_path)))
    assert cli_main(["doctor", "--config", config]) == 0
    good = _section_line(capsys.readouterr().out)
    assert good.split()[0] == "OK", good

    monkeypatch.setattr(
        cm, "DEFAULT_PATH", _one_row_map(tmp_path / "bad.toml", "ghost", "C:/nope/nope")
    )
    code = cli_main(["doctor", "--config", config])
    line = _section_line(capsys.readouterr().out)
    assert code == 1, line
    assert line.split()[0] == "FAIL", line
    assert "第一个 missing: ghost" in line, line


def test_a_probe_that_never_answers_cannot_hang_doctor():
    """A tcp probe is 1.5s and a wsl probe is 15s; the whole run gets a budget.

    192.0.2.1 is TEST-NET-1 (RFC 5737): nothing routes there, so the connect
    sits until the socket timeout on Windows *and* on WSL.  (10.255.255.1 does
    not work here: inside WSL it answers “down” in 10ms.)  With a budget the
    answer comes back as ``unknown`` ("not verified"), never as ``missing``
    and never as a hang.
    """

    component = cm.Component(
        id="void",
        name="连不上的地址",
        kind="url",
        address="http://192.0.2.1:9",
        verify="tcp",
        owner="test",
        host=cm.current_host(),
    )
    started = time.monotonic()
    report = cm.check([component], timeout=0.1)
    elapsed = time.monotonic() - started
    assert report[0]["status"] == "unknown", report[0]
    assert "budget" in report[0]["detail"]
    assert elapsed < 1.4, f"预算 0.1s 却等了 {elapsed:.2f}s（应该放弃探针）"

