"""A29：热池（binding 可见集）+ 身份通道（层 3）的验收。

热池 = 某个 binding 的可见集，只在会话内存在，不落库；冷池仍是目录形态。

全部用临时对象表 + 临时 catalog + 假适配器跑，不读真实 catalog、不写 data/、
不碰 ingest/。T1–T6 与 MCP 层的真实 stdio 端到端都在这个文件里。
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

import pytest

from adapters.registry import AdapterRegistry
from app.main import PROFILE_ENV, Gateway, build_gateway
from core.binding import BINDING_NOT_CALLABLE, BINDING_PROFILE_STALE
from core.errors import INVALID_ARGS, NOT_AUTHORIZED
from core.models import Candidate, Entry, ExecutionResult, SearchResult
from ingest.capability_objects import load_object_table

ROOT = Path(__file__).resolve().parent.parent
DESC = "读取仓库里的一个文本文件并返回正文"

CAP_READ = "repo.read-file"
CAP_CSV = "repo.write-csv"
CAP_SHELL = "repo.run-shell"
ID_READ = "tool:file.read"
ID_CSV = "tool:csv.write"
ID_SHELL = "tool:shell.run"
ALL_IDS = sorted([ID_READ, ID_CSV, ID_SHELL])

_CAPABILITIES = """
[[capability]]
id = "repo.read-file"
name = "read a repo file"
when = "{desc}"
inputs = ["path"]
outputs = ["text"]
provider = "tool:file.read"
cost = "low"
evidence = "text matches path"
kind = "tool"
side_effect = "read"
deps = []
version_summary = "rev1"

[[capability]]
id = "repo.write-csv"
name = "write a csv"
when = "{desc}"
inputs = ["path", "rows"]
outputs = ["path"]
provider = "tool:csv.write"
cost = "low"
evidence = "file exists"
kind = "tool"
side_effect = "write"
deps = []
version_summary = "rev1"

[[capability]]
id = "repo.run-shell"
name = "run a shell command"
when = "{desc}"
inputs = ["cmd"]
outputs = ["stdout"]
provider = "tool:shell.run"
cost = "medium"
evidence = "exit code plus stdout"
kind = "tool"
side_effect = "write"
deps = []
version_summary = "rev1"
"""

_OBJECTS = """
[policy]
minimal_default = ["repo.read-file"]

[[provider]]
provider_id = "tool:file.read"
capability_id = "repo.read-file"
adapter = "cli"
host = "local"
contract_version = "1.0"
data_scope = "local-only"
health = "unknown"
valid_until = 0.0

[[provider]]
provider_id = "tool:csv.write"
capability_id = "repo.write-csv"
adapter = "cli"
host = "local"
contract_version = "1.0"
data_scope = "local-only"
health = "unknown"
valid_until = 0.0

[[provider]]
provider_id = "tool:shell.run"
capability_id = "repo.run-shell"
adapter = "cli"
host = "local"
contract_version = "1.0"
data_scope = "local-only"
health = "unknown"
valid_until = 0.0

[[profile]]
profile_id = "coding"
revision = 2
base_capabilities = ["repo.read-file", "repo.write-csv", "repo.run-shell"]
callable_capabilities = ["repo.read-file", "repo.write-csv", "repo.run-shell"]
discovery_collections = []
provider_policy = "any"
default_budget_micros = 5000
workspace_mode = "read-write"
model_policy = "code-default"
instructions_ref = "code.md"

[[profile]]
profile_id = "review"
revision = 1
base_capabilities = ["repo.read-file", "repo.write-csv", "repo.run-shell"]
callable_capabilities = ["repo.read-file"]
discovery_collections = []
provider_policy = "local-only"
default_budget_micros = 1000
workspace_mode = "read-only"
model_policy = "review-default"
instructions_ref = "review.md"
"""


def _entry(ident: str, *, side_effect: str = "read") -> Entry:
    """可被真实 cli 适配器执行的条目：论证 call 链路没被 list 影响。"""

    return Entry(
        id=ident,
        kind="tool",
        name=ident.split(":", 1)[1],
        group="repo",
        use_when=DESC,
        availability="ready",
        sig=[],
        exec_ref={
            "adapter": "cli",
            "command": "{python}",
            "extra_args": ["-c", "import sys;sys.stdout.write('ran " + ident + "')"],
            "arg_map": [],
            "side_effect": side_effect,
            "provider": "local",
            "cost_micros": 7,
        },
    )


def _entries() -> list[Entry]:
    return [
        _entry(ID_READ),
        _entry(ID_CSV, side_effect="write"),
        _entry(ID_SHELL, side_effect="write"),
    ]


def _project(tmp_path: Path) -> dict[str, Path]:
    """临时能力表 + 对象表 + catalog：形状与 data/ 里的一致，但不读真实文件。"""

    paths = {
        "capabilities": tmp_path / "capabilities.toml",
        "objects": tmp_path / "capability_objects.toml",
        "catalog": tmp_path / "catalog.jsonl",
    }
    paths["capabilities"].write_text(_CAPABILITIES.format(desc=DESC), encoding="utf-8")
    paths["objects"].write_text(_OBJECTS, encoding="utf-8")
    paths["catalog"].write_text(
        "\n".join(json.dumps(entry.to_dict(), ensure_ascii=False) for entry in _entries()) + "\n",
        encoding="utf-8",
    )
    return paths


def _build(paths: dict[str, Path]) -> Gateway:
    return build_gateway(
        catalog_path=paths["catalog"],
        gaps_path=paths["catalog"].parent / "gaps.db",
        availability_path=None,
        skills_dir=None,
        encoder_mode="hashing",
        capability_objects_path=paths["objects"],
        capabilities_path=paths["capabilities"],
    )


class _StubCatalog:
    def __init__(self, entries: list[Entry]) -> None:
        self._entries = list(entries)
        self._by_id = {e.id: e for e in self._entries}

    def entries(self) -> list[Entry]:
        return list(self._entries)

    def get(self, name_or_id: str) -> Entry | None:
        entry = self._by_id.get(name_or_id)
        if entry is not None and entry.status == "promoted":
            return entry
        for candidate in self._entries:
            if candidate.name == name_or_id and candidate.status == "promoted":
                return candidate
        return None


class _StubIndex:
    def __init__(self, entries: list[Entry]) -> None:
        self.entries = list(entries)

    def search(self, descriptions, k: int = 3, query_id: str = "") -> SearchResult:
        candidates = [
            Candidate(id=e.id, kind=e.kind, name=e.name, use_when=e.use_when, group=e.group)
            for e in self.entries
        ]
        return SearchResult("ok", candidates, "", query_id=query_id)

    def nearest(self, text: str, k: int = 3) -> list[Entry]:
        return self.entries[:k]


class _NullLedger:
    def record(self, *args, **kwargs) -> None:
        pass

    def record_event(self, *args, **kwargs) -> None:
        pass


class _IdAdapter:
    def invoke(self, entry: Entry, arguments: dict, file_path: str | None = None) -> ExecutionResult:
        return ExecutionResult(True, output=f"ran {entry.id}")


def _stub_gateway(entries: list[Entry], directory=None) -> Gateway:
    inner = AdapterRegistry()
    inner.register("id_adapter", _IdAdapter())
    inner.register("cli", _IdAdapter())  # 条目的 exec_ref 与临时 catalog 保持一致
    return Gateway(
        _StubCatalog(entries),
        _StubIndex(entries),
        inner,
        _NullLedger(),
        {"retrieval": {"max_descriptions": 3}},
        directory=directory,
    )


# ---------------------------------------------------------------------------
# T1：未绑定只拿最小默认集
# ---------------------------------------------------------------------------


def test_t1_unbound_list_is_only_the_readonly_minimal_default(tmp_path: Path, monkeypatch):
    paths = _project(tmp_path)
    monkeypatch.delenv(PROFILE_ENV, raising=False)
    gateway = _build(paths)

    outcome = gateway.list_visible()
    assert outcome.failure is None, outcome.failure
    data = outcome.data
    assert data["bound"] is False
    assert data["total"] == 1
    assert [item["id"] for item in data["items"]] == [ID_READ]
    assert data["items"][0]["callable"] is True, "最小默认集里的条目就是可调用的"
    assert data["items"][0]["kind"] == "tool"
    assert isinstance(data["items"][0]["sig"], list)
    assert data["next_cursor"] is None


def test_t1_bundled_object_table_declares_a_read_only_minimal_default():
    table = load_object_table(ROOT / "data" / "capability_objects.toml")
    assert table.minimal_default == (CAP_READ,)
    assert table.minimal_default != ("repo.edit-tests",)


# ---------------------------------------------------------------------------
# T2：绑定 profile → 可见集等于该 profile 的能力集
# ---------------------------------------------------------------------------


def test_t2_bound_profile_lists_exactly_its_capability_set(tmp_path: Path, monkeypatch):
    paths = _project(tmp_path)
    monkeypatch.setenv(PROFILE_ENV, "coding@2")
    gateway = _build(paths)
    assert gateway.binding is not None, "启动时应按 profile 合成绑定"

    outcome = gateway.list_visible()
    assert outcome.failure is None, outcome.failure
    data = outcome.data
    assert data["bound"] is True
    assert data["profile"] == "coding"
    assert data["revision"] == 2
    assert data["total"] == 3
    assert [item["id"] for item in data["items"]] == ALL_IDS
    assert all(item["callable"] is True for item in data["items"])
    assert data["next_cursor"] is None

    # 显式 profile 参数优先于环境变量：同一进程可以按请求换身份看别人的热池。
    overridden = gateway.list_visible("review@1")
    assert overridden.failure is None, overridden.failure
    assert overridden.data["profile"] == "review"
    assert overridden.data["total"] == 3
    assert [item["callable"] for item in overridden.data["items"]].count(False) == 2


# ---------------------------------------------------------------------------
# T3：翻页不漏不重
# ---------------------------------------------------------------------------


def test_t3_paging_walks_the_whole_hot_pool(tmp_path: Path, monkeypatch):
    paths = _project(tmp_path)
    monkeypatch.setenv(PROFILE_ENV, "coding@2")
    gateway = _build(paths)

    seen: list[str] = []
    cursor = 0
    pages = 0
    while True:
        outcome = gateway.list_visible(cursor=cursor, limit=1)
        assert outcome.failure is None, outcome.failure
        seen.extend(item["id"] for item in outcome.data["items"])
        assert outcome.data["total"] == 3
        pages += 1
        cursor = outcome.data["next_cursor"]
        if cursor is None:
            break
        assert pages < 10, "next_cursor 没有推进"

    assert pages == 3
    assert len(seen) == len(set(seen)) == 3, seen
    assert set(seen) == set(ALL_IDS)
    assert seen == ALL_IDS


# ---------------------------------------------------------------------------
# T4：revision 过期 / 格式非法
# ---------------------------------------------------------------------------


def test_t4_stale_profile_revision_is_rejected_for_list_and_call(tmp_path: Path, monkeypatch):
    paths = _project(tmp_path)
    monkeypatch.setenv(PROFILE_ENV, "coding@1")  # 表里已经是 revision 2
    gateway = _build(paths)

    listed = gateway.list_visible()
    called = gateway.call(ID_READ)
    assert listed.failure is not None and called.failure is not None
    assert listed.failure.code == NOT_AUTHORIZED
    assert listed.failure.detail["binding"] == BINDING_PROFILE_STALE
    # list 与 call 的报错必须同码同事由。
    assert (listed.failure.code, listed.failure.detail["binding"]) == (
        called.failure.code,
        called.failure.detail["binding"],
    )


def test_t4_malformed_profile_envelope_is_invalid_args_for_list_and_call(tmp_path: Path, monkeypatch):
    paths = _project(tmp_path)
    monkeypatch.setenv(PROFILE_ENV, "coding")  # 缺 @revision
    gateway = _build(paths)

    listed = gateway.list_visible()
    called = gateway.call(ID_READ)
    assert listed.failure.code == INVALID_ARGS
    assert called.failure.code == INVALID_ARGS
    assert listed.failure.detail["expected"] == "<profile_id>@<revision>"
    assert called.failure.detail["expected"] == "<profile_id>@<revision>"


# ---------------------------------------------------------------------------
# T5：允许发现 ≠ 获准调用
# ---------------------------------------------------------------------------


def test_t5_visible_but_not_callable_is_shown_then_denied(tmp_path: Path, monkeypatch):
    paths = _project(tmp_path)
    monkeypatch.setenv(PROFILE_ENV, "review@1")
    gateway = _build(paths)

    outcome = gateway.list_visible()
    assert outcome.failure is None, outcome.failure
    data = outcome.data
    assert data["bound"] is True
    assert data["total"] == 3, "写工具仍可被发现，只是不可调用"
    flags = {item["id"]: item["callable"] for item in data["items"]}
    assert flags[ID_READ] is True
    assert flags[ID_CSV] is False
    assert flags[ID_SHELL] is False

    denied = gateway.call(ID_CSV, {"path": "out.csv", "rows": []})
    assert not denied.ok
    assert denied.failure.code == NOT_AUTHORIZED
    assert denied.failure.detail["binding"] == BINDING_NOT_CALLABLE
    # 可调用的那条仍然照常执行。
    allowed = gateway.call(ID_READ, {"path": "README.md"})
    assert allowed.ok, allowed.failure
    assert allowed.output == f"ran {ID_READ}"


# ---------------------------------------------------------------------------
# T6：关掉能力管理（不给对象表）
# ---------------------------------------------------------------------------


def test_t6_without_object_table_list_refuses_instead_of_dumping_catalog(tmp_path: Path, monkeypatch):
    """没有对象表时「配给这个会话的能力」无从定义：list 必须报错，不许把整目录当热池。

    用户 2026-12-14 定：动态身份 = 配给他的能力默认全可见。
    没配（没有对象表）就等于没有热池，宁可拒绝也不静默全开 312 条。
    call 行为不变（A26 T-A26-5：关掉能力管理时 search/call 照常跑）。
    """
    monkeypatch.delenv(PROFILE_ENV, raising=False)
    entries = _entries()

    stubbed = _stub_gateway(entries)
    assert stubbed.directory is None
    outcome = stubbed.list_visible()
    assert outcome.failure is not None
    assert outcome.failure.code == "NEED_OBJECT_TABLE"
    assert stubbed.call(ID_READ).ok

    paths = _project(tmp_path)
    built = build_gateway(
        catalog_path=paths["catalog"],
        gaps_path=tmp_path / "gaps-t6.db",
        availability_path=None,
        skills_dir=None,
        encoder_mode="hashing",
    )
    assert built.directory is None
    built_outcome = built.list_visible()
    assert built_outcome.failure is not None
    assert built_outcome.failure.code == "NEED_OBJECT_TABLE"
    assert built.call(ID_READ).ok


# ---------------------------------------------------------------------------
# 参数边界：limit 截断不报错，cursor 越界给空页
# ---------------------------------------------------------------------------


def test_list_clamps_limit_and_returns_empty_page_past_the_end(tmp_path: Path, monkeypatch):
    paths = _project(tmp_path)
    monkeypatch.setenv(PROFILE_ENV, "coding@2")
    gateway = _build(paths)

    clamped = gateway.list_visible(limit=10_000)
    assert clamped.failure is None
    assert len(clamped.data["items"]) == 3
    assert clamped.data["next_cursor"] is None

    beyond = gateway.list_visible(cursor=99, limit=1)
    assert beyond.failure is None
    assert beyond.data["items"] == []
    assert beyond.data["next_cursor"] is None

    assert gateway.list_visible(limit=0).failure.code == INVALID_ARGS
    assert gateway.list_visible(cursor=-1).failure.code == INVALID_ARGS


# ---------------------------------------------------------------------------
# MCP 层：真实 stdio 端到端
# ---------------------------------------------------------------------------


def test_mcp_stdio_exposes_list_and_returns_the_whole_hot_pool(tmp_path: Path):
    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    paths = _project(tmp_path)
    params = StdioServerParameters(
        command=sys.executable,
        args=[
            "-m",
            "app.main",
            "--serve",
            "--encoder",
            "hashing",
            "--catalog",
            str(paths["catalog"]),
            "--capabilities",
            str(paths["capabilities"]),
            "--capability-objects",
            str(paths["objects"]),
            "--gaps",
            str(tmp_path / "gaps-e2e.db"),
            "--skills-dir",
            str(tmp_path / "skills"),
            "--no-availability",
        ],
        cwd=str(ROOT),
        env={**os.environ, "PYTHONIOENCODING": "utf-8", PROFILE_ENV: "coding@2"},
    )

    async def _run():
        async with stdio_client(params) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                tools = await session.list_tools()
                listed = await session.call_tool("list", {})
                first = await session.call_tool("list", {"limit": 2})
                beyond = await session.call_tool("list", {"cursor": 99})
                return [t.name for t in tools.tools], listed, first, beyond

    names, response, first, beyond = asyncio.run(_run())
    assert names == ["search", "call", "list"]
    assert response.isError is False
    data = json.loads(response.content[0].text)
    assert data["bound"] is True
    assert data["total"] == 3
    assert len(data["items"]) == 3

    page = json.loads(first.content[0].text)
    assert first.isError is False
    assert [item["id"] for item in page["items"]] == ALL_IDS[:2]
    assert page["next_cursor"] == 2
    assert page["total"] == 3

    empty = json.loads(beyond.content[0].text)
    assert beyond.isError is False
    assert empty["items"] == []
    assert empty["next_cursor"] is None

def test_default_profile_flag_is_the_identity_channel(tmp_path: Path, monkeypatch):
    """--profile（宿主启动时给的身份）优先于 env；这是 WSL 起 Windows 进程时唯一稳的通道。

    实测：从 WSL 用 bash -c 起 Windows python.exe，AIMCP_PROFILE 不跨界
    （WSL interop 只传 WSLENV 里列出的变量），身份会静默丢成 unbound。
    所以身份必须能走命令行，而不是只靠环境变量。
    """
    monkeypatch.delenv(PROFILE_ENV, raising=False)
    paths = _project(tmp_path)
    built = build_gateway(
        catalog_path=paths["catalog"],
        gaps_path=tmp_path / "gaps-profile.db",
        availability_path=None,
        skills_dir=None,
        encoder_mode="hashing",
        capability_objects_path=paths["objects"],
        capabilities_path=paths["capabilities"],
        default_profile="coding@2",
    )
    outcome = built.list_visible()
    assert outcome.failure is None, outcome.failure
    assert outcome.data["bound"] is True
    assert outcome.data["profile"] == "coding"
    assert outcome.data["revision"] == 2
    assert outcome.data["total"] == 3
