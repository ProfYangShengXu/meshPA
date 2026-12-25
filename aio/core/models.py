"""稳定层数据模型。

这里只描述"池子里有什么"和"一次调用返回什么"，不关心任何传输方式。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


KIND_TOOL = "tool"
KIND_SKILL = "skill"
KIND_GROUP = "group"


@dataclass(frozen=True)
class Sig:
    """参数签名（精简版，不是完整 schema）。"""

    p: str
    t: str = "string"
    req: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {"p": self.p, "t": self.t, "req": self.req}

    def one_line(self) -> str:
        return f"{self.p}:{self.t}{'' if self.req else '?'}"


@dataclass
class Entry:
    """池中的一条记录。tool 与 skill 共用这个结构。"""

    id: str
    kind: str
    name: str
    version: str = "1.0.0"
    group: str | None = None
    status: str = "promoted"
    # 准入判定（A28）的降级理由：只有非 promoted 的 skill 才写，空串表示四条全过。
    status_reason: str = ""
    use_when: str = ""
    not_for: list[str] = field(default_factory=list)
    sig: list[Sig] = field(default_factory=list)
    files: list[str] = field(default_factory=list)
    tools: list[str] = field(default_factory=list)
    schema: dict[str, Any] = field(default_factory=dict)
    exec_ref: dict[str, Any] = field(default_factory=dict)
    health: str = "up"
    root: str = ""
    rel: str = ""
    description: str = ""
    inputs: str = ""
    # CU-31：skill 的星标与来源（catalog 可选字段，tool 条目不写）。
    stars: int | None = None
    stars_source: str = ""
    # availability 是运行期观测，不是收录状态（status）。默认 unknown 表示「未验证」，
    # 既不等于 promoted，也不等于 ready；它不写回 catalog，避免把观测和发布混在一起。
    availability: str = "unknown"
    availability_probe: str = ""
    availability_reason: str = ""
    availability_checked_at: str = ""
    # 共享技能发布后才有的字段：skill_digest 锁正文+依赖，catalog_digest 锁
    # 本次选择所在的发布目录。两者都由发布索引写入，不由调用方填写。
    skill_digest: str = ""
    catalog_digest: str = ""

    @property
    def is_skill(self) -> bool:
        return self.kind == KIND_SKILL

    @property
    def is_tool(self) -> bool:
        return self.kind == KIND_TOOL

    def text_for_dense(self) -> str:
        if self.is_skill:
            # 只索 name + description + use_when，正文绝不进索引。
            return " ".join(x for x in (self.name, self.description, self.use_when) if x)
        parts = [self.name, self.use_when]
        if self.group:
            parts.append(self.group)
        parts.extend(s.p.replace("_", " ") for s in self.sig)
        if self.inputs:
            parts.extend(self.inputs.split())
        return " ".join(x for x in parts if x)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": self.id,
            "kind": self.kind,
            "name": self.name,
            "version": self.version,
        }
        if self.group:
            out["group"] = self.group
        out["status"] = self.status
        if self.status_reason:
            out["status_reason"] = self.status_reason
        out["use_when"] = self.use_when
        out["not_for"] = list(self.not_for)
        if self.is_skill:
            if self.description:
                out["description"] = self.description
            out["files"] = list(self.files)
            out["tools"] = list(self.tools)
            out["exec_ref"] = dict(self.exec_ref)
            if self.stars is not None:
                out["stars"] = int(self.stars)
            if self.stars_source:
                out["stars_source"] = self.stars_source
        else:
            out["sig"] = [s.to_dict() for s in self.sig]
            out["schema"] = dict(self.schema)
            out["exec_ref"] = dict(self.exec_ref)
        if self.health != "up":
            out["health"] = self.health
        # 发布期字段只在本进程装配后存在，不写回 catalog.jsonl。
        if self.skill_digest:
            out["skill_digest"] = self.skill_digest
        if self.catalog_digest:
            out["catalog_digest"] = self.catalog_digest
        return out

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "Entry":
        sig = [
            Sig(p=str(s.get("p", "")), t=str(s.get("t", "string")), req=bool(s.get("req", False)))
            for s in raw.get("sig") or []
        ]
        return cls(
            id=str(raw.get("id", "")),
            kind=str(raw.get("kind", KIND_TOOL)),
            name=str(raw.get("name", "")),
            version=str(raw.get("version", "1.0.0")),
            group=raw.get("group"),
            status=str(raw.get("status", "promoted")),
            status_reason=str(raw.get("status_reason", "")),
            use_when=str(raw.get("use_when", "")),
            not_for=[str(x) for x in (raw.get("not_for") or [])],
            sig=sig,
            files=[str(x) for x in (raw.get("files") or [])],
            tools=[str(x) for x in (raw.get("tools") or [])],
            schema=dict(raw.get("schema") or {}),
            exec_ref=dict(raw.get("exec_ref") or {}),
            health=str(raw.get("health", "up")),
            root=str(raw.get("root", "")),
            rel=str(raw.get("rel", "")),
            description=str(raw.get("description", "")),
            inputs=str(raw.get("inputs", "")),
            stars=(
                int(raw["stars"])
                if raw.get("stars") is not None
                else None
            ),
            stars_source=str(raw.get("stars_source", "")),
            # 兼容将来把 availability 写进侧车后回灌；catalog 本身不应带这个字段。
            availability=str(raw.get("availability", "unknown")),
            availability_probe=str(raw.get("availability_probe", "")),
            availability_reason=str(raw.get("availability_reason", "")),
            availability_checked_at=str(raw.get("availability_checked_at", "")),
            skill_digest=str(raw.get("skill_digest", "")),
            catalog_digest=str(raw.get("catalog_digest", "")),
        )


@dataclass
class Description:
    """调用方自己写的能力描述。服务端不改写、不做归一化。"""

    use_when: str
    inputs: str = ""
    not_for: list[str] = field(default_factory=list)

    def text(self) -> str:
        # 向量侧只用能力部分；not_for 是负样本，不参与。
        return " ".join(x for x in (self.use_when, self.inputs) if x).strip()


@dataclass
class Candidate:
    """返回给调用方的最小可用形式。"""

    id: str
    kind: str
    name: str
    use_when: str
    sig: list[Sig] = field(default_factory=list)
    files: list[str] = field(default_factory=list)
    tools: list[str] = field(default_factory=list)
    group: str | None = None
    hint: str = ""
    # 只有非 ready 的 tool 才把 availability 放进回包，让调用方看到「未验证」；
    # 不塞 reason，避免撑爆 400 token 预算。
    availability: str = "ready"
    # 共享技能才带：search 返回后，调用方原样带回 skill_digest 与 catalog_digest。
    skill_digest: str = ""
    catalog_digest: str = ""

    def to_dict(self, *, max_use_when: int = 30, sig_limit: int = 3, skill_tool_limit: int = 2) -> dict[str, Any]:
        use_when = self.use_when
        if len(use_when) > max_use_when:
            use_when = use_when[: max_use_when - 1] + "…"
        out: dict[str, Any] = {
            "id": self.id,
            "kind": self.kind,
            "name": self.name,
            "use_when": use_when,
        }
        if self.kind == KIND_GROUP:
            if self.group:
                out["group"] = self.group
            out["sig"] = []
            if self.hint:
                out["hint"] = self.hint
            return out
        if self.kind == KIND_SKILL:
            if self.files:
                out["files"] = self.files[:6]
            lines: list[dict[str, str]] = []
            for name in self.tools[:skill_tool_limit]:
                line = _tool_line(self.tools, name)
                if line is not None:
                    lines.append({"name": name, "sig": line})
            if lines:
                out["tools"] = lines
            if self.skill_digest:
                out["skill_digest"] = self.skill_digest
            if self.catalog_digest:
                out["catalog_digest"] = self.catalog_digest
            return out
        if self.group:
            out["group"] = self.group
        required = [s for s in self.sig if s.req]
        optional = [s for s in self.sig if not s.req][:sig_limit]
        out["sig"] = [s.to_dict() for s in required + optional]
        if self.availability != "ready":
            out["availability"] = self.availability
        return out


def _tool_line(tools: list[str], name: str) -> str | None:
    """skill 附带的工具只给一行签名；真实签名由 tool 条目持有。

    查不到签名就返回 None：调用方会把这个 tool 过滤掉，而不是回落成一个
    让读者再去 search 的占位符。
    """

    # 这里不查库：运行时不再检索，行内签名在装配时已写入 tool_sigs。
    return _TOOL_SIGS.get(name)


_TOOL_SIGS: dict[str, str] = {}


def register_tool_sig(name: str, sig: list[Sig]) -> None:
    _TOOL_SIGS[name] = ", ".join(s.one_line() for s in sig)


@dataclass
class SearchResult:
    match: str
    candidates: list[Candidate] = field(default_factory=list)
    gap: str = ""
    skill_tool_limit: int = 2
    sig_limit: int = 3
    use_when_limit: int = 30
    query_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "match": self.match,
            "candidates": [
                c.to_dict(
                    max_use_when=self.use_when_limit,
                    sig_limit=self.sig_limit,
                    skill_tool_limit=self.skill_tool_limit,
                )
                for c in self.candidates
            ],
            "gap": self.gap or None,
        }
        if self.query_id:
            out["query_id"] = self.query_id
        return out


@dataclass
class ExecutionResult:
    """适配器返回的原始结果。成功时 output/content 至少有一个。"""

    ok: bool
    output: str = ""
    content: list[dict[str, Any]] | None = None
    stage: str = ""
    stderr: str = ""
    retryable: bool = False
    exit_code: int = 0


@dataclass
class CallOutcome:
    """一次调用的最终结果，协议层只负责把它包成响应。"""

    ok: bool
    output: str = ""
    content: list[dict[str, Any]] | None = None
    failure: Any = None
