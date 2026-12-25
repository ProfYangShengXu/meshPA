"""唯一装配点：把文件目录、检索层、适配器装成一个可用服务。

除这里以外，任何地方都不 new 具体实现。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import uuid
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable

from adapters.cli import CliAdapter
from adapters.mcp_http import McpHttpAdapter
from adapters.mcp_stdio import McpStdioAdapter
from adapters.registry import AdapterRegistry
from adapters.skill_dir import SkillAdapter
from adapters.skill_snapshot import SnapshotSkillAdapter
from core.binding import (
    BindingError,
    CapabilityBinding,
    GuardedAdapterRegistry,
    load_binding,
)
from core.capability_objects import (
    PROFILE_ENVELOPE,
    CapabilityDirectory,
    Invocation,
    binding_from_profile,
)
from core.errors import (
    INVALID_ARGS,
    Failure,
    binding_denied,
    exec_failed,
    invalid_args,
    need_object_table,
    not_available,
    not_found,
    snapshot_tampered,
    version_expired,
)
from core.models import CallOutcome, Description, Entry, ExecutionResult, SearchResult
from ingest.availability import load_snapshot
from ingest.gaps import GapLedger, classify_call_failure
from ingest.publish import (
    SnapshotTampered,
    VersionExpired,
    encode_component,
    load_catalog_snapshot,
    load_index,
    record_loading,
    resolve,
)
from search.index import HybridIndex, build_encoder, build_token_counter, load_config

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = ROOT / "config.yaml"
DEFAULT_CATALOG = ROOT / "data" / "catalog.jsonl"
DEFAULT_GAPS = ROOT / "data" / "gaps.db"
DEFAULT_AVAILABILITY = ROOT / "data" / "availability.json"
DEFAULT_SKILLS_DIR = ROOT / "data" / "skills"

# 宿主交给网关的身份信封：``<profile_id>@<revision>``。模型填不了这个变量。
PROFILE_ENV = "AIMCP_PROFILE"
# list 的默认页长与硬上限（超上限截断，不报错）。
LIST_DEFAULT_LIMIT = 50
LIST_MAX_LIMIT = 200


class JsonlCatalog:
    """data/catalog.jsonl 是唯一真源。

    availability 是运行期观测（来自侧车快照），不写回 catalog；没有快照时
    保持 unknown（未验证），绝不默认成 ready。
    """

    def __init__(
        self,
        path: str | Path,
        availability: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        self.path = Path(path)
        self.availability = dict(availability or {})
        self._entries: list[Entry] = []
        self._by_id: dict[str, Entry] = {}
        self._by_name: dict[str, list[Entry]] = {}
        self._published: tuple[dict[str, Any], Path] | None = None
        self.reload()

    def reload(self) -> None:
        entries: list[Entry] = []
        if self.path.exists():
            with self.path.open("r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        entries.append(Entry.from_dict(json.loads(line)))
                    except (ValueError, TypeError):
                        continue
        for entry in entries:
            record = self.availability.get(entry.id)
            if record:
                entry.availability = str(record.get("availability", "unknown"))
                entry.availability_probe = str(record.get("probe", ""))
                entry.availability_reason = str(record.get("reason", ""))
                entry.availability_checked_at = str(record.get("checked_at", ""))
        self._entries = entries
        self._by_id = {e.id: e for e in entries}
        self._by_name = {}
        for entry in entries:
            self._by_name.setdefault(entry.name, []).append(entry)
        if self._published is not None:
            self._apply_published(*self._published)

    def apply_published(self, index: dict[str, Any], skills_dir: str | Path) -> int:
        """把发布索引里的技能换成快照条目；只覆盖索引里列出的技能。"""

        self._published = (dict(index), Path(skills_dir))
        return self._apply_published(*self._published)

    def _apply_published(self, index: dict[str, Any], skills_dir: Path) -> int:
        catalog_digest = str(index.get("catalog_digest", ""))
        applied = 0
        for published in index.get("entries") or []:
            skill_id = str(published.get("skill_id", ""))
            digest = str(published.get("skill_digest", ""))
            if not skill_id or not digest:
                continue
            entry = self._by_id.get(f"skill:{skill_id}") or self._by_id.get(skill_id)
            if entry is None or not entry.is_skill:
                continue
            component = encode_component(digest)
            entry.skill_digest = digest
            entry.catalog_digest = catalog_digest
            entry.exec_ref = {
                "adapter": "skill_snapshot",
                "root": str(skills_dir / "published"),
                "dir": f"{skill_id}/{component}",
                "manifest": str(skills_dir / "index" / "manifests" / skill_id / f"{component}.json"),
                "digest": digest,
                "skill_id": skill_id,
            }
            applied += 1
        return applied

    def entries(self) -> list[Entry]:
        return list(self._entries)

    def get(self, name_or_id: str) -> Entry | None:
        entry = self._by_id.get(name_or_id)
        if entry and entry.status == "promoted":
            return entry
        matches = self._by_name.get(name_or_id, [])
        promoted = [e for e in matches if e.status == "promoted"]
        if not promoted:
            return None
        # 同名时 tool 优先于 skill：裸名字更像工具调用。
        promoted.sort(key=lambda e: 0 if e.is_tool else 1)
        return promoted[0]


# 台账实现集中在 ingest.gaps；这里保留旧名字，避免装配点出现两份 schema。
SqliteGapLedger = GapLedger


@dataclass
class SearchOutcome:
    data: dict[str, Any] | None
    failure: Failure | None = None


@dataclass
class ListOutcome:
    """一次 list 的结果：可见集全量（已按 id 排序、已分页），或一个失败。"""

    data: dict[str, Any] | None
    failure: Failure | None = None


class Gateway:
    """search / call 的编排；不含任何生成模型。"""

    def __init__(
        self,
        catalog: JsonlCatalog,
        index: HybridIndex,
        adapters: AdapterRegistry,
        ledger: SqliteGapLedger,
        config: dict[str, Any],
        skills_dir: str | Path | None = None,
        catalog_digest: str = "",
        binding: CapabilityBinding | None = None,
        binding_log: list[dict[str, Any]] | None = None,
        now: Callable[[], float] | None = None,
        directory: CapabilityDirectory | None = None,
        invocations: Any | None = None,
        default_profile: str = "",
    ) -> None:
        self.catalog = catalog
        self.index = index
        self.adapters = adapters
        self.ledger = ledger
        self.config = config
        self.skills_dir = Path(skills_dir) if skills_dir else None
        self.catalog_digest = catalog_digest
        # 绑定在进程启动时固定；这里没有 set_current_agent，也不接受模型自填身份。
        self.binding = binding
        self.binding_log: list[dict[str, Any]] = binding_log if binding_log is not None else []
        # §18：能力管理是可选模块。None = 没启用，普通 search/call 完全照旧。
        self.directory = directory
        self.invocations = invocations
        # 宿主在启动时就定下的身份（--profile）。比 env 稳：从 WSL 起 Windows 进程时
        # 环境变量默认不跨界（只有 WSLENV 里的会传），env 通道在这条链上会静默丢。
        self.default_profile = default_profile.strip()
        self._now = now or time.time

    # -- binding audit ----------------------------------------------------

    def _binding_event(self, event: str, detail: dict[str, Any] | None = None) -> None:
        if self.binding is None:
            return
        record = {
            "event": event,
            "binding_id": self.binding.binding_id,
            "session_binding_id": self.binding.session_binding_id,
            "agent_id": self.binding.agent_id,
            "node_id": self.binding.node_id,
            "caller": self.binding.caller,
            "generation": self.binding.generation,
            "workspace_mode": self.binding.workspace_mode,
            "at": self._now(),
        }
        record.update(detail or {})
        self.binding_log.append(record)

    def _record_invocation(
        self,
        entry: Entry,
        capability_id: str,
        provider_id: str,
        result: str,
        started: float,
    ) -> None:
        """§18.2 Invocation：只在真正执行后追加一条事实，不是任务账本。"""

        if self.invocations is None:
            return
        card = self.directory.card(capability_id) if (self.directory is not None and capability_id) else None
        invocation = Invocation(
            invocation_id="inv_" + uuid.uuid4().hex[:12],
            binding_id=(self.binding.binding_id if self.binding is not None else ""),
            capability_id=capability_id or entry.id,
            capability_version=(card.version_summary if card is not None else entry.version),
            provider_id=provider_id or str(entry.exec_ref.get("provider", "")) or entry.id,
            result=result,
            duration_ms=int((time.perf_counter() - started) * 1000),
            cost_micros=int(entry.exec_ref.get("cost_micros", 0) or 0),
            evidence_ref=(entry.skill_digest or entry.catalog_digest) if entry.is_skill else "",
            created_at=self._now(),
        )
        try:
            self.invocations.record(invocation)
        except Exception:
            pass

    def minimal_default_ids(self) -> tuple[str, ...]:
        """未绑定请求的最小默认集（可列出的就是这一份）。"""

        return self.directory.minimal_default() if self.directory is not None else ()

    def provider_diagnostics(self, capability_id: str) -> list[dict[str, Any]]:
        """诊断视图：一个能力的全部 Provider，含健康/离线与选中项。"""

        if self.directory is None:
            return []
        return self.directory.diagnostics(capability_id, now=self._now())

    # -- 热池（会话内可见集） ---------------------------------------------

    def session_binding(self, profile: str | None = None) -> tuple[CapabilityBinding | None, Failure | None]:
        """本次请求的有效绑定：显式 profile > 宿主的 --binding > AIMCP_PROFILE。

        三者都没有就是“未绑定”，只拿最小默认集；身份不成立时报错而不是
        静默降级成一个看起来更宽的会话。
        """

        spec = str(profile or "").strip()
        if not spec:
            if self.binding is not None:
                return self.binding, None
            spec = self.default_profile or os.environ.get(PROFILE_ENV, "").strip()
            if not spec:
                return None, None
        if self.directory is None:
            # 没有对象表就没有 profile 可绑；显式要求 profile 属于参数错。
            if profile:
                return None, invalid_args("profile", "需要能力对象表（--capability-objects）", str(profile))
            return None, None
        try:
            binding = binding_from_profile(self.directory, spec, catalog_digest=self.catalog_digest)
        except BindingError as exc:
            return None, self._identity_failure(exc, spec)
        return binding, None

    @staticmethod
    def _identity_failure(exc: BindingError, spec: str) -> Failure:
        """身份不成立：格式错用 INVALID_ARGS，其余一律复用 BINDING_* 原因码。"""

        if exc.code == INVALID_ARGS:
            return invalid_args("profile", PROFILE_ENVELOPE, spec, [exc.reason])
        return binding_denied(exc.code, exc.reason, exc.detail)

    def list_visible(
        self,
        profile: str | None = None,
        cursor: int = 0,
        limit: int = LIST_DEFAULT_LIMIT,
    ) -> ListOutcome:
        """热池：按绑定返回可见集全量，分页，直接读 profile + catalog。

        不走向量检索：这里只做「哪些 id 可见」的集合运算，因此调用方
        拿到的是全集而不是 top-k。顺序按 id 字典序，翻页不会漏也不会重。
        """

        if isinstance(cursor, bool) or not isinstance(cursor, int) or cursor < 0:
            return ListOutcome(None, invalid_args("cursor", ">=0 的整数", repr(cursor)))
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            return ListOutcome(None, invalid_args("limit", f"1-{LIST_MAX_LIMIT} 的整数", repr(limit)))
        limit = min(limit, LIST_MAX_LIMIT)  # 超上限按上限截断，不报错
        if self.directory is None:
            # 没有对象表就没有「配给这个会话的能力」可言；宁可不给，也不把整个目录当热池。
            return ListOutcome(None, need_object_table())
        binding, failure = self.session_binding(profile)
        if failure is not None:
            return ListOutcome(None, failure)
        ordered = sorted(self._visible_pool(binding), key=lambda entry: entry.id)
        page = ordered[cursor : cursor + limit]
        more = cursor + limit < len(ordered)
        data = {
            "profile": binding.profile_id if binding is not None else "",
            "revision": binding.profile_revision if binding is not None else 0,
            "total": len(ordered),
            "bound": binding is not None,
            "items": [self._hot_item(entry, binding) for entry in page],
            "next_cursor": (cursor + limit) if more else None,
        }
        return ListOutcome(data, None)

    def _visible_pool(self, binding: CapabilityBinding | None) -> list[Entry]:
        """可见集：绑定的可见范围；未绑定取最小默认集（对象表必然存在，list 已前置检查）。"""

        promoted = [entry for entry in self.catalog.entries() if entry.status == "promoted"]
        if binding is not None:
            return [entry for entry in promoted if binding.visible_entry(entry)]
        allowed = set(self.directory.minimal_default_catalog_ids())
        return [entry for entry in promoted if entry.id in allowed]

    def _hot_item(self, entry: Entry, binding: CapabilityBinding | None) -> dict[str, Any]:
        """一条热池条目：允许发现 ≠ 获准调用，所以 callable 单独给。"""

        if binding is not None:
            callable_now = binding.allows_call(entry.id, entry.kind, entry.group)
        elif self.directory is not None:
            try:
                self.directory.assert_unbound_allowed(entry.id)
                callable_now = True
            except BindingError:
                callable_now = False
        else:
            callable_now = True
        return {
            "id": entry.id,
            "name": entry.name,
            "kind": entry.kind,
            "use_when": entry.use_when,
            "sig": [sig.to_dict() for sig in entry.sig],
            "availability": entry.availability,
            "callable": callable_now,
        }

    # -- search -----------------------------------------------------------

    def search(self, payload: Any, k: int = 3) -> SearchOutcome:
        try:
            descriptions = parse_descriptions(payload, self.config)
        except ValueError as exc:
            return SearchOutcome(None, invalid_args("descriptions", "1-3 条 use_when（8-60 字）", str(exc)))
        query_id = "q_" + uuid.uuid4().hex[:12]
        try:
            result: SearchResult = self.index.search(descriptions, k=k, query_id=query_id)
        except Exception as exc:  # 检索层故障也不许穿透
            return SearchOutcome(None, exec_failed("search", f"{type(exc).__name__}: {exc}"))
        if self.binding is not None:
            # 可见范围是绑定给的；候选里即使混入不可见项也不得出现在回包。
            visible = [c for c in result.candidates if self.binding.visible_candidate(c)]
            hidden = len(result.candidates) - len(visible)
            if hidden or not visible:
                result = replace(result, candidates=visible)
                if not visible and result.match != "none":
                    result = replace(result, match="none", gap="binding: 可见范围内无候选")
            self._binding_event(
                "search",
                {
                    "query_id": query_id,
                    "visible": len(visible),
                    "hidden": hidden,
                    "candidate_ids": [c.id for c in visible],
                },
            )
        elif self.directory is not None:
            # §18：未绑定请求只能拿到明确配置的最小默认集；集合本身可列出。
            allowed = set(self.directory.minimal_default_catalog_ids())
            visible = [c for c in result.candidates if c.id in allowed]
            hidden = len(result.candidates) - len(visible)
            if hidden or not visible:
                result = replace(result, candidates=visible)
                if not visible and result.match != "none":
                    result = replace(result, match="none", gap="unbound: 最小默认集内无候选")
        if result.match != "ok":
            raw = json.dumps(payload, ensure_ascii=False)
            try:
                self.ledger.record(result.gap, result.match, raw)
            except Exception:
                pass
            category = "no_capability" if result.match == "none" else "description_mismatch"
            try:
                self.ledger.record_event(
                    "search_miss",
                    category,
                    query_id=query_id,
                    detail=result.gap,
                    raw=raw,
                )
            except Exception:
                pass
        return SearchOutcome(result.to_dict(), None)

    # -- call -------------------------------------------------------------

    def _record_call_failure(self, failure: Failure, entry_id: str, query_id: str = "") -> None:
        event, category = classify_call_failure(failure)
        detail = failure.detail if isinstance(failure.detail, dict) else {}
        try:
            self.ledger.record_event(
                event,
                category,
                query_id=query_id,
                entry_id=entry_id,
                stage=str(detail.get("stage", "")),
                detail=str(detail.get("stderr_head") or detail.get("reason") or failure.message)[:500],
            )
        except Exception:
            pass

    def call(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        file_path: str | None = None,
        query_id: str = "",
        skill_digest: str = "",
        catalog_digest: str = "",
        caller: str = "",
        session: str = "",
    ) -> CallOutcome:
        args = dict(arguments or {})
        if not isinstance(name, str) or not name.strip():
            return CallOutcome(False, failure=invalid_args("name", "非空字符串", repr(name)))
        started = time.perf_counter()
        capability_id = ""
        provider_id = ""
        card = None
        # 身份通道：格式非法 / revision 过期都在执行前就报错，与 list 同一套原因码。
        binding, identity_failure = self.session_binding()
        if identity_failure is not None:
            self._record_call_failure(identity_failure, name.strip(), query_id)
            return CallOutcome(False, failure=identity_failure)
        if self.directory is not None:
            # §18：profile revision 先核；未绑定只能走最小默认集。两者都不静默。
            try:
                if binding is not None:
                    self.directory.validate_binding(binding, now=self._now())
                else:
                    self.directory.assert_unbound_allowed(name.strip())
            except BindingError as exc:
                failure = binding_denied(exc.code, exc.reason, exc.detail)
                self._record_call_failure(failure, name.strip(), query_id)
                self._binding_event(
                    "call_denied",
                    {"entry_id": name.strip(), "binding": exc.code, "reason": exc.reason},
                )
                return CallOutcome(False, failure=failure)
            # 普通工具调用仍直接按 catalog id 走；只有能力卡片才做 Provider 选择。
            card = self.directory.card(name.strip())
            if card is not None:
                provider = self.directory.select_provider(card.capability_id, now=self._now())
                if provider is None:
                    failure = not_available(card.capability_id, "unavailable", "没有健康的提供者")
                    self._record_call_failure(failure, card.capability_id, query_id)
                    return CallOutcome(False, failure=failure)
                capability_id = card.capability_id
                provider_id = provider.provider_id
                entry = self.catalog.get(provider.provider_id)
            else:
                entry = self.catalog.get(name.strip())
        else:
            entry = self.catalog.get(name.strip())
        if entry is None:
            nearest = [
                {"id": e.id, "name": e.name, "kind": e.kind, "use_when": e.use_when}
                for e in self.index.nearest(name, 3)
            ]
            return CallOutcome(False, failure=not_found(name, nearest))

        # 绑定先于可用性检查：不可见/未授权的能力连"是否可用"都不该泄露。
        # 允许发现（visible）≠ 获准调用（callable），这里查的是后者。
        if binding is not None:
            try:
                binding.authorize_call(
                    entry,
                    args,
                    now=self._now(),
                    catalog_digest=self.catalog_digest,
                )
            except BindingError as exc:
                failure = binding_denied(exc.code, exc.reason, exc.detail)
                self._record_call_failure(failure, entry.id, query_id)
                self._binding_event(
                    "call_denied",
                    {"entry_id": entry.id, "binding": exc.code, "reason": exc.reason},
                )
                return CallOutcome(False, failure=failure)
            self._binding_event(
                "call",
                {
                    "entry_id": entry.id,
                    "query_id": query_id,
                    "capability_id": capability_id,
                    "provider_id": provider_id,
                },
            )

        # unavailable / disabled 退出默认执行候选；unknown 仍然放行（调用是验证未知的唯一手段），
        # 但 search 回包已把它标成 unknown。
        if entry.availability in {"unavailable", "disabled"}:
            failure = not_available(entry.id, entry.availability, entry.availability_reason)
            self._record_call_failure(failure, entry.id, query_id)
            return CallOutcome(False, failure=failure)

        if entry.is_skill:
            if file_path is None and "file_path" in args:
                file_path = str(args.pop("file_path"))
            if file_path is not None and not isinstance(file_path, str):
                return CallOutcome(False, failure=invalid_args("file_path", "string", type(file_path).__name__))
        else:
            problem = validate_arguments(entry, args)
            if problem is not None:
                self._record_call_failure(problem, entry.id, query_id)
                return CallOutcome(False, failure=problem)

        # 共享发布技能的读取路径只有一条：按锁定 digest 从快照读。
        if entry.is_skill and entry.skill_digest:
            outcome = self._call_published(
                entry,
                args,
                file_path,
                query_id,
                skill_digest=skill_digest,
                catalog_digest=catalog_digest,
                caller=caller,
                session=session,
            )
            self._record_invocation(
                entry, capability_id, provider_id, "ok" if outcome.ok else "error", started
            )
            return outcome
        if entry.is_skill and skill_digest:
            return CallOutcome(
                False,
                failure=invalid_args("skill_digest", "该技能尚未发布快照", skill_digest),
            )

        try:
            result: ExecutionResult = self.adapters.invoke(entry, args, file_path=file_path)
        except Exception as exc:
            failure = exec_failed("call", f"{type(exc).__name__}: {exc}", retryable=False)
            self._record_call_failure(failure, entry.id, query_id)
            self._record_invocation(entry, capability_id, provider_id, "error", started)
            return CallOutcome(False, failure=failure)
        self._record_invocation(
            entry, capability_id, provider_id, "ok" if result.ok else "error", started
        )

        if not result.ok:
            if result.stage == "args":
                failure = invalid_args(
                    "file_path", "skill 目录内的相对路径", file_path or "", [result.stderr]
                )
            else:
                failure = exec_failed(
                    result.stage or "call", result.stderr or result.output, result.retryable
                )
            self._record_call_failure(failure, entry.id, query_id)
            return CallOutcome(False, failure=failure)
        return CallOutcome(True, output=result.output, content=result.content)

    def _call_published(
        self,
        entry: Entry,
        args: dict[str, Any],
        file_path: str | None,
        query_id: str,
        *,
        skill_digest: str,
        catalog_digest: str,
        caller: str,
        session: str,
    ) -> CallOutcome:
        """按 digest 读发布快照；任何“找不到原版本”都显式报版本失效。"""

        requested = (skill_digest or "").strip()
        pinned_catalog = (catalog_digest or "").strip()
        trace_catalog = pinned_catalog or self.catalog_digest

        def _event(result: str, detail: str = "") -> None:
            self._record_loading_event(
                entry,
                file_path=file_path,
                skill_digest=requested,
                catalog_digest=trace_catalog,
                caller=caller,
                session=session,
                result=result,
                detail=detail,
            )

        if self.skills_dir is None:
            failure = version_expired(entry.name, requested, [], "发布目录未装配")
            _event("error:VERSION_EXPIRED", "发布目录未装配")
            return CallOutcome(False, failure=failure)

        if pinned_catalog:
            snapshot = load_catalog_snapshot(self.skills_dir, pinned_catalog) if self.skills_dir else None
            if snapshot is None:
                failure = version_expired(
                    entry.name,
                    requested,
                    [],
                    f"catalog_digest {pinned_catalog} 不在发布索引里",
                )
                _event("error:VERSION_EXPIRED", failure.detail.get("reason", ""))
                return CallOutcome(False, failure=failure)
            mapping = {
                str(item.get("skill_id", "")): str(item.get("skill_digest", ""))
                for item in snapshot.get("entries") or []
            }
            if requested and mapping.get(entry.name) != requested:
                failure = version_expired(
                    entry.name,
                    requested,
                    list(mapping.values()),
                    f"该 skill_digest 不属于 catalog_digest {pinned_catalog}",
                )
                _event("error:VERSION_EXPIRED", str(failure.detail.get("reason", "")))
                return CallOutcome(False, failure=failure)

        try:
            resolved = resolve(self.skills_dir, entry.name, requested)
        except VersionExpired as exc:
            failure = version_expired(
                entry.name,
                requested,
                exc.available,
                "原版本不在发布目录里，禁止静默回退到最新版本",
            )
            _event("error:VERSION_EXPIRED", str(failure.detail.get("reason", "")))
            return CallOutcome(False, failure=failure)
        except SnapshotTampered as exc:
            failure = snapshot_tampered(entry.name, exc.digest, exc.problems)
            _event("error:SNAPSHOT_TAMPERED", str(exc))
            return CallOutcome(False, failure=failure)

        component = encode_component(requested)
        resolved_component = Path(resolved["path"]).name
        if resolved_component != component:
            # 旧快照目录名仍含冒号（或 Windows 侧映射形态），按实际解析到的名字重建。
            component = resolved_component
        call_entry = replace(
            entry,
            skill_digest=requested,
            exec_ref={
                **entry.exec_ref,
                "dir": f"{entry.name}/{component}",
                "digest": requested,
                "manifest": resolved["manifest"],
            },
        )
        try:
            result: ExecutionResult = self.adapters.invoke(call_entry, args, file_path=file_path)
        except Exception as exc:
            failure = exec_failed("call", f"{type(exc).__name__}: {exc}", retryable=False)
            _event("error:EXEC_FAILED", str(exc))
            return CallOutcome(False, failure=failure)

        if not result.ok:
            if result.stage == "version":
                failure = snapshot_tampered(entry.name, requested, [], result.stderr)
                _event("error:SNAPSHOT_TAMPERED", result.stderr)
                return CallOutcome(False, failure=failure)
            failure = exec_failed(result.stage or "call", result.stderr or result.output, result.retryable)
            self._record_call_failure(failure, entry.id, query_id)
            _event(f"error:{failure.code}", result.stderr)
            return CallOutcome(False, failure=failure)

        _event("ok")
        return CallOutcome(True, output=result.output, content=result.content)

    def _record_loading_event(
        self,
        entry: Entry,
        *,
        file_path: str | None,
        skill_digest: str,
        catalog_digest: str,
        caller: str,
        session: str,
        result: str,
        detail: str = "",
    ) -> None:
        if self.skills_dir is None:
            return
        try:
            record_loading(
                self.skills_dir,
                caller=caller or "unknown",
                session=session,
                skill_id=entry.name,
                skill_digest=skill_digest,
                catalog_digest=catalog_digest,
                file_path=file_path or "SKILL.md",
                result=result,
                detail=detail,
            )
        except Exception:
            pass


def parse_descriptions(payload: Any, config: dict[str, Any]) -> list[Description]:
    ret = config.get("retrieval", {}) if isinstance(config, dict) else {}
    max_desc = int(ret.get("max_descriptions", 3))
    if isinstance(payload, str):
        payload = [{"use_when": payload}]
    elif isinstance(payload, dict):
        payload = [payload]
    if not isinstance(payload, list) or not payload:
        raise ValueError("descriptions 必须是非空数组或字符串")
    if len(payload) > max_desc:
        raise ValueError(f"descriptions 最多 {max_desc} 条")
    out: list[Description] = []
    for i, item in enumerate(payload):
        if isinstance(item, str):
            item = {"use_when": item}
        if not isinstance(item, dict):
            raise ValueError(f"第 {i + 1} 条描述不是对象")
        use_when = item.get("use_when")
        if not isinstance(use_when, str) or not use_when.strip():
            raise ValueError(f"第 {i + 1} 条缺少 use_when")
        use_when = use_when.strip()
        if not (8 <= len(use_when) <= 60):
            raise ValueError(f"use_when 需 8-60 字，当前 {len(use_when)} 字")
        inputs = item.get("inputs", "")
        not_for = item.get("not_for") or []
        if isinstance(not_for, str):
            not_for = [not_for]
        out.append(
            Description(
                use_when=use_when,
                inputs=str(inputs or ""),
                not_for=[str(x) for x in not_for][:3],
            )
        )
    return out


def validate_arguments(entry: Entry, args: dict[str, Any]) -> Failure | None:
    hints = [f"{s.p}: {s.t}{'' if s.req else '（可选）'}" for s in entry.sig]
    for sig in entry.sig:
        if sig.req and (sig.p not in args or args[sig.p] is None):
            return invalid_args(sig.p, sig.t, "缺失", hints)
        if sig.p in args and args[sig.p] is not None and not _type_ok(sig.t, args[sig.p]):
            return invalid_args(sig.p, sig.t, type(args[sig.p]).__name__, hints)
    return None


def _type_ok(expected: str, value: Any) -> bool:
    mapping = {
        "string": str,
        "int": int,
        "float": (int, float),
        "bool": bool,
        "list": list,
        "dict": dict,
    }
    py = mapping.get(expected)
    if py is None:
        return True
    if expected == "int" and isinstance(value, bool):
        return False
    if expected == "bool" and not isinstance(value, bool):
        return False
    return isinstance(value, py)


def build_gateway(
    config_path: str | Path = DEFAULT_CONFIG,
    catalog_path: str | Path = DEFAULT_CATALOG,
    gaps_path: str | Path = DEFAULT_GAPS,
    encoder_mode: str | None = None,
    availability_path: str | Path | None = DEFAULT_AVAILABILITY,
    skills_dir: str | Path | None = DEFAULT_SKILLS_DIR,
    binding: CapabilityBinding | None = None,
    capability_objects_path: str | Path | None = None,
    default_profile: str = "",
    capabilities_path: str | Path | None = None,
    invocations_path: str | Path | None = None,
) -> Gateway:
    config = load_config(config_path)
    # §18 能力管理是可选模块：只有显式给出对象表才装配，关掉时行为与旧版一致。
    directory = None
    invocation_ledger = None
    if capability_objects_path is not None:
        from ingest.capability_objects import build_directory
        from ingest.check_ids import resolve_capabilities_path
        from ingest.invocations import InvocationLedger

        resolved_capabilities = Path(capabilities_path) if capabilities_path else resolve_capabilities_path()
        directory = build_directory(resolved_capabilities, capability_objects_path)
        invocation_ledger = InvocationLedger(
            invocations_path or (Path(gaps_path).parent / "gaps.db")
        )
    snapshot: dict[str, dict[str, Any]] = {}
    if availability_path is not None and Path(availability_path).is_file():
        snapshot = load_snapshot(availability_path)
    # 有发布索引时，索引里列出的技能改从不可变快照读；没有索引则行为与旧版一致。
    skills_path = Path(skills_dir) if skills_dir else None
    published = None
    if skills_path is not None and (skills_path / "index" / "catalog.json").is_file():
        published = load_index(skills_path)
    # 没有快照时保持 unknown（未验证）；有快照才按 ready/unavailable 过滤与标注。
    catalog = JsonlCatalog(catalog_path, availability=snapshot)
    if published is not None and skills_path is not None:
        catalog.apply_published(published, skills_path)
    catalog_digest = str((published or {}).get("catalog_digest", ""))
    # 身份通道：宿主只给 AIMCP_PROFILE="<profile_id>@<revision>"，绑定在这里合成；
    # catalog_digest 用启动时那份。身份不成立时服务照常起来（否则调用方
    # 拿不到结构化错误），list / call 会按同一个解析器把原因原样报回去。
    if binding is None and directory is not None:
        spec = os.environ.get(PROFILE_ENV, "").strip()
        if spec:
            try:
                binding = binding_from_profile(directory, spec, catalog_digest=catalog_digest)
            except BindingError:
                binding = None
    encoder = build_encoder(config, mode=encoder_mode)
    # 可见范围在检索之前收窄：未授权条目连参与排序的资格都没有。
    visible_entries = catalog.entries()
    if binding is not None:
        visible_entries = [e for e in visible_entries if binding.visible_entry(e)]
    index = HybridIndex(visible_entries, encoder, config, token_counter=build_token_counter(config))
    inner_adapters = AdapterRegistry()
    inner_adapters.register("mcp_stdio", McpStdioAdapter())
    inner_adapters.register("mcp_http", McpHttpAdapter())
    inner_adapters.register("cli", CliAdapter())
    inner_adapters.register("skill_dir", SkillAdapter())
    inner_adapters.register("skill_snapshot", SnapshotSkillAdapter())
    # 执行边界再加一道：即使上层校验被绕过，也不在只读会话里落盘。
    adapters = GuardedAdapterRegistry(inner_adapters, binding) if binding is not None else inner_adapters
    ledger = SqliteGapLedger(gaps_path)
    return Gateway(
        catalog,
        index,
        adapters,
        ledger,
        config,
        skills_dir=skills_path,
        catalog_digest=catalog_digest,
        binding=binding,
        directory=directory,
        invocations=invocation_ledger,
        default_profile=default_profile,
    )


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="All_in_one_mcp v0")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG))
    parser.add_argument("--catalog", default=str(DEFAULT_CATALOG))
    parser.add_argument("--gaps", default=str(DEFAULT_GAPS))
    parser.add_argument("--availability", default=str(DEFAULT_AVAILABILITY), help="availability 侧车快照；不存在则全部 unknown")
    parser.add_argument("--no-availability", action="store_true", help="强制忽略 availability 快照")
    parser.add_argument("--dry-run", action="store_true", help="打印两个工具定义与 catalog 统计")
    parser.add_argument("--serve", action="store_true", help="以 stdio 方式暴露 MCP server（默认）")
    parser.add_argument("--search", metavar="TEXT", help="本地跑一次 search")
    parser.add_argument("--call", metavar="NAME", help="本地跑一次 call")
    parser.add_argument("--args", default="{}", help="--call 的参数 JSON")
    parser.add_argument("--encoder", default=None, help="auto|hashing")
    parser.add_argument("--skills-dir", default=str(DEFAULT_SKILLS_DIR), help="发布目录根（含 index/）")
    parser.add_argument("--skill-digest", default="", help="--call 时锁定技能版本")
    parser.add_argument("--catalog-digest", default="", help="--call 时锁定发布目录版本")
    parser.add_argument("--caller", default="", help="宿主绑定的调用方标识")
    parser.add_argument("--session", default="", help="宿主会话标识")
    parser.add_argument(
        "--capability-objects",
        default=os.environ.get("CAPABILITY_OBJECTS") or None,
        help="§18 对象表；给出才启用能力管理（不给时 search/call 行为与旧版一致）",
    )
    parser.add_argument(
        "--capabilities",
        default=None,
        help="能力表 capabilities.toml 路径；默认按 check_ids 的解析规则",
    )
    parser.add_argument(
        "--invocations",
        default=None,
        help="Invocation 账本 SQLite 路径；默认与 gaps.db 同文件",
    )
    parser.add_argument(
        "--profile",
        default="",
        help="启动即固定的会话身份 <profile_id>@<revision>；不给则读 AIMCP_PROFILE",
    )
    parser.add_argument(
        "--binding",
        default=os.environ.get("AIMCP_BINDING", ""),
        help="宿主签发的会话能力绑定：JSON 文件路径或内联 JSON；默认读 AIMCP_BINDING",
    )
    args = parser.parse_args(argv)

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")

    availability = None if args.no_availability else args.availability
    # --profile 只是身份信封，没有对象表就没有 profile 可绑。
    # 静默回落成匿名会让可见集/可调用集在无人察觉时变宽，所以启动即拒，
    # 不留到调用时再报（调用时可能先撞上别的失败，身份问题被掩掉）。
    if args.profile.strip() and not args.capability_objects:
        failure = invalid_args(
            "profile",
            "--profile 需要能力对象表（--capability-objects）",
            args.profile,
        )
        print(json.dumps(failure.to_dict(), ensure_ascii=False))
        return 2
    try:
        binding = load_binding(args.binding) if args.binding else None
    except BindingError as exc:
        # 绑定不成立就不启动；不在"半个绑定"上继续服务。
        print(json.dumps({"code": "NOT_AUTHORIZED", "detail": exc.to_dict()}, ensure_ascii=False))
        return 2

    if args.dry_run:
        from server.mcp_server import tool_definitions

        gateway = (
            build_gateway(
                args.config,
                args.catalog,
                args.gaps,
                args.encoder,
                availability,
                args.skills_dir,
                binding,
                capability_objects_path=args.capability_objects,
                capabilities_path=args.capabilities,
                invocations_path=args.invocations,
                default_profile=args.profile,
            )
            if Path(args.catalog).exists()
            else None
        )
        print(json.dumps(tool_definitions(), ensure_ascii=False, indent=2))
        if gateway:
            tools = [e for e in gateway.catalog.entries() if e.is_tool and e.status == "promoted"]
            skills = [e for e in gateway.catalog.entries() if e.is_skill and e.status == "promoted"]
            print(f"\ncatalog: tool {len(tools)} / skill {len(skills)}", file=sys.stderr)
        return 0

    gateway = build_gateway(
        args.config,
        args.catalog,
        args.gaps,
        args.encoder,
        availability,
        args.skills_dir,
        binding,
        capability_objects_path=args.capability_objects,
        capabilities_path=args.capabilities,
        invocations_path=args.invocations,
        default_profile=args.profile,
    )

    if args.search:
        outcome = gateway.search(args.search, k=3)
        if outcome.failure:
            print(json.dumps(outcome.failure.to_dict(), ensure_ascii=False))
            return 2
        print(json.dumps(outcome.data, ensure_ascii=False, indent=2))
        return 0

    if args.call:
        try:
            arguments = json.loads(args.args)
        except ValueError as exc:
            print(f"参数 JSON 不合法: {exc}", file=sys.stderr)
            return 2
        outcome = gateway.call(
            args.call,
            arguments,
            skill_digest=args.skill_digest,
            catalog_digest=args.catalog_digest,
            caller=(binding.caller if binding else args.caller),
            session=(binding.session_binding_id if binding else args.session),
        )
        if not outcome.ok:
            print(json.dumps(outcome.failure.to_dict(), ensure_ascii=False))
            return 2
        if outcome.output is not None:
            sys.stdout.write(outcome.output)
        return 0

    from server.mcp_server import serve_stdio

    serve_stdio(gateway)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
