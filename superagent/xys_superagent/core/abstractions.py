"""Five concept pairs the architecture review (§17.4) says must stay apart.

Every section below is a *boundary*: it gives a concept that used to travel as
one loose string its own type (or its own field), and it refuses the specific
mixture the review names.  Nothing here rewrites an existing module; the
``from_*`` constructors are adapters that read an existing object and project
it into the split vocabulary.  ``core/`` stays standard-library only.

1. 假身份 vs 真实调用人 -- :class:`CallerIdentity` keeps the display entrance,
   the calling host, the authorizing subject and the task scope apart.  A
   caller is bound by the host; a model-filled string or the entrance name can
   never become the authorizer (``bind_caller``).
2. 工作流 vs 一次执行 -- :class:`WorkflowSpec` / :class:`WorkflowRun` /
   :class:`NodeAttempt`.  A run pins the spec (and its digest).  Retrying adds
   an attempt; it never rewrites the run, the spec, or another run.
3. 所有内容都叫上下文 -- :class:`ContextItem` / :class:`ContextPack` with four
   scopes.  Rebuilding a session takes task checkpoints only, and a permission
   is never inherited through the context bag.
4. 能力说明与实际实现 -- :class:`CapabilityContract` / :class:`Provider` /
   :class:`UsageMethod`.  A provider may be substituted only when the declared
   inputs, outputs and side effects are compatible.
5. 脚本成功与用户结果 -- :class:`Observation` / :class:`ExecutedEffect` /
   :class:`AcceptanceEvidence`.  A successful script is an observation, the
   channel acceptance is an executed effect, and the user's result is a third
   record.  A retried delivery does not re-collect the observation.

Dependency note (ticket A24): A17 (the identity map) is present in this tree,
but pair 1 deliberately does not depend on a resolved cluster -- the four caller
roles are properties of one request, not of an asset graph.  A11 (skill
publishing, §17.1-§17.3) is *not* in this tree, so the publishing side of pair
4 has no hook: the split stands on its own and ``from_capability`` reads only
the static capability table.  The static table does not declare side effects,
which is why ``from_capability`` requires the caller to pass them explicitly.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Iterable

from .types import ACTOR_KINDS, PERSON, Policy


def _require_text(value: Any, what: str, error: type[Exception]) -> None:
    if not isinstance(value, str) or not value.strip():
        raise error(f"{what} must be a non-empty string")


def _text_tuple(
    value: Any, what: str, error: type[Exception]
) -> tuple[str, ...]:
    if isinstance(value, str) or not isinstance(value, (list, tuple)):
        raise error(f"{what} must be a list of non-empty strings")
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise error(f"{what} entries must be non-empty strings")
    return tuple(value)


# ---------------------------------------------------------------------------
# 1. 假身份 vs 真实调用人
# ---------------------------------------------------------------------------


class CallerMixup(ValueError):
    """One of the four caller roles was filled from the wrong place."""


@dataclass(frozen=True)
class EntranceId:
    """展示入口: the MCP facade / panel a person sees."""

    name: str

    def __post_init__(self) -> None:
        _require_text(self.name, "entrance.name", CallerMixup)


@dataclass(frozen=True)
class HostId:
    """调用宿主: the process that actually runs the request (dsh, bb6, ...)."""

    name: str

    def __post_init__(self) -> None:
        _require_text(self.name, "host.name", CallerMixup)


@dataclass(frozen=True)
class Authorizer:
    """授权主体: the person or bot whose permission was checked.

    Instances are produced by the host-side binder (:func:`bind_caller`) from a
    :class:`~xys_superagent.core.types.Policy`; they are never parsed out of a
    ticket body or a model answer.
    """

    subject: str
    kind: str = PERSON

    def __post_init__(self) -> None:
        _require_text(self.subject, "authorizer.subject", CallerMixup)
        if self.kind not in ACTOR_KINDS:
            raise CallerMixup(
                f"authorizer.kind must be one of {sorted(ACTOR_KINDS)}, "
                f"got {self.kind!r}"
            )


@dataclass(frozen=True)
class TaskScope:
    """任务范围: the workspace/project the authorisation covers."""

    workspace: str
    project: str = ""

    def __post_init__(self) -> None:
        _require_text(self.workspace, "scope.workspace", CallerMixup)
        if not isinstance(self.project, str):
            raise CallerMixup("scope.project must be a string")


@dataclass(frozen=True)
class CallerIdentity:
    """The four caller roles, side by side and separately typed.

    The type checks in ``__post_init__`` are the boundary: putting the display
    entrance (or a raw string) into the ``authorizer`` slot is refused here,
    not fixed later by a comment or a prompt.
    """

    entrance: EntranceId
    host: HostId
    authorizer: Authorizer
    scope: TaskScope

    def __post_init__(self) -> None:
        if not isinstance(self.entrance, EntranceId):
            raise CallerMixup(
                "caller.entrance must be an EntranceId; the display name is "
                "not an authorisation subject"
            )
        if not isinstance(self.host, HostId):
            raise CallerMixup("caller.host must be a HostId bound by the host")
        if not isinstance(self.authorizer, Authorizer):
            raise CallerMixup(
                "caller.authorizer must be host-bound; a display entrance or "
                "a model-filled string cannot authorise a request"
            )
        if not isinstance(self.scope, TaskScope):
            raise CallerMixup("caller.scope must be a TaskScope")

    @property
    def display(self) -> str:
        return self.entrance.name

    def to_dict(self) -> dict[str, Any]:
        return {
            "display": self.entrance.name,
            "host": self.host.name,
            "authorizer": self.authorizer.subject,
            "authorizer_kind": self.authorizer.kind,
            "scope": self.scope.workspace,
            "project": self.scope.project,
        }


def bind_caller(
    entrance: EntranceId,
    host: HostId,
    authorizer: Authorizer,
    scope: TaskScope,
    *,
    policy: Policy | None = None,
) -> CallerIdentity:
    """Bind the four roles, optionally checking the authorizer against policy.

    ``policy`` is the team's authorisation table.  When it is given, the
    authorizer must be one of its people or bots; a subject that is merely
    *displayed* by the entrance is refused.  When it is omitted the caller is
    still type-checked, so the mixture is rejected either way.
    """

    identity = CallerIdentity(
        entrance=entrance, host=host, authorizer=authorizer, scope=scope
    )
    if policy is not None:
        allowed = (
            policy.allowed_people
            if authorizer.kind == PERSON
            else policy.allowed_bots
        )
        if authorizer.subject not in allowed:
            raise CallerMixup(
                f"authorizer {authorizer.subject!r} ({authorizer.kind}) is not "
                "granted by the policy; a display entrance cannot impersonate one"
            )
    return identity


# ---------------------------------------------------------------------------
# 2. 工作流 vs 一次执行
# ---------------------------------------------------------------------------


class WorkflowMixup(ValueError):
    """A run, a spec or an attempt was used in another one's place."""


@dataclass(frozen=True)
class WorkflowSpec:
    """工作流: the immutable definition one or more runs are executed from."""

    workflow_id: str
    revision: int
    nodes: tuple[str, ...]
    spec_digest: str

    def __post_init__(self) -> None:
        _require_text(self.workflow_id, "workflow.workflow_id", WorkflowMixup)
        if int(self.revision) < 1:
            raise WorkflowMixup("workflow.revision must be >= 1")
        nodes = _text_tuple(self.nodes, "workflow.nodes", WorkflowMixup)
        if not nodes:
            raise WorkflowMixup("workflow.nodes must contain at least one node")
        if len(set(nodes)) != len(nodes):
            raise WorkflowMixup("workflow.nodes must be unique")
        object.__setattr__(self, "nodes", nodes)
        _require_text(self.spec_digest, "workflow.spec_digest", WorkflowMixup)

    def has_node(self, node_id: str) -> bool:
        return node_id in self.nodes

    @classmethod
    def from_graph(cls, graph: Any) -> "WorkflowSpec":
        """Project the existing :class:`~xys_superagent.core.graph.Graph`.

        ``Graph`` already is the static definition (the review's "一个真实可用
        的图"), so the adapter refuses an invalid graph and copies its id,
        revision, node ids and digest.  It does not start anything.
        """

        graph.ensure_valid()
        return cls(
            workflow_id=str(graph.ticket_id),
            revision=int(graph.graph_revision),
            nodes=tuple(node.node_id for node in graph.nodes),
            spec_digest=graph.spec_digest,
        )


@dataclass(frozen=True)
class NodeAttempt:
    """一次尝试: one execution of one node inside exactly one run."""

    run_id: str
    node_id: str
    attempt_no: int
    assignment: str = ""
    started_at: float = 0.0

    def __post_init__(self) -> None:
        _require_text(self.run_id, "attempt.run_id", WorkflowMixup)
        _require_text(self.node_id, "attempt.node_id", WorkflowMixup)
        if int(self.attempt_no) < 1:
            raise WorkflowMixup("attempt.attempt_no must be >= 1")
        if not isinstance(self.assignment, str):
            raise WorkflowMixup("attempt.assignment must be a string")
        if not isinstance(self.started_at, (int, float)):
            raise WorkflowMixup("attempt.started_at must be a number")


@dataclass
class WorkflowRun:
    """一次执行: one run of one spec.  A retry adds an attempt, not a run."""

    run_id: str
    spec: WorkflowSpec
    started_at: float = 0.0
    attempts: list[NodeAttempt] = field(default_factory=list)
    #: Optional link to a ticket.  A daily report run does not have to become a
    #: ticket just because it is scheduled; when a person does pick it up, the
    #: link is recorded here, not inferred from the schedule.
    ticket_id: str = ""

    def __post_init__(self) -> None:
        _require_text(self.run_id, "run.run_id", WorkflowMixup)
        if not isinstance(self.spec, WorkflowSpec):
            raise WorkflowMixup(
                "run.spec must be a WorkflowSpec; a Graph, a run or an attempt "
                "is not the definition"
            )
        if not isinstance(self.ticket_id, str):
            raise WorkflowMixup("run.ticket_id must be a string (empty means unlinked)")

    @property
    def spec_digest(self) -> str:
        return self.spec.spec_digest

    def attempts_for(self, node_id: str) -> tuple[NodeAttempt, ...]:
        return tuple(
            attempt for attempt in self.attempts if attempt.node_id == node_id
        )

    def next_attempt_no(self, node_id: str) -> int:
        return (
            max(
                (attempt.attempt_no for attempt in self.attempts_for(node_id)),
                default=0,
            )
            + 1
        )

    def start_attempt(
        self, node_id: str, *, assignment: str = "", at: float = 0.0
    ) -> NodeAttempt:
        """Start (or retry) one node: a new attempt number, never a rewrite."""

        if not self.spec.has_node(node_id):
            raise WorkflowMixup(
                f"node {node_id!r} is not in workflow {self.spec.workflow_id!r}"
            )
        attempt = NodeAttempt(
            run_id=self.run_id,
            node_id=node_id,
            attempt_no=self.next_attempt_no(node_id),
            assignment=assignment,
            started_at=float(at),
        )
        self.attempts.append(attempt)
        return attempt

    def retry(self, node_id: str, *, assignment: str = "", at: float = 0.0) -> NodeAttempt:
        """Retry a node.  Same run, same spec, a new :class:`NodeAttempt`."""

        return self.start_attempt(node_id, assignment=assignment, at=at)

    def record(self, attempt: NodeAttempt) -> None:
        """Fold an attempt observed elsewhere into this run, if it belongs."""

        if not isinstance(attempt, NodeAttempt):
            raise WorkflowMixup("record() takes a NodeAttempt, not a run or a spec")
        if attempt.run_id != self.run_id:
            raise WorkflowMixup(
                f"attempt {attempt.node_id!r}#{attempt.attempt_no} belongs to run "
                f"{attempt.run_id!r}, not {self.run_id!r}"
            )
        if not self.spec.has_node(attempt.node_id):
            raise WorkflowMixup(
                f"attempt node {attempt.node_id!r} is not in workflow "
                f"{self.spec.workflow_id!r}"
            )
        if any(
            existing.node_id == attempt.node_id
            and existing.attempt_no == attempt.attempt_no
            for existing in self.attempts
        ):
            raise WorkflowMixup(
                f"attempt {attempt.node_id!r}#{attempt.attempt_no} is already "
                f"recorded for run {self.run_id!r}"
            )
        self.attempts.append(attempt)


# ---------------------------------------------------------------------------
# 3. 所有内容都叫上下文
# ---------------------------------------------------------------------------


class ContextMixup(ValueError):
    """One context scope was used where another one was meant."""


class ContextScope(str, Enum):
    """The four scopes; they are never merged into one "context" bag."""

    USER_PREFERENCE = "user_preference"
    PROJECT_RULE = "project_rule"
    TASK_CHECKPOINT = "task_checkpoint"
    TRANSIENT_SESSION = "transient_session"


#: A context item is data.  A permission that travels with it is exactly the
#: "上下文继承不自动继承权限" failure, so those keys are refused at the door.
_PERMISSION_KEYS = frozenset(
    {
        "permission",
        "permissions",
        "allowed_actions",
        "allowed_people",
        "allowed_bots",
        "can_use",
        "authorize",
        "authorization",
        "mandate",
    }
)


@dataclass(frozen=True)
class ContextItem:
    scope: ContextScope
    key: str
    value: str
    source: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.scope, ContextScope):
            raise ContextMixup(
                f"context.scope must be one of {[s.value for s in ContextScope]}, "
                f"got {self.scope!r}"
            )
        _require_text(self.key, "context.key", ContextMixup)
        _require_text(self.value, "context.value", ContextMixup)
        if not isinstance(self.source, str):
            raise ContextMixup("context.source must be a string")
        if self.key.strip().lower() in _PERMISSION_KEYS:
            raise ContextMixup(
                f"context key {self.key!r} carries a permission; context "
                "inheritance never grants permission"
            )


@dataclass
class ContextPack:
    """Four separately addressable context groups."""

    items: list[ContextItem] = field(default_factory=list)

    def add(self, item: ContextItem) -> None:
        if not isinstance(item, ContextItem):
            raise ContextMixup(
                "context.add() takes a ContextItem; one untyped bag is what "
                "the review tells us to stop doing"
            )
        if any(
            existing.scope is item.scope and existing.key == item.key
            for existing in self.items
        ):
            raise ContextMixup(
                f"duplicate context key {item.key!r} in scope {item.scope.value}"
            )
        self.items.append(item)

    def of(self, scope: ContextScope) -> tuple[ContextItem, ...]:
        if not isinstance(scope, ContextScope):
            raise ContextMixup(f"unknown context scope: {scope!r}")
        return tuple(item for item in self.items if item.scope is scope)

    def scopes(self) -> frozenset[ContextScope]:
        return frozenset(item.scope for item in self.items)

    def counts(self) -> dict[str, int]:
        return {scope.value: len(self.of(scope)) for scope in ContextScope}


def require_checkpoint(item: ContextItem) -> ContextItem:
    """Return ``item`` only if it is a task checkpoint.

    ``dsh`` rebuilds a session from checkpoints; a user preference, a project
    rule or a transient session message is not one, so reusing it as a
    checkpoint is refused instead of silently inherited.
    """

    if not isinstance(item, ContextItem):
        raise ContextMixup("a checkpoint must be a ContextItem")
    if item.scope is not ContextScope.TASK_CHECKPOINT:
        raise ContextMixup(
            f"context item {item.key!r} is {item.scope.value}, not a task "
            "checkpoint; only checkpoints may be inherited across a rebuild"
        )
    return item


def checkpoints_for_rebuild(pack: ContextPack) -> ContextPack:
    """The only part of ``pack`` a rebuilt session may take."""

    if not isinstance(pack, ContextPack):
        raise ContextMixup("a rebuild reads a ContextPack")
    rebuilt = ContextPack()
    for item in pack.items:
        if item.scope is ContextScope.TASK_CHECKPOINT:
            rebuilt.add(item)
    return rebuilt


# ---------------------------------------------------------------------------
# 4. 能力说明与实际实现
# ---------------------------------------------------------------------------


class CapabilityMixup(ValueError):
    """A contract, a provider and a usage method were confused."""


def _effect_set(value: Any, what: str) -> frozenset[str]:
    if isinstance(value, str) or not isinstance(value, (list, tuple, set, frozenset)):
        raise CapabilityMixup(f"{what} must be a collection of side-effect names")
    effects = frozenset(value)
    for effect in effects:
        if not isinstance(effect, str) or not effect.strip():
            raise CapabilityMixup(f"{what} entries must be non-empty strings")
    return effects


@dataclass(frozen=True)
class CapabilityContract:
    """能力契约: what may be called and what it promises, without an impl."""

    capability_id: str
    inputs: tuple[str, ...] = ()
    outputs: tuple[str, ...] = ()
    side_effects: frozenset[str] = frozenset()
    version: str = "1"
    #: Tool ids this capability composes (a Skill can combine several tools).
    #: Composition is part of the contract, not of one provider's adapter.
    composes: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _require_text(self.capability_id, "contract.capability_id", CapabilityMixup)
        object.__setattr__(
            self, "inputs", _text_tuple(self.inputs, "contract.inputs", CapabilityMixup)
        )
        composes = _text_tuple(self.composes, "contract.composes", CapabilityMixup)
        if len(set(composes)) != len(composes):
            raise CapabilityMixup("contract.composes must not repeat a tool id")
        object.__setattr__(self, "composes", composes)
        object.__setattr__(
            self,
            "outputs",
            _text_tuple(self.outputs, "contract.outputs", CapabilityMixup),
        )
        object.__setattr__(
            self,
            "side_effects",
            _effect_set(self.side_effects, "contract.side_effects"),
        )
        _require_text(self.version, "contract.version", CapabilityMixup)

    @classmethod
    def from_capability(
        cls, capability: Any, *, side_effects: Iterable[str]
    ) -> "CapabilityContract":
        """Project the static capability table entry (A11 publishing absent).

        ``capabilities.toml`` has no side-effect column, so the projection
        requires the caller to declare them.  Guessing "read" here would make
        the substitution check below meaningless.
        """

        return cls(
            capability_id=str(capability.id),
            inputs=tuple(capability.inputs),
            outputs=tuple(capability.outputs),
            side_effects=_effect_set(tuple(side_effects), "contract.side_effects"),
            version="1",
        )


@dataclass(frozen=True)
class Provider:
    """提供者绑定: one concrete local or remote implementation of a contract."""

    provider_id: str
    adapter: str
    host: str
    supported_versions: tuple[str, ...]
    inputs: tuple[str, ...]
    outputs: tuple[str, ...]
    side_effects: frozenset[str]
    data_scope: str = "local"
    healthy: bool = True

    def __post_init__(self) -> None:
        _require_text(self.provider_id, "provider.provider_id", CapabilityMixup)
        _require_text(self.adapter, "provider.adapter", CapabilityMixup)
        _require_text(self.host, "provider.host", CapabilityMixup)
        object.__setattr__(
            self,
            "supported_versions",
            _text_tuple(
                self.supported_versions, "provider.supported_versions", CapabilityMixup
            ),
        )
        object.__setattr__(
            self, "inputs", _text_tuple(self.inputs, "provider.inputs", CapabilityMixup)
        )
        object.__setattr__(
            self,
            "outputs",
            _text_tuple(self.outputs, "provider.outputs", CapabilityMixup),
        )
        object.__setattr__(
            self,
            "side_effects",
            _effect_set(self.side_effects, "provider.side_effects"),
        )
        _require_text(self.data_scope, "provider.data_scope", CapabilityMixup)

    def supports(self, contract: CapabilityContract) -> bool:
        return contract.version in self.supported_versions


@dataclass(frozen=True)
class UsageMethod:
    """使用方法: how a caller asks for one contract through one provider."""

    method_id: str
    contract_id: str
    provider_id: str
    instructions: str = ""

    def __post_init__(self) -> None:
        _require_text(self.method_id, "method.method_id", CapabilityMixup)
        _require_text(self.contract_id, "method.contract_id", CapabilityMixup)
        _require_text(self.provider_id, "method.provider_id", CapabilityMixup)
        if not isinstance(self.instructions, str):
            raise CapabilityMixup("method.instructions must be a string")


@dataclass(frozen=True)
class ProviderBinding:
    """A contract proved to be served by one provider through one method."""

    contract: CapabilityContract
    provider: Provider
    method: UsageMethod

    def to_dict(self) -> dict[str, Any]:
        return {
            "capability_id": self.contract.capability_id,
            "version": self.contract.version,
            "provider_id": self.provider.provider_id,
            "method_id": self.method.method_id,
            "side_effects": sorted(self.contract.side_effects),
        }


def bind_provider(
    contract: CapabilityContract,
    provider: Provider,
    method: UsageMethod,
) -> ProviderBinding:
    """Bind a contract to an implementation, refusing incompatible ones.

    The three objects are checked by type first (a ``Provider`` is not a
    contract), then by content: the method must name this contract and this
    provider, the provider must support the contract version, and its declared
    inputs, outputs and side effects must match the contract exactly.  A
    provider that does more than the contract says is wider authority, not a
    compatible substitute.
    """

    if not isinstance(contract, CapabilityContract):
        raise CapabilityMixup(
            "bind_provider() needs a CapabilityContract; a Provider is an "
            "implementation, not the capability description"
        )
    if not isinstance(provider, Provider):
        raise CapabilityMixup(
            "bind_provider() needs a Provider; a contract is not an implementation"
        )
    if not isinstance(method, UsageMethod):
        raise CapabilityMixup("bind_provider() needs a UsageMethod")
    if method.contract_id != contract.capability_id:
        raise CapabilityMixup(
            f"method {method.method_id!r} uses contract {method.contract_id!r}, "
            f"not {contract.capability_id!r}"
        )
    if method.provider_id != provider.provider_id:
        raise CapabilityMixup(
            f"method {method.method_id!r} names provider {method.provider_id!r}, "
            f"not {provider.provider_id!r}"
        )
    if not provider.supports(contract):
        raise CapabilityMixup(
            f"provider {provider.provider_id!r} does not support contract "
            f"version {contract.version!r}"
        )
    if not provider.healthy:
        raise CapabilityMixup(f"provider {provider.provider_id!r} is not healthy")
    if provider.inputs != contract.inputs:
        raise CapabilityMixup(
            f"provider {provider.provider_id!r} inputs {provider.inputs!r} do not "
            f"match contract {contract.inputs!r}"
        )
    if provider.outputs != contract.outputs:
        raise CapabilityMixup(
            f"provider {provider.provider_id!r} outputs {provider.outputs!r} do not "
            f"match contract {contract.outputs!r}"
        )
    if provider.side_effects != contract.side_effects:
        raise CapabilityMixup(
            f"provider {provider.provider_id!r} side effects "
            f"{sorted(provider.side_effects)} do not match contract "
            f"{sorted(contract.side_effects)}; substitution is only allowed "
            "when inputs, outputs and side effects are compatible"
        )
    return ProviderBinding(contract=contract, provider=provider, method=method)


def substitute(
    binding: ProviderBinding,
    provider: Provider,
    method: UsageMethod,
) -> ProviderBinding:
    """Replace the implementation of a binding, keeping the same contract."""

    if not isinstance(binding, ProviderBinding):
        raise CapabilityMixup("substitute() needs an existing ProviderBinding")
    return bind_provider(binding.contract, provider, method)


# ---------------------------------------------------------------------------
# 5. 脚本成功与用户结果
# ---------------------------------------------------------------------------


class OutcomeMixup(ValueError):
    """A script fact, an executed effect and a user result were conflated."""


@dataclass(frozen=True)
class Observation:
    """观测事实: what one collector saw (e.g. "the mail exists")."""

    observation_id: str
    what: str
    source: str
    at: float = 0.0

    def __post_init__(self) -> None:
        _require_text(self.observation_id, "observation.observation_id", OutcomeMixup)
        _require_text(self.what, "observation.what", OutcomeMixup)
        _require_text(self.source, "observation.source", OutcomeMixup)


@dataclass(frozen=True)
class ExecutedEffect:
    """已执行效果: what was attempted on a real channel, and whether it landed."""

    effect_id: str
    what: str
    channel: str
    accepted: bool = False
    note: str = ""
    at: float = 0.0

    def __post_init__(self) -> None:
        _require_text(self.effect_id, "effect.effect_id", OutcomeMixup)
        _require_text(self.what, "effect.what", OutcomeMixup)
        _require_text(self.channel, "effect.channel", OutcomeMixup)
        if not isinstance(self.accepted, bool):
            raise OutcomeMixup("effect.accepted must be a bool")
        if not isinstance(self.note, str):
            raise OutcomeMixup("effect.note must be a string")


@dataclass(frozen=True)
class AcceptanceEvidence:
    """验收证据: a named verifier, an executed effect, and the user's result."""

    acceptance_id: str
    effect_id: str
    verified_by: str
    result: str
    at: float = 0.0

    def __post_init__(self) -> None:
        _require_text(self.acceptance_id, "acceptance.acceptance_id", OutcomeMixup)
        _require_text(self.effect_id, "acceptance.effect_id", OutcomeMixup)
        _require_text(self.verified_by, "acceptance.verified_by", OutcomeMixup)
        _require_text(self.result, "acceptance.result", OutcomeMixup)


@dataclass
class OutcomeLedger:
    """Three separate records: observations, effects, acceptance.

    Re-collecting on a retry is a data bug (the same mail counted twice), so
    :meth:`observe` is idempotent by ``observation_id`` while
    :meth:`execute` only ever touches the effect table.
    """

    observations: dict[str, Observation] = field(default_factory=dict)
    effects: dict[str, ExecutedEffect] = field(default_factory=dict)
    acceptances: dict[str, AcceptanceEvidence] = field(default_factory=dict)

    def observe(self, observation: Observation) -> bool:
        """Record an observation once.  ``False`` means it was already there."""

        if not isinstance(observation, Observation):
            raise OutcomeMixup("observe() takes an Observation, not a result")
        if observation.observation_id in self.observations:
            return False
        self.observations[observation.observation_id] = observation
        return True

    def execute(self, effect: ExecutedEffect) -> None:
        """Record an executed effect; a retry replaces the attempt's outcome."""

        if not isinstance(effect, ExecutedEffect):
            raise OutcomeMixup(
                "execute() takes an ExecutedEffect; an Observation is what was "
                "seen, not what was done"
            )
        self.effects[effect.effect_id] = effect

    def accept(
        self,
        effect: ExecutedEffect,
        *,
        verified_by: str,
        result: str,
        acceptance_id: str = "",
        at: float = 0.0,
    ) -> AcceptanceEvidence:
        """Record acceptance only after the channel accepted and someone verified.

        A script exit code or an :class:`Observation` is never enough: the
        effect must have been executed, the channel must have accepted it, and
        a named verifier must state the user-visible result.
        """

        if isinstance(effect, Observation):
            raise OutcomeMixup(
                "acceptance needs an ExecutedEffect; an Observation (or a "
                "successful script) is not the user's result"
            )
        if not isinstance(effect, ExecutedEffect):
            raise OutcomeMixup("acceptance needs an ExecutedEffect")
        if effect.effect_id not in self.effects:
            raise OutcomeMixup(
                f"effect {effect.effect_id!r} was never executed by this ledger"
            )
        if not self.effects[effect.effect_id].accepted:
            raise OutcomeMixup(
                f"channel did not accept effect {effect.effect_id!r}; there is "
                "no executed effect to accept yet"
            )
        evidence = AcceptanceEvidence(
            acceptance_id=acceptance_id or f"acc:{effect.effect_id}",
            effect_id=effect.effect_id,
            verified_by=verified_by,
            result=result,
            at=float(at),
        )
        self.acceptances[evidence.acceptance_id] = evidence
        return evidence

    def counts(self) -> dict[str, int]:
        return {
            "observations": len(self.observations),
            "effects": len(self.effects),
            "acceptances": len(self.acceptances),
        }


__all__ = [
    "AcceptanceEvidence",
    "Authorizer",
    "CallerIdentity",
    "CallerMixup",
    "CapabilityContract",
    "CapabilityMixup",
    "ContextItem",
    "ContextMixup",
    "ContextPack",
    "ContextScope",
    "EntranceId",
    "ExecutedEffect",
    "HostId",
    "NodeAttempt",
    "Observation",
    "OutcomeLedger",
    "OutcomeMixup",
    "Provider",
    "ProviderBinding",
    "TaskScope",
    "UsageMethod",
    "WorkflowMixup",
    "WorkflowRun",
    "WorkflowSpec",
    "bind_caller",
    "bind_provider",
    "checkpoints_for_rebuild",
    "require_checkpoint",
    "substitute",
]
