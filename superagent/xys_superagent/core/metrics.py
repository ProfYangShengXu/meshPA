"""Task-level main metric and the four MCP layers (review §1, §5.2).

Source: ``Documents/Codex/2026-12-13/new-chat/outputs/Agent系统架构评审与优化方案.md``

* §1:23 「**主指标**为每个验收通过任务消耗的人工分钟数。按任务类别分组，
  分子包括同类失败任务的人工排查时间，分母为验收通过数。没人记录人工用时
  之前，暂用人工干预次数作为替代指标。同步报告完成率、重复执行次数、总成本
  和未知成本占比，防止通过放弃困难任务改善数字。」
* §5.2:189-196 「搜索、选择、执行、交付分开测」表：
  检索 = 固定题集逐类通过率；选择 = 有可用正确候选的会话中宿主实际选对的
  比例；调用 = 按工具版本统计成功率、延迟与失败阶段，加载 Skill 单列；
  交付 = 有验收定义的委托中首次通过率与最终通过率。
* §5.2:193 「总体均值掩盖某一类退化」 → 检索必须逐类列，不能只报总分。
* §5.2:194 「MCP 返回第一名不等于模型选择」 → 选择层单独计数。
* §5.2:196 「删除失败、超时或退回样本会虚增成功率」 → 完成率分母含全部样本。

This module is pure: standard library only, no clock, no I/O, no SQLite.  The
definitions live here; ``app/metrics_report.py`` is the only place that reads
the ledger, and ``项目/中台/metrics`` stores the rendered report.

Exact arithmetic
----------------
Costs are integer micro-units (never floats).  Rates and the main metric are
:class:`~decimal.Decimal` ratios of exact counts: the report never samples and
never estimates.  ``None`` means "not computable from these inputs" and always
comes with ``not_computable``/a reason, never a fake zero -- except the
completion rate, where 0 accepted out of N is a real 0.

Two bases, never mixed
----------------------
When every task has ``human_minutes`` the main metric is minutes per accepted
task and ``substitute`` is ``False``.  When none has them, the numerator is
``human_interventions`` and the report labels it **替代指标**.  A mixture is
refused: silently adding minutes and intervention counts would be an estimate.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP
from enum import Enum
from typing import Any, Iterable

#: Bumped when a formula or a field meaning changes.  A stored snapshot names
#: the definition it was computed with, so two reports are only compared when
#: this matches.
DEFINITION_VERSION = "a20-1"

RATE_PLACES = Decimal("0.0001")
METRIC_PLACES = Decimal("0.0001")
MICROS_PER_UNIT = 1_000_000
MICRO = Decimal("0.000001")

BASIS_MINUTES = "human_minutes"
BASIS_INTERVENTIONS = "human_interventions"
METRIC_SOURCES = (
    "§1:23 主指标",
    "§5.2:189-196 检索/选择/调用/交付分开测",
)


class MetricsError(ValueError):
    """The inputs cannot produce a metric that would be honest to report."""


def _rate(numerator: int | Decimal, denominator: int) -> Decimal | None:
    if denominator <= 0:
        return None
    value = Decimal(numerator) / Decimal(denominator)
    return value.quantize(RATE_PLACES, rounding=ROUND_HALF_UP)


def _metric(numerator: Decimal, denominator: int) -> Decimal | None:
    if denominator <= 0:
        return None
    return (numerator / Decimal(denominator)).quantize(
        METRIC_PLACES, rounding=ROUND_HALF_UP
    )


def format_micros(micros: int) -> str:
    """Render exact integer micro-units as a fixed-point amount."""

    return str((Decimal(micros) / MICROS_PER_UNIT).quantize(MICRO))


def _require_text(value: Any, *, where: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise MetricsError(f"{where} must be a non-empty string")
    return value


def _require_count(value: Any, *, where: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise MetricsError(f"{where} must be an integer, got {value!r}")
    if value < 0:
        raise MetricsError(f"{where} must be >= 0, got {value}")
    return value


# -- main metric: human effort per accepted task -----------------------------


class TaskState(str, Enum):
    """How a sampled task ended.

    ``open`` is deliberately kept in the completion denominator: a task that
    is neither accepted nor failed is exactly the "abandoned difficult task"
    the review warns about.  Dropping it would make the number look better.
    """

    ACCEPTED = "accepted"
    FAILED = "failed"
    OPEN = "open"


@dataclass(frozen=True)
class TaskOutcome:
    """One ticket, reduced to the facts the main metric is allowed to use.

    ``execution_attempts`` is the number of times the task was dispatched to an
    executor (``rounds`` in the ticket ledger).  ``duplicate_executions`` is
    the excess: a task dispatched twice has one duplicate execution.  A retry
    after a failure is still a second dispatch, and the guardrail counts it --
    the review asks for execution redundancy to be visible, not explained away.
    """

    ticket_id: str
    category: str = "未分类"
    state: TaskState | str = TaskState.OPEN
    execution_attempts: int = 0
    human_interventions: int = 0
    human_minutes: Decimal | None = None
    cost_micros: int = 0
    currency: str = ""
    cost_requests: int = 0
    unknown_cost_requests: int = 0

    def __post_init__(self) -> None:
        _require_text(self.ticket_id, where="task.ticket_id")
        _require_text(self.category, where="task.category")
        try:
            state = TaskState(self.state)
        except ValueError as exc:
            raise MetricsError(f"unknown task state: {self.state!r}") from exc
        object.__setattr__(self, "state", state)
        _require_count(self.execution_attempts, where="task.execution_attempts")
        _require_count(self.human_interventions, where="task.human_interventions")
        _require_count(self.cost_micros, where="task.cost_micros")
        _require_count(self.cost_requests, where="task.cost_requests")
        _require_count(
            self.unknown_cost_requests, where="task.unknown_cost_requests"
        )
        if self.unknown_cost_requests > self.cost_requests:
            raise MetricsError(
                "task.unknown_cost_requests cannot exceed task.cost_requests"
            )
        if self.human_minutes is not None:
            if isinstance(self.human_minutes, bool) or not isinstance(
                self.human_minutes, (int, float, Decimal, str)
            ):
                raise MetricsError("task.human_minutes must be a number or None")
            try:
                minutes = Decimal(str(self.human_minutes))
            except Exception as exc:  # noqa: BLE001 - report the bad value
                raise MetricsError(
                    f"task.human_minutes is not a decimal: {self.human_minutes!r}"
                ) from exc
            if not minutes.is_finite() or minutes < 0:
                raise MetricsError("task.human_minutes must be finite and >= 0")
            object.__setattr__(self, "human_minutes", minutes)
        if self.cost_micros and not self.currency.strip():
            raise MetricsError("a known cost needs a currency")
        if not self.currency.strip():
            object.__setattr__(self, "currency", "")

    @property
    def duplicate_executions(self) -> int:
        return max(0, self.execution_attempts - 1)

    def effort(self, basis: str) -> Decimal:
        if basis == BASIS_MINUTES:
            return self.human_minutes or Decimal(0)
        return Decimal(self.human_interventions)


@dataclass(frozen=True)
class CategoryMetric:
    """One task category: numerator, denominator and the quotient."""

    category: str
    tasks: int
    accepted: int
    failed: int
    open: int
    completion_rate: Decimal | None
    numerator: Decimal
    denominator: int
    value: Decimal | None
    duplicate_executions: int
    human_interventions: int
    human_minutes: Decimal | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "category": self.category,
            "tasks": self.tasks,
            "accepted": self.accepted,
            "failed": self.failed,
            "open": self.open,
            "completion_rate": _text(self.completion_rate),
            "numerator": str(self.numerator),
            "denominator": self.denominator,
            "value": _text(self.value),
            "duplicate_executions": self.duplicate_executions,
            "human_interventions": self.human_interventions,
            "human_minutes": _text(self.human_minutes),
        }


@dataclass(frozen=True)
class CurrencyTotal:
    currency: str
    amount_micros: int
    requests: int

    @property
    def amount(self) -> Decimal:
        return (Decimal(self.amount_micros) / MICROS_PER_UNIT).quantize(MICRO)


@dataclass(frozen=True)
class TaskMetrics:
    """The main metric plus the guardrails from §1:23."""

    basis: str
    substitute: bool
    definition_version: str
    tasks: int
    accepted: int
    failed: int
    open: int
    completion_rate: Decimal | None
    settled_completion_rate: Decimal | None
    numerator: Decimal
    denominator: int
    value: Decimal | None
    duplicate_executions: int
    duplicate_tickets: int
    human_interventions: int
    human_minutes: Decimal | None
    costs: tuple[CurrencyTotal, ...]
    requests: int
    unknown_cost_requests: int
    unknown_cost_ratio: Decimal | None
    per_category: tuple[CategoryMetric, ...]
    not_computable: str = ""
    metric_sources: tuple[str, ...] = METRIC_SOURCES

    @property
    def basis_label(self) -> str:
        if self.basis == BASIS_MINUTES:
            return "人工分钟"
        return "人工干预次数（替代指标）"

    def to_dict(self) -> dict[str, Any]:
        return {
            "definition_version": self.definition_version,
            "basis": self.basis,
            "basis_label": self.basis_label,
            "substitute_indicator": self.substitute,
            "tasks": self.tasks,
            "accepted": self.accepted,
            "failed": self.failed,
            "open": self.open,
            "completion_rate": _text(self.completion_rate),
            "settled_completion_rate": _text(self.settled_completion_rate),
            "numerator": str(self.numerator),
            "denominator": self.denominator,
            "value": _text(self.value),
            "duplicate_executions": self.duplicate_executions,
            "duplicate_tickets": self.duplicate_tickets,
            "human_interventions": self.human_interventions,
            "human_minutes": _text(self.human_minutes),
            "costs": [
                {
                    "currency": item.currency,
                    "amount": str(item.amount),
                    "amount_micros": item.amount_micros,
                    "requests": item.requests,
                }
                for item in self.costs
            ],
            "requests": self.requests,
            "unknown_cost_requests": self.unknown_cost_requests,
            "unknown_cost_ratio": _text(self.unknown_cost_ratio),
            "not_computable": self.not_computable,
            "per_category": [item.to_dict() for item in self.per_category],
            "metric_sources": list(self.metric_sources),
        }


def _text(value: Decimal | None) -> str | None:
    return None if value is None else str(value)


def build_task_metrics(outcomes: Iterable[TaskOutcome]) -> TaskMetrics:
    """Compute the main metric and its guardrails from task outcomes.

    The numerator of one category is the effort of **every** task in that
    category -- accepted, failed and still open -- because the review puts
    same-class failure diagnosis into the numerator.  The denominator is the
    number of accepted tasks.  A category with no accepted task has
    ``value=None`` and an explicit reason; it is not reported as 0 or ∞.
    """

    tasks = list(outcomes)
    for task in tasks:
        if not isinstance(task, TaskOutcome):
            raise MetricsError(
                f"expected TaskOutcome, got {type(task).__name__}"
            )

    with_minutes = [task for task in tasks if task.human_minutes is not None]
    if with_minutes and len(with_minutes) != len(tasks):
        raise MetricsError(
            "some tasks have human_minutes and some do not; mixing recorded "
            "minutes with the intervention substitute would be an estimate"
        )
    basis = BASIS_MINUTES if with_minutes else BASIS_INTERVENTIONS

    seen: set[str] = set()
    for task in tasks:
        if task.ticket_id in seen:
            raise MetricsError(f"duplicate ticket in the sample: {task.ticket_id}")
        seen.add(task.ticket_id)

    categories: dict[str, list[TaskOutcome]] = {}
    for task in tasks:
        categories.setdefault(task.category, []).append(task)

    per_category: list[CategoryMetric] = []
    total_numerator = Decimal(0)
    accepted_total = failed_total = open_total = 0
    duplicates_total = duplicate_tickets = interventions_total = 0
    minutes_total = Decimal(0) if basis == BASIS_MINUTES else None
    for category in sorted(categories):
        group = categories[category]
        accepted = sum(1 for task in group if task.state == TaskState.ACCEPTED)
        failed = sum(1 for task in group if task.state == TaskState.FAILED)
        still_open = sum(1 for task in group if task.state == TaskState.OPEN)
        numerator = sum((task.effort(basis) for task in group), Decimal(0))
        duplicates = sum(task.duplicate_executions for task in group)
        interventions = sum(task.human_interventions for task in group)
        minutes = (
            sum((task.human_minutes or Decimal(0) for task in group), Decimal(0))
            if basis == BASIS_MINUTES
            else None
        )
        per_category.append(
            CategoryMetric(
                category=category,
                tasks=len(group),
                accepted=accepted,
                failed=failed,
                open=still_open,
                completion_rate=_rate(accepted, len(group)),
                numerator=numerator,
                denominator=accepted,
                value=_metric(numerator, accepted),
                duplicate_executions=duplicates,
                human_interventions=interventions,
                human_minutes=minutes,
            )
        )
        total_numerator += numerator
        accepted_total += accepted
        failed_total += failed
        open_total += still_open
        duplicates_total += duplicates
        duplicate_tickets += sum(1 for task in group if task.duplicate_executions > 0)
        interventions_total += interventions
        if minutes_total is not None:
            minutes_total += minutes or Decimal(0)

    cost_buckets: dict[str, list[int]] = {}
    requests_total = unknown_total = 0
    for task in tasks:
        requests_total += task.cost_requests
        unknown_total += task.unknown_cost_requests
        known_requests = task.cost_requests - task.unknown_cost_requests
        if known_requests:
            if not task.currency.strip():
                raise MetricsError(
                    f"task {task.ticket_id} has billed requests but no currency"
                )
            bucket = cost_buckets.setdefault(task.currency, [0, 0])
            bucket[0] += task.cost_micros
            bucket[1] += known_requests
    costs = tuple(
        CurrencyTotal(currency=currency, amount_micros=values[0], requests=values[1])
        for currency, values in sorted(cost_buckets.items())
    )

    settled = accepted_total + failed_total
    total = len(tasks)
    completion = _rate(accepted_total, total)
    settled_completion = _rate(accepted_total, settled)
    value = _metric(total_numerator, accepted_total)

    reasons: list[str] = []
    if total == 0:
        reasons.append("没有任务样本，主指标与完成率都不可计算")
    elif accepted_total == 0:
        reasons.append(
            "没有验收通过任务，主指标不可计算（分母为 0）；完成率为 0，不是满分"
        )
    not_computable = "；".join(reasons)

    if total:
        assert sum(item.accepted for item in per_category) == accepted_total
        assert sum(item.duplicate_executions for item in per_category) == duplicates_total
        assert sum(item.numerator for item in per_category) == total_numerator
        if accepted_total:
            expected = _metric(total_numerator, accepted_total)
            assert expected == value
        if basis == BASIS_INTERVENTIONS:
            assert total_numerator == Decimal(interventions_total)
        else:
            assert total_numerator == minutes_total

    return TaskMetrics(
        basis=basis,
        substitute=(basis == BASIS_INTERVENTIONS),
        definition_version=DEFINITION_VERSION,
        tasks=total,
        accepted=accepted_total,
        failed=failed_total,
        open=open_total,
        completion_rate=completion,
        settled_completion_rate=settled_completion,
        numerator=total_numerator,
        denominator=accepted_total,
        value=value,
        duplicate_executions=duplicates_total,
        duplicate_tickets=duplicate_tickets,
        human_interventions=interventions_total,
        human_minutes=minutes_total,
        costs=costs,
        requests=requests_total,
        unknown_cost_requests=unknown_total,
        unknown_cost_ratio=_rate(unknown_total, requests_total),
        per_category=tuple(per_category),
        not_computable=not_computable,
    )


def render_task_metrics(metrics: TaskMetrics, *, title: str = "指标日报") -> str:
    """Markdown report for the main metric and guardrails (stable for tests)."""

    denominator = f"÷ {metrics.denominator}"
    if metrics.value is None:
        main_line = "不可计算"
    elif metrics.substitute:
        main_line = f"{metrics.numerator} {denominator} = {metrics.value} 次/任务"
    else:
        main_line = f"{metrics.numerator} {denominator} = {metrics.value} 分钟/任务"

    lines = [
        f"# {title}",
        "",
        f"- 定义版本：`{metrics.definition_version}`",
        f"- 原文：{metrics.metric_sources[0]}",
    ]
    if metrics.substitute:
        lines.extend(
            [
                "- **主指标口径：每验收通过任务消耗的人工干预次数（替代指标）**",
                "- 替代原因：尚未记录人工分钟；分子含同类失败任务的排查次数，"
                "分母为验收通过数",
                "- 切换到人工分钟后不得与干预次数混算（代码会拒绝混合样本）",
            ]
        )
    else:
        lines.extend(
            [
                "- 主指标口径：每验收通过任务消耗的人工分钟",
                "- 分子含同类失败任务的人工排查分钟，分母为验收通过数",
            ]
        )
    if metrics.not_computable:
        lines.append(f"- 不可计算说明：{metrics.not_computable}")
    if metrics.substitute:
        numerator_header = "分子（替代指标：干预次数）"
    else:
        numerator_header = "分子（人工分钟）"
    lines.extend(
        [
            "",
            "## 主指标（按任务类别）",
            "",
            "| 类别 | 任务数 | 验收通过 | 失败 | 未结 | 完成率 | "
            f"{numerator_header} | 分母 | 每验收通过任务 |",
            "|---|---|---|---|---|---|---|---|---|",
        ]
    )
    for item in metrics.per_category:
        rate = "—" if item.completion_rate is None else str(item.completion_rate)
        value = "不可计算" if item.value is None else str(item.value)
        lines.append(
            f"| {item.category} | {item.tasks} | {item.accepted} | {item.failed}"
            f" | {item.open} | {rate} | {item.numerator} | {item.denominator}"
            f" | {value} |"
        )
    lines.extend(
        [
            f"| **合计** | {metrics.tasks} | {metrics.accepted} | {metrics.failed}"
            f" | {metrics.open} | {_text(metrics.completion_rate) or '—'}"
            f" | {metrics.numerator} | {metrics.denominator} | {main_line} |",
            "",
            "## 护栏（§1:23）",
            "",
            "| 护栏 | 数值 | 说明 |",
            "|---|---|---|",
            f"| 完成率（全部任务） | {_text(metrics.completion_rate) or '—'} | "
            f"{metrics.accepted}/{metrics.tasks}；未结与失败都留在分母，"
            "删掉失败样本必然改变该值 |",
            f"| 完成率（已结算任务） | {_text(metrics.settled_completion_rate) or '—'}"
            f" | {metrics.accepted}/{metrics.accepted + metrics.failed} |",
            f"| 重复执行次数 | {metrics.duplicate_executions} | "
            f"涉及 {metrics.duplicate_tickets} 张票；第 2 次起的派发计入 |",
            f"| 人工干预次数 | {metrics.human_interventions} | "
            "（替代指标值，不含自动重试） |",
        ]
    )
    if metrics.costs:
        total_text = "；".join(
            f"{item.currency} {item.amount}" for item in metrics.costs
        )
    else:
        total_text = "无已知费用"
    lines.append(f"| 总成本 | {total_text} | 仅已结算 usage，按币种分列 |")
    ratio = "—" if metrics.unknown_cost_ratio is None else str(metrics.unknown_cost_ratio)
    lines.append(
        f"| 未知成本占比 | {ratio} | "
        f"{metrics.unknown_cost_requests}/{metrics.requests} 个请求金额为空 |"
    )
    lines.append("")
    return "\n".join(lines)


# -- MCP four layers: retrieval / selection / invocation / delivery ----------


@dataclass(frozen=True)
class RetrievalCase:
    """One fixed retrieval question from the per-class suite (§5.2:193)."""

    query_id: str
    category: str
    passed: bool

    def __post_init__(self) -> None:
        _require_text(self.query_id, where="retrieval.query_id")
        _require_text(self.category, where="retrieval.category")


@dataclass(frozen=True)
class RetrievalCategory:
    category: str
    passed: int
    total: int
    rate: Decimal | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "category": self.category,
            "passed": self.passed,
            "total": self.total,
            "rate": _text(self.rate),
        }


@dataclass(frozen=True)
class RetrievalMetrics:
    passed: int
    total: int
    rate: Decimal | None
    per_category: tuple[RetrievalCategory, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "total": self.total,
            "rate": _text(self.rate),
            "per_category": [item.to_dict() for item in self.per_category],
        }


def build_retrieval(cases: Iterable[RetrievalCase]) -> RetrievalMetrics:
    """Per-class pass rates; the overall rate never replaces the per-class rows."""

    groups: dict[str, list[RetrievalCase]] = {}
    items = list(cases)
    for case in items:
        if not isinstance(case, RetrievalCase):
            raise MetricsError(f"expected RetrievalCase, got {type(case).__name__}")
        groups.setdefault(case.category, []).append(case)
    rows: list[RetrievalCategory] = []
    passed = 0
    for category in sorted(groups):
        group = groups[category]
        ok = sum(1 for case in group if case.passed)
        passed += ok
        rows.append(
            RetrievalCategory(
                category=category,
                passed=ok,
                total=len(group),
                rate=_rate(ok, len(group)),
            )
        )
    return RetrievalMetrics(
        passed=passed,
        total=len(items),
        rate=_rate(passed, len(items)),
        per_category=tuple(rows),
    )


@dataclass(frozen=True)
class SelectionCase:
    """One session: was a usable correct candidate available, and what was picked?"""

    session_id: str
    correct_candidate_available: bool
    selected_correct: bool

    def __post_init__(self) -> None:
        _require_text(self.session_id, where="selection.session_id")
        if not self.correct_candidate_available and self.selected_correct:
            raise MetricsError(
                "a session cannot select a correct candidate when none was available"
            )


@dataclass(frozen=True)
class SelectionMetrics:
    sessions: int
    eligible: int
    correct: int
    rate: Decimal | None
    excluded_no_candidate: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "sessions": self.sessions,
            "eligible": self.eligible,
            "correct": self.correct,
            "rate": _text(self.rate),
            "excluded_no_candidate": self.excluded_no_candidate,
        }


def build_selection(cases: Iterable[SelectionCase]) -> SelectionMetrics:
    """Selection rate over sessions where a usable correct candidate existed.

    MCP returning a first place is not this number: a session with no usable
    candidate is excluded from the denominator, not counted as a win or a loss.
    """

    items = list(cases)
    for case in items:
        if not isinstance(case, SelectionCase):
            raise MetricsError(f"expected SelectionCase, got {type(case).__name__}")
    eligible = [case for case in items if case.correct_candidate_available]
    correct = sum(1 for case in eligible if case.selected_correct)
    return SelectionMetrics(
        sessions=len(items),
        eligible=len(eligible),
        correct=correct,
        rate=_rate(correct, len(eligible)),
        excluded_no_candidate=len(items) - len(eligible),
    )


@dataclass(frozen=True)
class InvocationCase:
    """One actual call, keyed by tool *and* version (§5.2:195)."""

    call_id: str
    tool: str
    tool_version: str
    success: bool
    skill_load: bool = False
    latency_ms: Decimal | None = None
    failure_stage: str = ""

    def __post_init__(self) -> None:
        _require_text(self.call_id, where="invocation.call_id")
        _require_text(self.tool, where="invocation.tool")
        _require_text(self.tool_version, where="invocation.tool_version")
        if self.success and self.failure_stage:
            raise MetricsError("a successful call cannot report a failure stage")
        if self.latency_ms is not None:
            if isinstance(self.latency_ms, bool):
                raise MetricsError("invocation.latency_ms must be a number")
            try:
                value = Decimal(str(self.latency_ms))
            except Exception as exc:  # noqa: BLE001
                raise MetricsError("invocation.latency_ms is not a decimal") from exc
            if not value.is_finite() or value < 0:
                raise MetricsError("invocation.latency_ms must be finite and >= 0")
            object.__setattr__(self, "latency_ms", value)


@dataclass(frozen=True)
class InvocationBucket:
    tool: str
    tool_version: str
    skill_load: bool
    calls: int
    successes: int
    rate: Decimal | None
    latency_samples: int
    mean_latency_ms: Decimal | None
    failure_stages: tuple[tuple[str, int], ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "tool": self.tool,
            "tool_version": self.tool_version,
            "skill_load": self.skill_load,
            "calls": self.calls,
            "successes": self.successes,
            "rate": _text(self.rate),
            "latency_samples": self.latency_samples,
            "mean_latency_ms": _text(self.mean_latency_ms),
            "failure_stages": [list(item) for item in self.failure_stages],
        }


@dataclass(frozen=True)
class InvocationMetrics:
    calls: int
    successes: int
    rate: Decimal | None
    buckets: tuple[InvocationBucket, ...]
    skill_load_calls: int
    skill_load_successes: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "calls": self.calls,
            "successes": self.successes,
            "rate": _text(self.rate),
            "skill_load_calls": self.skill_load_calls,
            "skill_load_successes": self.skill_load_successes,
            "buckets": [item.to_dict() for item in self.buckets],
        }


def build_invocation(cases: Iterable[InvocationCase]) -> InvocationMetrics:
    """Success, latency and failure stage per (tool, version); Skill loads split."""

    items = list(cases)
    for case in items:
        if not isinstance(case, InvocationCase):
            raise MetricsError(f"expected InvocationCase, got {type(case).__name__}")
    groups: dict[tuple[str, str, bool], list[InvocationCase]] = {}
    for case in items:
        key = (case.tool, case.tool_version, case.skill_load)
        groups.setdefault(key, []).append(case)
    buckets: list[InvocationBucket] = []
    for (tool, version, skill_load) in sorted(groups):
        group = groups[(tool, version, skill_load)]
        successes = sum(1 for case in group if case.success)
        latencies = [case.latency_ms for case in group if case.latency_ms is not None]
        mean = (
            (sum(latencies, Decimal(0)) / Decimal(len(latencies))).quantize(MICRO)
            if latencies
            else None
        )
        stages: dict[str, int] = {}
        for case in group:
            if not case.success:
                stages[case.failure_stage or "unknown"] = (
                    stages.get(case.failure_stage or "unknown", 0) + 1
                )
        buckets.append(
            InvocationBucket(
                tool=tool,
                tool_version=version,
                skill_load=skill_load,
                calls=len(group),
                successes=successes,
                rate=_rate(successes, len(group)),
                latency_samples=len(latencies),
                mean_latency_ms=mean,
                failure_stages=tuple(sorted(stages.items())),
            )
        )
    successes_total = sum(1 for case in items if case.success)
    skill_calls = sum(1 for case in items if case.skill_load)
    skill_ok = sum(1 for case in items if case.skill_load and case.success)
    return InvocationMetrics(
        calls=len(items),
        successes=successes_total,
        rate=_rate(successes_total, len(items)),
        buckets=tuple(buckets),
        skill_load_calls=skill_calls,
        skill_load_successes=skill_ok,
    )


@dataclass(frozen=True)
class DeliveryCase:
    """One commissioned task with a real acceptance definition (§5.2:196)."""

    task_id: str
    accepted_first_pass: bool
    accepted_final: bool
    has_acceptance_definition: bool = True

    def __post_init__(self) -> None:
        _require_text(self.task_id, where="delivery.task_id")
        if self.accepted_first_pass and not self.accepted_final:
            raise MetricsError(
                "a first-pass acceptance is also a final acceptance; fix the sample"
            )


@dataclass(frozen=True)
class DeliveryMetrics:
    commissioned: int
    eligible: int
    first_pass: int
    final_pass: int
    first_pass_rate: Decimal | None
    final_pass_rate: Decimal | None
    excluded_no_definition: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "commissioned": self.commissioned,
            "eligible": self.eligible,
            "first_pass": self.first_pass,
            "final_pass": self.final_pass,
            "first_pass_rate": _text(self.first_pass_rate),
            "final_pass_rate": _text(self.final_pass_rate),
            "excluded_no_definition": self.excluded_no_definition,
        }


def build_delivery(cases: Iterable[DeliveryCase]) -> DeliveryMetrics:
    """First-pass and final-pass rates among tasks with an acceptance definition.

    No-definition tasks are excluded from the denominator (not counted as
    passes); removing failed/timeout/returned samples from the eligible set
    inflates the rate, which is exactly the §5.2:196 misreading this metric
    must not hide.
    """

    items = list(cases)
    for case in items:
        if not isinstance(case, DeliveryCase):
            raise MetricsError(f"expected DeliveryCase, got {type(case).__name__}")
    eligible = [case for case in items if case.has_acceptance_definition]
    first = sum(1 for case in eligible if case.accepted_first_pass)
    final = sum(1 for case in eligible if case.accepted_final)
    return DeliveryMetrics(
        commissioned=len(items),
        eligible=len(eligible),
        first_pass=first,
        final_pass=final,
        first_pass_rate=_rate(first, len(eligible)),
        final_pass_rate=_rate(final, len(eligible)),
        excluded_no_definition=len(items) - len(eligible),
    )


@dataclass(frozen=True)
class McpLayers:
    """The four layers, each a separately typed field.

    ``__post_init__`` refuses a foreign object in a slot: passing the retrieval
    result where selection belongs raises instead of printing one number twice.
    """

    retrieval: RetrievalMetrics
    selection: SelectionMetrics
    invocation: InvocationMetrics
    delivery: DeliveryMetrics

    def __post_init__(self) -> None:
        checks = {
            "retrieval": (self.retrieval, RetrievalMetrics),
            "selection": (self.selection, SelectionMetrics),
            "invocation": (self.invocation, InvocationMetrics),
            "delivery": (self.delivery, DeliveryMetrics),
        }
        for name, (value, expected) in checks.items():
            if not isinstance(value, expected):
                raise MetricsError(
                    f"MCP layer {name} must be {expected.__name__}, "
                    f"got {type(value).__name__}; layers are not interchangeable"
                )

    def to_dict(self) -> dict[str, Any]:
        return {
            "retrieval": self.retrieval.to_dict(),
            "selection": self.selection.to_dict(),
            "invocation": self.invocation.to_dict(),
            "delivery": self.delivery.to_dict(),
        }


def build_mcp_layers(
    *,
    retrieval: Iterable[RetrievalCase] = (),
    selection: Iterable[SelectionCase] = (),
    invocation: Iterable[InvocationCase] = (),
    delivery: Iterable[DeliveryCase] = (),
) -> McpLayers:
    return McpLayers(
        retrieval=build_retrieval(retrieval),
        selection=build_selection(selection),
        invocation=build_invocation(invocation),
        delivery=build_delivery(delivery),
    )


def render_mcp_layers(layers: McpLayers, *, title: str = "MCP 四层分开报") -> str:
    """Four separate sections with their own denominators (§5.2:189)."""

    lines = [
        f"## {title}",
        "",
        "> 检索、选择、调用、交付各有自己的分母，不能用一个数代替另一个。",
        "",
        "### 检索（固定题集逐类通过率）",
        "",
        "| 类别 | 通过 | 题数 | 通过率 |",
        "|---|---|---|---|",
    ]
    for item in layers.retrieval.per_category:
        lines.append(
            f"| {item.category} | {item.passed} | {item.total}"
            f" | {_text(item.rate) or '—'} |"
        )
    lines.append(
        f"| **合计** | {layers.retrieval.passed} | {layers.retrieval.total}"
        f" | {_text(layers.retrieval.rate) or '—'} |"
    )
    lines.extend(
        [
            "",
            "### 选择（有可用正确候选的会话中宿主选对的比例）",
            "",
            f"- 分母（有可用正确候选的会话）：{layers.selection.eligible}",
            f"- 选对：{layers.selection.correct} → 选择通过率 "
            f"{_text(layers.selection.rate) or '不可计算'}",
            f"- 无可用候选而排除：{layers.selection.excluded_no_candidate}"
            "（不记为失败，也不记为通过）",
            "",
            "### 调用（按工具版本；加载 Skill 单列）",
            "",
            "| 工具 | 版本 | Skill 加载 | 调用数 | 成功 | 成功率 | 平均延迟(ms) | 失败阶段 |",
            "|---|---|---|---|---|---|---|---|",
        ]
    )
    for bucket in layers.invocation.buckets:
        stages = "；".join(f"{stage}×{count}" for stage, count in bucket.failure_stages)
        lines.append(
            f"| {bucket.tool} | {bucket.tool_version}"
            f" | {'是' if bucket.skill_load else '否'} | {bucket.calls}"
            f" | {bucket.successes} | {_text(bucket.rate) or '—'}"
            f" | {_text(bucket.mean_latency_ms) or '—'} | {stages or '—'} |"
        )
    lines.append(
        f"| **合计** | — | — | {layers.invocation.calls}"
        f" | {layers.invocation.successes}"
        f" | {_text(layers.invocation.rate) or '—'} | — | — |"
    )
    lines.extend(
        [
            "",
            f"- Skill 加载单列：{layers.invocation.skill_load_calls} 次，"
            f"成功 {layers.invocation.skill_load_successes} 次",
            "",
            "### 交付（有验收定义的委托：首次通过率 / 最终通过率）",
            "",
            f"- 有验收定义的委托：{layers.delivery.eligible}"
            f"（另有 {layers.delivery.excluded_no_definition} 个无验收定义，已排除）",
            f"- 首次通过 {layers.delivery.first_pass}/{layers.delivery.eligible} → "
            f"{_text(layers.delivery.first_pass_rate) or '不可计算'}",
            f"- 最终通过 {layers.delivery.final_pass}/{layers.delivery.eligible} → "
            f"{_text(layers.delivery.final_pass_rate) or '不可计算'}",
            "",
        ]
    )
    return "\n".join(lines)


__all__ = [
    "BASIS_INTERVENTIONS",
    "BASIS_MINUTES",
    "CategoryMetric",
    "CurrencyTotal",
    "DEFINITION_VERSION",
    "DeliveryCase",
    "DeliveryMetrics",
    "InvocationCase",
    "InvocationMetrics",
    "McpLayers",
    "MetricsError",
    "RetrievalCase",
    "RetrievalMetrics",
    "SelectionCase",
    "SelectionMetrics",
    "TaskMetrics",
    "TaskOutcome",
    "TaskState",
    "build_delivery",
    "build_invocation",
    "build_mcp_layers",
    "build_retrieval",
    "build_selection",
    "build_task_metrics",
    "format_micros",
    "render_mcp_layers",
    "render_task_metrics",
]
