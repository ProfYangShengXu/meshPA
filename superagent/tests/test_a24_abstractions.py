"""A24: the five concept pairs of review §17.4, each with a negative test.

The ticket asks for two things per pair: an independent type/field in the code,
and a test that proves *the mixture is refused*.  The negative test in each
section is the interesting one; the positive test only shows the split is
usable, not merely a renamed string.

Dependency note: A11 (skill publishing §17.1-§17.3) is not in this tree, so the
publishing side of pair 4 stays unconnected.  A17 (identity map) is present,
but pair 1 tests the request-level roles, not a resolved cluster.
"""

from __future__ import annotations

import pytest

from xys_superagent.core.abstractions import (
    AcceptanceEvidence,
    Authorizer,
    CallerIdentity,
    CallerMixup,
    CapabilityContract,
    CapabilityMixup,
    ContextItem,
    ContextMixup,
    ContextPack,
    ContextScope,
    EntranceId,
    ExecutedEffect,
    HostId,
    NodeAttempt,
    Observation,
    OutcomeLedger,
    OutcomeMixup,
    Provider,
    TaskScope,
    UsageMethod,
    WorkflowMixup,
    WorkflowRun,
    WorkflowSpec,
    bind_caller,
    bind_provider,
    checkpoints_for_rebuild,
    require_checkpoint,
    substitute,
)
from xys_superagent.core.capabilities import Capability
from xys_superagent.core.graph import Graph, Node
from xys_superagent.core.types import BOT, PERSON, Policy


# -- 1. 假身份 vs 真实调用人 ------------------------------------------------


def test_caller_identity_keeps_four_roles_apart() -> None:
    policy = Policy(
        allowed_people=frozenset({"alice"}), allowed_bots=frozenset({"dsh"})
    )
    identity = bind_caller(
        EntranceId("mcp:superagent"),
        HostId("dsh"),
        Authorizer("alice", PERSON),
        TaskScope("repo", "project-a"),
        policy=policy,
    )
    assert identity.display == "mcp:superagent"
    assert identity.host.name == "dsh"
    assert identity.authorizer.subject == "alice"
    assert identity.authorizer.kind == PERSON
    assert identity.scope.workspace == "repo"
    assert identity.to_dict() == {
        "display": "mcp:superagent",
        "host": "dsh",
        "authorizer": "alice",
        "authorizer_kind": PERSON,
        "scope": "repo",
        "project": "project-a",
    }


def test_display_entrance_cannot_be_the_authorizer() -> None:
    # The MCP facade name is what a person sees; it must not become the subject
    # whose permission and cost are recorded.
    with pytest.raises(CallerMixup, match="host-bound|authorizer"):
        CallerIdentity(
            entrance=EntranceId("mcp:superagent"),
            host=HostId("dsh"),
            authorizer=EntranceId("mcp:superagent"),
            scope=TaskScope("repo"),
        )


def test_model_string_and_unlisted_subject_cannot_authorize() -> None:
    # A model-filled string has no provenance, so it is not an Authorizer.
    with pytest.raises(CallerMixup):
        CallerIdentity(
            entrance=EntranceId("mcp:superagent"),
            host=HostId("dsh"),
            authorizer="alice",  # type: ignore[arg-type]
            scope=TaskScope("repo"),
        )
    policy = Policy(allowed_people=frozenset({"alice"}), allowed_bots=frozenset({"dsh"}))
    with pytest.raises(CallerMixup, match="not granted"):
        bind_caller(
            EntranceId("mcp:superagent"),
            HostId("dsh"),
            Authorizer("mallory", PERSON),
            TaskScope("repo"),
            policy=policy,
        )
    assert Authorizer("dsh", BOT).kind == BOT


# -- 2. 工作流 vs 一次执行 --------------------------------------------------


def _graph() -> Graph:
    return Graph(
        ticket_id="T1",
        nodes=(
            Node(node_id="collect"),
            Node(node_id="publish", depends_on=("collect",), outputs=("report",)),
        ),
    )


def test_workflow_run_pins_spec_and_retry_adds_attempt() -> None:
    spec = WorkflowSpec.from_graph(_graph())
    run = WorkflowRun(
        run_id="run-1", spec=spec, started_at=1.0, ticket_id="T1"
    )
    first = run.start_attempt("collect", assignment="a1", at=2.0)
    retry = run.retry("collect", assignment="a2", at=3.0)

    assert (first.attempt_no, retry.attempt_no) == (1, 2)
    assert run.spec is spec
    assert run.spec_digest == spec.spec_digest == _graph().spec_digest
    assert run.ticket_id == "T1"

    # The next day is another run of the same spec, not a retry of this one.
    next_day = WorkflowRun(run_id="run-2", spec=spec, started_at=4.0)
    next_day.start_attempt("collect", assignment="a3", at=5.0)
    assert len(run.attempts_for("collect")) == 2
    assert len(next_day.attempts_for("collect")) == 1
    # Scheduling alone does not create a ticket; the link is optional.
    assert next_day.ticket_id == ""


def test_historical_run_keeps_the_spec_it_started_with() -> None:
    v1 = WorkflowSpec.from_graph(_graph())
    old = WorkflowRun(run_id="run-old", spec=v1, started_at=1.0, ticket_id="T1")
    v2_graph = Graph(
        ticket_id="T1", nodes=_graph().nodes, graph_revision=2
    )
    v2 = WorkflowSpec.from_graph(v2_graph)
    new = WorkflowRun(run_id="run-new", spec=v2, started_at=2.0)

    assert old.spec is v1
    assert old.spec_digest == v1.spec_digest
    assert new.spec_digest == v2.spec_digest != old.spec_digest


def test_attempt_from_another_run_is_refused() -> None:
    spec = WorkflowSpec.from_graph(_graph())
    run_a = WorkflowRun(run_id="run-a", spec=spec)
    run_b = WorkflowRun(run_id="run-b", spec=spec)
    foreign = run_b.start_attempt("collect")

    with pytest.raises(WorkflowMixup, match="belongs to run"):
        run_a.record(foreign)
    with pytest.raises(WorkflowMixup, match="not in workflow"):
        run_a.start_attempt("no-such-node")
    with pytest.raises(WorkflowMixup, match="not in workflow"):
        run_a.record(NodeAttempt(run_id="run-a", node_id="ghost", attempt_no=1))
    # A Graph is the definition, not a run's pinned spec.
    with pytest.raises(WorkflowMixup, match="WorkflowSpec"):
        WorkflowRun(run_id="run-c", spec=_graph())  # type: ignore[arg-type]
    # An attempt is not a workflow run.
    with pytest.raises(WorkflowMixup):
        WorkflowRun(run_id="run-d", spec=first_attempt())  # type: ignore[arg-type]


def first_attempt() -> NodeAttempt:
    return NodeAttempt(run_id="run-x", node_id="collect", attempt_no=1)


# -- 3. 上下文四分 ----------------------------------------------------------


def test_four_context_scopes_stay_separate() -> None:
    assert {scope.value for scope in ContextScope} == {
        "user_preference",
        "project_rule",
        "task_checkpoint",
        "transient_session",
    }
    pack = ContextPack()
    pack.add(ContextItem(ContextScope.USER_PREFERENCE, "tone", "concise"))
    pack.add(ContextItem(ContextScope.PROJECT_RULE, "tests", "pytest -q"))
    pack.add(ContextItem(ContextScope.TASK_CHECKPOINT, "cursor", "T1:r2"))
    pack.add(ContextItem(ContextScope.TRANSIENT_SESSION, "last_msg", "hi"))

    assert pack.counts() == {
        "user_preference": 1,
        "project_rule": 1,
        "task_checkpoint": 1,
        "transient_session": 1,
    }
    rebuilt = checkpoints_for_rebuild(pack)
    assert [item.key for item in rebuilt.items] == ["cursor"]
    assert rebuilt.scopes() == frozenset({ContextScope.TASK_CHECKPOINT})


def test_non_checkpoint_and_permission_cannot_be_inherited() -> None:
    # A user preference is not a checkpoint; a rebuilt session may not take it.
    with pytest.raises(ContextMixup, match="not a task checkpoint"):
        require_checkpoint(ContextItem(ContextScope.USER_PREFERENCE, "tone", "concise"))
    # Inheriting context never inherits permission.
    with pytest.raises(ContextMixup, match="permission"):
        ContextItem(ContextScope.PROJECT_RULE, "allowed_actions", "write")
    # One untyped context bag is exactly what the review tells us to stop.
    with pytest.raises(ContextMixup, match="ContextItem"):
        ContextPack().add("just a string")  # type: ignore[arg-type]
    with pytest.raises(ContextMixup):
        ContextItem("user_preference", "tone", "concise")  # type: ignore[arg-type]
    pack = ContextPack()
    pack.add(ContextItem(ContextScope.TASK_CHECKPOINT, "cursor", "T1:r2"))
    with pytest.raises(ContextMixup, match="duplicate"):
        pack.add(ContextItem(ContextScope.TASK_CHECKPOINT, "cursor", "T1:r3"))


# -- 4. 能力说明与实际实现 --------------------------------------------------


def _capability() -> Capability:
    return Capability.from_mapping(
        {
            "id": "mcp:search",
            "name": "search",
            "when": "need to find a capability",
            "provider": "local-index",
            "cost": "low",
            "inputs": ["query"],
            "outputs": ["hits"],
            "evidence": "pytest -q tests/test_c9_capabilities.py",
        }
    )


def _contract() -> CapabilityContract:
    return CapabilityContract.from_capability(
        _capability(), side_effects=frozenset({"read"})
    )


def _provider(provider_id: str, host: str, **overrides: object) -> Provider:
    fields: dict[str, object] = {
        "provider_id": provider_id,
        "adapter": f"adapter-{provider_id}",
        "host": host,
        "supported_versions": ("1",),
        "inputs": ("query",),
        "outputs": ("hits",),
        "side_effects": frozenset({"read"}),
    }
    fields.update(overrides)
    return Provider(**fields)  # type: ignore[arg-type]


def test_skill_contract_composes_tools_without_binding_an_impl() -> None:
    # "一个 Skill 可组合多个工具": composition belongs to the contract.  The
    # provider implements the whole composed capability, not one tool in it.
    skill = CapabilityContract(
        capability_id="skill:pa-report",
        inputs=("date",),
        outputs=("report",),
        side_effects=frozenset({"read"}),
        composes=("tool:calendar", "tool:mail"),
    )
    provider = Provider(
        "prov-skill",
        "adapter-skill",
        "dsh",
        ("1",),
        ("date",),
        ("report",),
        frozenset({"read"}),
    )
    binding = bind_provider(
        skill, provider, UsageMethod("use-skill", "skill:pa-report", "prov-skill")
    )
    assert binding.contract.composes == ("tool:calendar", "tool:mail")
    with pytest.raises(CapabilityMixup, match="repeat"):
        CapabilityContract("skill:dup", composes=("tool:a", "tool:a"))


def test_contract_and_provider_are_distinct_and_substitutable() -> None:
    contract = _contract()
    local = _provider("prov-local", "dsh")
    remote = _provider("prov-remote", "bb6")
    local_method = UsageMethod("use-local", "mcp:search", "prov-local", "call in-process")
    binding = bind_provider(contract, local, local_method)
    assert binding.contract.capability_id == "mcp:search"
    assert binding.provider.host == "dsh"

    remote_method = UsageMethod(
        "use-remote", "mcp:search", "prov-remote", "call over the gateway"
    )
    switched = substitute(binding, remote, remote_method)
    assert switched.provider.provider_id == "prov-remote"
    assert switched.contract.capability_id == "mcp:search"


def test_incompatible_provider_and_contract_mixups_are_refused() -> None:
    contract = _contract()
    method = UsageMethod("use-wider", "mcp:search", "prov-wider")

    # Doing more than the contract declares is wider authority, not a substitute.
    wider = _provider("prov-wider", "dsh", side_effects=frozenset({"read", "write"}))
    with pytest.raises(CapabilityMixup, match="side effects"):
        bind_provider(contract, wider, method)

    different_inputs = _provider("prov-in", "dsh", inputs=("q",))
    with pytest.raises(CapabilityMixup, match="inputs"):
        bind_provider(
            contract,
            different_inputs,
            UsageMethod("use-in", "mcp:search", "prov-in"),
        )

    # Contract and implementation are not interchangeable arguments.
    with pytest.raises(CapabilityMixup, match="not the capability description"):
        bind_provider(wider, contract, method)  # type: ignore[arg-type]
    # The usage method may not silently point at another contract.
    with pytest.raises(CapabilityMixup, match="uses contract"):
        bind_provider(
            contract,
            _provider("prov-ok", "dsh"),
            UsageMethod("use-other", "mcp:other", "prov-ok"),
        )


# -- 5. 脚本成功 vs 用户结果 ------------------------------------------------


def test_observation_effect_and_acceptance_are_separate_records() -> None:
    ledger = OutcomeLedger()
    assert ledger.observe(Observation("obs-1", "发现邮件", "mail-scan", at=1.0)) is True
    ledger.execute(
        ExecutedEffect("eff-1", "投递到渠道", "channel-a", accepted=False, at=2.0)
    )
    with pytest.raises(OutcomeMixup, match="channel did not accept"):
        ledger.accept(ledger.effects["eff-1"], verified_by="alice", result="delivered")

    # Retrying the delivery must not count the same mail twice.
    ledger.execute(
        ExecutedEffect("eff-1", "投递到渠道", "channel-a", accepted=True, at=3.0)
    )
    assert ledger.observe(Observation("obs-1", "发现邮件", "mail-scan", at=1.0)) is False

    evidence = ledger.accept(
        ledger.effects["eff-1"], verified_by="alice", result="邮件已到收件人"
    )
    assert isinstance(evidence, AcceptanceEvidence)
    assert evidence.effect_id == "eff-1"
    assert ledger.counts() == {"observations": 1, "effects": 1, "acceptances": 1}


def test_script_success_and_unverified_effect_are_not_acceptance() -> None:
    ledger = OutcomeLedger()
    script = Observation("obs-1", "脚本 exit 0", "ci")
    ledger.observe(script)
    # A green script is an observation; it says nothing about the user's result.
    with pytest.raises(OutcomeMixup, match="Observation"):
        ledger.accept(script, verified_by="ci", result="exit 0")

    ledger.execute(ExecutedEffect("eff-1", "run", "channel", accepted=True))
    with pytest.raises(OutcomeMixup, match="non-empty"):
        ledger.accept(ledger.effects["eff-1"], verified_by="", result="ok")
    with pytest.raises(OutcomeMixup, match="never executed"):
        ledger.accept(
            ExecutedEffect("eff-2", "run", "channel", accepted=True),
            verified_by="alice",
            result="ok",
        )
