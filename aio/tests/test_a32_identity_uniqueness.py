"""A32：同一 profile 的每次绑定必须身份唯一，并且默认带有效期。

覆盖 CU-15a 的五条判据：
a) 同 profile 调两次 -> binding_id / session_binding_id 两两不同；
b) 两次 expires_at 都 > now 且 <= now + ttl_s；
c) ttl_s <= 0 -> INVALID_ARGS；
d) 过期绑定调用 call -> BINDING_EXPIRED，不静默放行；
e) list 仍按 profile 返回同一可见集（唯一化没有改变可见性）。
"""

from __future__ import annotations

import re
import time

import pytest

from adapters.registry import AdapterRegistry
from app.main import Gateway
from core.binding import BINDING_EXPIRED, BindingError, CapabilityBinding
from core.capability_objects import (
    CapabilityCard,
    CapabilityDirectory,
    CapabilityProfile,
    Provider,
    binding_from_profile,
)
from core.errors import INVALID_ARGS, NOT_AUTHORIZED
from core.models import Candidate, Entry, ExecutionResult, SearchResult

DESC = "read repository files and write csv outputs"
ID_READ = "tool:file.read"
ID_CSV = "tool:csv.write"


class _NullLedger:
    def record(self, *args, **kwargs) -> None:
        pass

    def record_event(self, *args, **kwargs) -> None:
        pass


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
            Candidate(id=e.id, kind=e.kind, name=e.name, use_when=e.use_when or DESC, group=e.group)
            for e in self.entries
        ]
        return SearchResult("ok", candidates, "", query_id=query_id)

    def nearest(self, text: str, k: int = 3) -> list[Entry]:
        return self.entries[:k]


class _IdAdapter:
    def invoke(self, entry: Entry, arguments: dict, file_path: str | None = None) -> ExecutionResult:
        return ExecutionResult(True, output=f"ran {entry.id}")


def _entry(ident: str) -> Entry:
    return Entry(
        id=ident,
        kind="tool",
        name=ident.split(":", 1)[1],
        group="repo",
        use_when=DESC,
        availability="ready",
        exec_ref={"adapter": "id_adapter", "side_effect": "read", "provider": "local"},
    )


def _provider(provider_id: str, capability_id: str) -> Provider:
    return Provider(
        provider_id=provider_id,
        capability_id=capability_id,
        adapter="id_adapter",
        host="local",
        contract_version="1.0",
        data_scope="local-only",
        health="up",
    )


def _directory() -> CapabilityDirectory:
    return CapabilityDirectory(
        providers=[
            _provider(ID_READ, "repo.read-file"),
            _provider(ID_CSV, "repo.write-csv"),
        ],
        cards=[
            CapabilityCard(
                capability_id="repo.read-file",
                kind="tool",
                purpose=DESC,
                inputs=("path",),
                outputs=("text",),
                side_effect="read",
                deps=(),
                provider_ids=(ID_READ,),
                version_summary="v1",
            ),
            CapabilityCard(
                capability_id="repo.write-csv",
                kind="tool",
                purpose=DESC,
                inputs=("path",),
                outputs=("path",),
                side_effect="write",
                deps=(),
                provider_ids=(ID_CSV,),
                version_summary="v1",
            ),
        ],
        profiles=[
            CapabilityProfile(
                profile_id="coding",
                revision=2,
                base_capabilities=("repo.read-file", "repo.write-csv"),
                callable_capabilities=("repo.read-file", "repo.write-csv"),
                discovery_collections=(),
                provider_policy="any",
                workspace_mode="read-write",
            )
        ],
        minimal_default=("repo.read-file",),
    )


def _gateway(directory: CapabilityDirectory, binding: CapabilityBinding | None = None, now=None) -> Gateway:
    entries = [_entry(ID_READ), _entry(ID_CSV)]
    inner = AdapterRegistry()
    inner.register("id_adapter", _IdAdapter())
    kwargs = {"now": now} if now is not None else {}
    return Gateway(
        _StubCatalog(entries),
        _StubIndex(entries),
        inner,
        _NullLedger(),
        {"retrieval": {"max_descriptions": 3}},
        directory=directory,
        binding=binding,
        **kwargs,
    )


# a) 同一 profile 两次绑定，四个 id 两两不同；profile 身份字段仍单独携带。
def test_a_same_profile_twice_gets_distinct_binding_and_session_ids():
    directory = _directory()
    first = binding_from_profile(directory, "coding@2")
    second = binding_from_profile(directory, "coding@2")

    ids = [first.binding_id, first.session_binding_id, second.binding_id, second.session_binding_id]
    assert len(set(ids)) == 4, ids
    assert re.fullmatch(r"b-[0-9a-f]{12}", first.binding_id)
    assert re.fullmatch(r"b-[0-9a-f]{12}", second.binding_id)
    assert re.fullmatch(r"sb-[0-9a-f]{12}", first.session_binding_id)
    assert re.fullmatch(r"sb-[0-9a-f]{12}", second.session_binding_id)

    for binding in (first, second):
        assert binding.profile_id == "coding"
        assert binding.profile_revision == 2
        assert binding.profile_label == "profile:coding@2"


# b) 两次绑定默认都带 TTL，expires_at 落在 (now, now + ttl] 内。
def test_b_bindings_expire_in_the_future_within_ttl():
    directory = _directory()
    ttl_s = 3600
    before = time.time()
    first = binding_from_profile(directory, "coding@2", ttl_s=ttl_s)
    second = binding_from_profile(directory, "coding@2", ttl_s=ttl_s)
    after = time.time()

    for binding in (first, second):
        assert binding.expires_at > before
        assert binding.expires_at <= after + ttl_s
        assert binding.expires_at > binding.issued_at


# c) ttl_s <= 0 是显式参数错误，不是默认永不过期。
@pytest.mark.parametrize("ttl_s", [0, -1])
def test_c_non_positive_ttl_is_invalid_args(ttl_s: int):
    directory = _directory()
    with pytest.raises(BindingError) as excinfo:
        binding_from_profile(directory, "coding@2", ttl_s=ttl_s)
    assert excinfo.value.code == INVALID_ARGS
    assert excinfo.value.detail["ttl_s"] == ttl_s


# d) 过期后的绑定走 call 必须报 BINDING_EXPIRED，不能静默放行。
def test_d_expired_binding_call_is_rejected_with_binding_expired():
    directory = _directory()
    binding = binding_from_profile(directory, "coding@2", ttl_s=1)
    gateway = _gateway(directory, binding=binding, now=lambda: binding.expires_at + 1)

    outcome = gateway.call(ID_READ)
    assert not outcome.ok
    assert outcome.failure is not None
    assert outcome.failure.code == NOT_AUTHORIZED
    assert outcome.failure.detail["binding"] == BINDING_EXPIRED


# e) list 仍按 profile 返回同一可见集；唯一化只改身份 id，不改可见性。
def test_e_list_still_returns_the_profile_visible_set():
    directory = _directory()
    gateway = _gateway(directory)

    first = gateway.list_visible("coding@2")
    second = gateway.list_visible("coding@2")

    for outcome in (first, second):
        assert outcome.failure is None, outcome.failure
        assert outcome.data is not None
        assert outcome.data["bound"] is True
        assert outcome.data["profile"] == "coding"
        assert outcome.data["revision"] == 2
        assert outcome.data["total"] == 2
        assert [item["id"] for item in outcome.data["items"]] == [ID_CSV, ID_READ]

    a = binding_from_profile(directory, "coding@2")
    b = binding_from_profile(directory, "coding@2")
    assert a.binding_id != b.binding_id
    assert a.allowed_ids == b.allowed_ids == (ID_READ, ID_CSV)
