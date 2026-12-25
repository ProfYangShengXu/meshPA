"""The one assembly point.

Every concrete class is named here and nowhere else, so swapping an executor or
a source is a config edit.  Tests replace this function's output and thereby
replace the whole runtime.
"""

from __future__ import annotations

import time
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping

from ..adapters.capabilities_toml import (
    DEFAULT_CAPABILITIES_PATH,
    load_capabilities,
)
from ..adapters.channel_hermes import HermesChannel
from ..adapters.exec_cli import CliExecutor
from ..adapters.exec_pi import PiExecutor
from ..adapters.mcp_entry_file import McpEntryRegistry
from ..adapters.exec_contactor import ContactorExecutor
from ..adapters.exec_sandbox import BwrapSandbox, SandboxUnavailable
from ..adapters.exec_session import SessionExecutor
from ..adapters.outbox_file import FileOutbox
from ..adapters.panel_text import TextPanel
from ..adapters.source_file import FileSource
from ..adapters.source_github import GithubSource
from ..adapters.store_sqlite import SqliteStore
from ..core.capabilities import CapabilityError, CapabilityTable
from ..core.heartbeat import DEFAULT_STALL_AFTER_S, HeartbeatPolicy
from ..core.profiles import ProfileError
from ..core.types import Policy
from ..core.usage import (
    DEFAULT_PRICE_BOOK,
    PriceBook,
    UsageError,
    price_book_from_config,
)
from .capability_runtime import CapabilityWiringError, bind_capabilities
from .notify import Notifier
from .profile_runtime import ProfileRuntime, load_runtime


class ConfigError(ValueError):
    """The configuration cannot be turned into a working system."""


KNOWN_SOURCE_KINDS = ("file", "github")
KNOWN_EXECUTOR_KINDS = ("cli", "contactor", "session")


@dataclass
class App:
    """Everything the loop needs, already wired."""

    config: Mapping[str, Any]
    store: Any
    sources: dict[str, Any]
    source_ids: dict[str, str]
    executor: Any
    panel: Any
    policy: Policy
    heartbeat_policy: HeartbeatPolicy
    capabilities: CapabilityTable | None = None
    #: §17.4 pair 4: one contract/provider/method binding per capability row.
    #: Assembled once at startup; the loop consults it before dispatching a
    #: ticket that declares ``needs``.
    capability_bindings: dict[str, Any] = field(default_factory=dict)
    #: §19 host-side profile table + binding registry.  ``None`` keeps the old
    #: single-role behaviour: a hand-built App in a unit test is unaffected.
    profile_runtime: ProfileRuntime | None = None
    #: §19b: where the executor (pi) reads its MCP servers from.  ``None`` keeps
    #: the old behaviour -- no per-session entry is written, and nothing is
    #: collected.  An executor without MCP support simply never reads it.
    mcp_entries: Any = None
    #: A11 use side: where the publish hook writes ``(skill_id, digest,
    #: revision)`` and where the published catalog lives.  Empty catalog means
    #: "this config does not use shared skills"; a skill need with no readable
    #: release is refused, never silently dispatched.
    skill_release_registry: str = ""
    skill_catalog: str = ""
    #: Versioned token prices used when the executor reports real usage
    #: counters.  An empty book means "record the counters, leave the amount
    #: NULL"; it never guesses a price.
    price_book: PriceBook = DEFAULT_PRICE_BOOK
    poll_interval_s: float = 2.0
    retry_base_s: float = 2.0
    clock: Callable[[], float] = time.time
    #: Settlement-time notifier, or ``None`` when ``[notify]`` is absent.  The
    #: loop calls it only when a ticket's settled stage changes into one of the
    #: four pushed stages.
    notifier: Any = None
    #: When true the loop drains the outbox through the channel after writing.
    #: Default false: writing the outbox is the safe default, sending is opt-in.
    notify_send: bool = False
    #: Host resource sampling options (``[metrics]``).  ``None`` means this
    #: hand-built App (usually a unit-test double) predates or opts out of
    #: host telemetry; ``build_app`` always supplies the validated defaults.
    metrics: "MetricsOptions | None" = None

    def close(self) -> None:
        close = getattr(self.executor, "close", None)
        if callable(close):
            close()
        close = getattr(self.store, "close", None)
        if callable(close):
            close()

    def __enter__(self) -> "App":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def load_config(source: str | Path | Mapping[str, Any]) -> dict[str, Any]:
    """Read TOML, or accept an already-parsed mapping."""

    if isinstance(source, Mapping):
        return dict(source)
    path = Path(source)
    if not path.is_file():
        raise ConfigError(f"config file does not exist: {path}")
    try:
        with path.open("rb") as handle:
            return tomllib.load(handle)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path} is not valid TOML: {exc}") from exc


def _str(data: Mapping[str, Any], key: str, default: str = "") -> str:
    value = data.get(key, default)
    if not isinstance(value, str):
        raise ConfigError(f"{key} must be a string")
    return value


def _float(data: Mapping[str, Any], key: str, default: float) -> float:
    value = data.get(key, default)
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise ConfigError(f"{key} must be a number")
    return float(value)


def _int(data: Mapping[str, Any], key: str, default: int) -> int:
    value = data.get(key, default)
    if not isinstance(value, int) or isinstance(value, bool):
        raise ConfigError(f"{key} must be an integer")
    return value


def _bool(data: Mapping[str, Any], key: str, default: bool) -> bool:
    value = data.get(key, default)
    if not isinstance(value, bool):
        raise ConfigError(f"{key} must be true or false")
    return value


def _strings(data: Mapping[str, Any], key: str, default: tuple[str, ...] = ()) -> tuple[str, ...]:
    value = data.get(key, list(default))
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)) or not all(isinstance(item, str) for item in value):
        raise ConfigError(f"{key} must be a list of strings")
    return tuple(value)


def open_store(config: str | Path | Mapping[str, Any]) -> SqliteStore:
    """Open the ledger without building the rest of the runtime.

    ``view``, ``ticket`` and ``doctor`` need the ledger, not the network; this
    keeps them usable while a bridge or an event source is unavailable.
    """

    cfg = load_config(config)
    app_cfg = cfg.get("app", {})
    if not isinstance(app_cfg, Mapping):
        raise ConfigError("[app] must be a table")
    database = _str(app_cfg, "database", "xys_superagent.db")
    if not database.strip():
        raise ConfigError("app.database must not be empty")
    return SqliteStore(database)


@dataclass(frozen=True)
class MetricsOptions:
    """The ``[metrics]`` table, validated once for loop and CLI.

    Sampling is on by default; ``gpu`` (also on by default) makes host metrics
    usable on machines where the GPU counter is slow or absent.  The sample
    database is deliberately separate from the orchestration ledger.
    """

    db: str = "prod/host_metrics.db"
    gpu: bool = True
    sample_interval_s: float = 30.0
    retention_days: float = 7.0
    enabled: bool = True


def read_metrics(cfg: Mapping[str, Any]) -> MetricsOptions:
    """Validate ``[metrics]``; missing table means the documented defaults."""

    section = cfg.get("metrics")
    if section is None:
        return MetricsOptions()
    if not isinstance(section, Mapping):
        raise ConfigError("[metrics] must be a table")
    db = _str(section, "db", "prod/host_metrics.db")
    if not db.strip():
        raise ConfigError("metrics.db must be a non-empty path")
    gpu = _bool(section, "gpu", True)
    sample_interval_s = _float(section, "sample_interval_s", 30.0)
    if sample_interval_s <= 0:
        raise ConfigError("metrics.sample_interval_s must be > 0")
    retention_days = _float(section, "retention_days", 7.0)
    if retention_days <= 0:
        raise ConfigError("metrics.retention_days must be > 0")
    enabled = _bool(section, "enabled", True)
    return MetricsOptions(
        db=db,
        gpu=gpu,
        sample_interval_s=sample_interval_s,
        retention_days=retention_days,
        enabled=enabled,
    )


@dataclass(frozen=True)
class NotifyOptions:
    """The ``[notify]`` table, validated once for both entry points.

    The loop uses ``notifier``/``send``; the ``notify`` command uses the same
    object for its manual backfill and manual drain.  Parsing lives here so the
    two cannot drift apart.
    """

    outbox: str
    target: str = ""
    command: str = "hermes"
    timeout_s: float = 15.0
    send: bool = False

    def notifier(self) -> Notifier:
        channel = HermesChannel(
            command=self.command, target=self.target, timeout_s=self.timeout_s
        )
        return Notifier(FileOutbox(self.outbox), channel)


def read_notify(
    cfg: Mapping[str, Any],
    *,
    outbox_override: str | None = None,
    send_override: bool | None = None,
) -> NotifyOptions:
    """Validate ``[notify]`` and default it to the safe, file-only behaviour.

    ``send`` defaults to false: a notification is written to the outbox and
    nothing else happens.  Turning it on requires a target, because guessing a
    chat id is how a notice lands in someone else's conversation.
    """

    section = cfg.get("notify", {})
    if not isinstance(section, Mapping):
        raise ConfigError("[notify] must be a table")

    raw_outbox = (
        outbox_override
        or section.get("outbox")
        or str(Path.home() / ".superagent" / "outbox")
    )
    if not isinstance(raw_outbox, str) or not raw_outbox.strip():
        raise ConfigError("notify.outbox must be a non-empty path")
    outbox = str(Path(raw_outbox).expanduser())

    target = _str(section, "target", "")
    command = _str(section, "command", "hermes")
    if not command.strip():
        raise ConfigError("notify.command must be a non-empty string")
    timeout_s = _float(section, "timeout_s", 15.0)
    if timeout_s <= 0:
        raise ConfigError("notify.timeout_s must be a positive number")
    send = (
        _bool(section, "send", False) if send_override is None else bool(send_override)
    )
    if send and not target.strip():
        raise ConfigError(
            "notify.target is required when notify.send = true; "
            "refusing to guess a chat id"
        )
    return NotifyOptions(
        outbox=outbox,
        target=target,
        command=command,
        timeout_s=timeout_s,
        send=send,
    )


def build_app(config: str | Path | Mapping[str, Any]) -> App:
    """Wire one running system from one configuration."""

    cfg = load_config(config)
    if not isinstance(cfg, Mapping):
        raise ConfigError("the configuration root must be a table")

    app_cfg = cfg.get("app", {})
    if not isinstance(app_cfg, Mapping):
        raise ConfigError("[app] must be a table")

    database = _str(app_cfg, "database", "xys_superagent.db")
    if not database.strip():
        raise ConfigError("app.database must not be empty")
    poll_interval_s = _float(app_cfg, "poll_interval_s", 2.0)
    if poll_interval_s <= 0:
        raise ConfigError("app.poll_interval_s must be > 0")
    retry_base_s = _float(app_cfg, "retry_base_s", 2.0)
    stall_after_s = _float(app_cfg, "stall_after_s", DEFAULT_STALL_AFTER_S)

    policy = _build_policy(cfg.get("policy", {}))
    capabilities = _build_capabilities(app_cfg)
    _check_grants(policy, capabilities)
    host = _str(app_cfg, "host", "local")
    try:
        capability_bindings = bind_capabilities(capabilities, host=host)
    except CapabilityWiringError as exc:
        raise ConfigError(f"capability bindings: {exc}") from exc
    profile_runtime = _build_profile_runtime(cfg, capabilities)
    mcp_entries = _build_mcp_entries(cfg.get("mcp_entries"))
    skill_releases, skill_catalog = _build_skill_release_paths(cfg, database)
    notify_options = read_notify(cfg) if "notify" in cfg else None
    metrics_options = read_metrics(cfg)
    try:
        price_book = price_book_from_config(cfg.get("pricing"))
    except UsageError as exc:
        raise ConfigError(f"[pricing]: {exc}") from exc
    store = SqliteStore(database)

    try:
        sources, source_ids = _build_sources(cfg.get("sources", {}), app_cfg)
        executor = _build_executor(cfg.get("executor", {}))
        panel = _build_panel(cfg.get("panel", {}))
        notifier = notify_options.notifier() if notify_options is not None else None
    except BaseException:
        store.close()
        raise

    return App(
        config=cfg,
        store=store,
        sources=sources,
        source_ids=source_ids,
        executor=executor,
        panel=panel,
        policy=policy,
        heartbeat_policy=HeartbeatPolicy(stall_after_s),
        capabilities=capabilities,
        capability_bindings=capability_bindings,
        profile_runtime=profile_runtime,
        mcp_entries=mcp_entries,
        skill_release_registry=skill_releases,
        skill_catalog=skill_catalog,
        price_book=price_book,
        poll_interval_s=poll_interval_s,
        retry_base_s=retry_base_s,
        notifier=notifier,
        notify_send=notify_options.send if notify_options is not None else False,
        metrics=metrics_options,
    )


def _build_mcp_entries(data: Any) -> McpEntryRegistry | None:
    """``[mcp_entries]`` -- one ``aio-*`` entry per session in the executor's config.

    Absent means "this executor has no MCP surface" and nothing is written.
    ``config``, ``repo`` and ``python`` are required when the table is present:
    guessing any of them would silently point the executor at another gateway.
    """

    if data is None:
        return None
    if not isinstance(data, dict):
        raise ConfigError("[mcp_entries] must be a table")
    config = _str(data, "config", "")
    repo = _str(data, "repo", "")
    python = _str(data, "python", "")
    objects = _str(data, "objects", "")
    missing = [name for name, value in (("config", config), ("repo", repo), ("python", python), ("objects", objects)) if not value]
    if missing:
        raise ConfigError(f"[mcp_entries] missing {', '.join(missing)}")
    ttl = data.get("ttl", 7200)
    if not isinstance(ttl, int) or ttl < 60:
        raise ConfigError("[mcp_entries] ttl must be an integer >= 60")
    return McpEntryRegistry(config, repo=repo, python=python, objects_path=objects, ttl=ttl)


def _build_profile_runtime(
    cfg: Mapping[str, Any], capabilities: CapabilityTable
) -> ProfileRuntime | None:
    """§19: load the object table and the catalog digest once at startup.

    ``[profiles]`` absent means "this deployment is single-role"; present but
    unreadable is a startup error, because then a session would run with no
    frozen profile and the binding would silently widen.
    """

    section = cfg.get("profiles")
    if section is None:
        return None
    if not isinstance(section, Mapping):
        raise ConfigError("[profiles] must be a table")
    objects = _str(section, "objects", "").strip()
    if not objects:
        raise ConfigError("profiles.objects is required when [profiles] is present")
    catalog = _str(section, "catalog", "").strip()
    default = _str(section, "default", "").strip()
    raw_policies = section.get("model_policies", {})
    if raw_policies is None:
        raw_policies = {}
    if not isinstance(raw_policies, Mapping):
        raise ConfigError("profiles.model_policies must be a table")
    policies = {str(key): str(value) for key, value in raw_policies.items()}
    try:
        runtime = load_runtime(
            capabilities=capabilities,
            objects_path=objects,
            catalog_path=catalog or None,
            model_policies=policies,
            default_profile=default,
        )
    except ProfileError as exc:
        raise ConfigError(f"profiles: {exc}") from exc
    if default:
        try:
            runtime.select(profile_id=default)
        except ProfileError as exc:
            raise ConfigError(f"profiles.default: {exc}") from exc
    return runtime


def _build_skill_release_paths(
    cfg: Mapping[str, Any], database: str
) -> tuple[str, str]:
    """Resolve the A11 use-side paths.

    ``[skills].releases`` is written by the publish hook; when it is named
    explicitly and absent, startup fails instead of pretending the skill is
    usable.  The default location is next to the ledger, and may be absent
    until the first publish.  ``[skills].catalog`` is the publisher's index;
    a configured-but-missing catalog is also a startup error, because then a
    pin could never be verified.
    """

    section = cfg.get("skills", {})
    if section is None:
        section = {}
    if not isinstance(section, Mapping):
        raise ConfigError("[skills] must be a table")
    explicit = _str(section, "releases", "").strip()
    registry = str(
        Path(explicit).expanduser()
        if explicit
        else Path(database).expanduser().with_name("skill_releases.json")
    )
    if explicit and not Path(registry).is_file():
        raise ConfigError(f"skills.releases does not exist: {registry}")
    catalog = _str(section, "catalog", "").strip()
    if catalog:
        catalog = str(Path(catalog).expanduser())
        if not Path(catalog).is_file():
            raise ConfigError(f"skills.catalog does not exist: {catalog}")
    return registry, catalog


def _build_capabilities(app_cfg: Mapping[str, Any]) -> CapabilityTable:
    """Load the capability table and refuse to start without evidence.

    The table is the single source of truth (``capabilities.toml`` by default).
    Startup enforces the same invariant as the CI script: an entry without
    evidence cannot be used, because there would be no way to check the result.
    """

    path = _str(app_cfg, "capabilities", str(DEFAULT_CAPABILITIES_PATH)).strip()
    if not path:
        path = str(DEFAULT_CAPABILITIES_PATH)
    try:
        table = load_capabilities(path)
        table.require_evidence()
    except CapabilityError as exc:
        raise ConfigError(f"capability table {path}: {exc}") from exc
    return table


def _check_grants(policy: Policy, capabilities: CapabilityTable) -> None:
    """Refuse a grant that names a capability absent from the table.

    A typo in ``can_use`` would otherwise deny work forever without saying why;
    the table is the truth, so grants are checked against it at startup.
    """

    unknown: dict[str, list[str]] = {}
    for executor, capability_ids in policy.can_use.items():
        missing = sorted(capability_ids - capabilities.ids)
        if missing:
            unknown[executor] = missing
    if unknown:
        detail = "; ".join(
            f"{executor} -> {', '.join(ids)}" for executor, ids in sorted(unknown.items())
        )
        raise ConfigError(
            f"policy.can_use names capabilities that are not in the table: {detail}"
        )


def _build_policy(data: Any) -> Policy:
    if not isinstance(data, Mapping):
        raise ConfigError("[policy] must be a table")
    default_scope = _strings(data, "default_scope_paths", (".",))
    if not default_scope:
        raise ConfigError("policy.default_scope_paths must not be empty; use ['.']")
    if any(not scope.strip() for scope in default_scope):
        raise ConfigError("policy.default_scope_paths entries must be non-empty")
    allowed_actions = _strings(
        data, "allowed_actions", ("read", "write", "commit", "test")
    )
    if not allowed_actions:
        raise ConfigError("policy.allowed_actions must not be empty")
    raw_can_use = data.get("can_use", {})
    if not isinstance(raw_can_use, Mapping):
        raise ConfigError(
            "policy.can_use must be a table mapping an executor name to a list "
            "of capability ids"
        )
    can_use: dict[str, frozenset[str]] = {}
    for executor in raw_can_use:
        if not isinstance(executor, str) or not executor.strip():
            raise ConfigError("policy.can_use keys must be non-empty executor names")
        can_use[executor] = frozenset(_strings(raw_can_use, executor))
    return Policy(
        allowed_people=frozenset(_strings(data, "allowed_people")),
        allowed_bots=frozenset(_strings(data, "allowed_bots")),
        agent_name=_str(data, "agent_name", ""),
        allowed_actions=frozenset(allowed_actions),
        max_rounds=_int(data, "max_rounds", 3),
        allowed_scope_roots=_strings(data, "allowed_scope_roots"),
        default_scope_paths=default_scope,
        can_use=can_use,
        default_executor=_str(data, "default_executor", ""),
    )


def _build_sources(data: Any, app_cfg: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, str]]:
    if not isinstance(data, Mapping) or not data:
        raise ConfigError("at least one [sources.<name>] table is required")
    default_batch = _int(app_cfg, "batch_size", 50)
    sources: dict[str, Any] = {}
    source_ids: dict[str, str] = {}
    for name, raw in data.items():
        if not isinstance(raw, Mapping):
            raise ConfigError(f"sources.{name} must be a table")
        kind = _str(raw, "kind")
        batch_size = _int(raw, "batch_size", default_batch)
        if kind == "file":
            path = _str(raw, "path")
            if not path:
                raise ConfigError(f"sources.{name}.path is required for kind='file'")
            adapter = FileSource(
                path,
                source_id=_str(raw, "source_id", "") or name,
                batch_size=batch_size,
                default_workspace=_str(raw, "workspace", ""),
            )
            source_id = adapter.source_id
        elif kind == "github":
            adapter = GithubSource(
                repo=_str(raw, "repo", ""),
                batch_size=batch_size,
                workspace=_str(raw, "workspace", ""),
            )
            source_id = adapter.source_id
        else:
            raise ConfigError(
                f"sources.{name}.kind={kind!r} is not one of {KNOWN_SOURCE_KINDS}"
            )
        if source_id in source_ids.values():
            raise ConfigError(
                f"sources.{name} resolves to source_id {source_id!r}, which is already used"
            )
        sources[name] = adapter
        source_ids[name] = source_id
    return sources, source_ids


def _build_executor(data: Any) -> Any:
    if not isinstance(data, Mapping):
        raise ConfigError("[executor] must be a table")
    kind = _str(data, "kind", "cli")
    if kind == "cli":
        command = data.get("command")
        if not command:
            raise ConfigError("[executor] command is required for kind='cli'")
        if isinstance(command, str):
            argv: Any = command
        elif isinstance(command, list) and all(isinstance(item, str) for item in command):
            argv = list(command)
        else:
            raise ConfigError("executor.command must be a string or a list of strings")
        sandbox = _build_sandbox(data.get("sandbox"))
        return CliExecutor(
            argv,
            cwd=_str(data, "cwd", "") or None,
            sandbox=sandbox,
        )
    if kind == "pi":
        command = data.get("command")
        if not command:
            raise ConfigError("[executor] command is required for kind='pi'")
        if isinstance(command, str):
            argv: Any = command
        elif isinstance(command, list) and all(isinstance(item, str) for item in command):
            argv = list(command)
        else:
            raise ConfigError("executor.command must be a string or a list of strings")
        mode = _str(data, "mode", "json")
        if mode not in {"json", "text"}:
            raise ConfigError(f"executor.mode must be 'json' or 'text', got {mode!r}")
        # No sandbox knob: pi brings its own approval model, and pretending to
        # wrap it here would report a boundary this adapter does not enforce.
        return PiExecutor(argv, mode=mode, cwd=_str(data, "cwd", "") or None)
    if kind == "session":
        command = data.get("command")
        if not command:
            raise ConfigError("[executor] command is required for kind='session'")
        if isinstance(command, str):
            argv: Any = command
        elif isinstance(command, list) and all(isinstance(item, str) for item in command):
            argv = list(command)
        else:
            raise ConfigError("executor.command must be a string or a list of strings")
        return SessionExecutor(
            argv,
            instance_id=_str(data, "instance_id", "dsh-1"),
            cwd=_str(data, "cwd", "") or None,
        )
    if kind == "contactor":
        if "sandbox" in data:
            raise ConfigError(
                "executor.sandbox only applies to kind='cli'; the bridge executor's "
                "writable boundary belongs to the bridge's caller allowlist"
            )
        endpoint = _str(data, "endpoint", "http://127.0.0.1:8791/")
        if not endpoint.startswith(("http://", "https://")):
            raise ConfigError(f"executor.endpoint must be an http(s) URL, got {endpoint!r}")
        return ContactorExecutor(
            endpoint=endpoint,
            agent=_str(data, "agent", ""),
            timeout_s=_float(data, "timeout_s", 30.0),
            raw_text=bool(data.get("raw_text", False)),
        )
    raise ConfigError(f"executor.kind={kind!r} is not one of {KNOWN_EXECUTOR_KINDS}")


def _build_sandbox(data: Any) -> Any:
    """``[executor.sandbox]``：OS 级可写白名单。缺失 = 不沙箱（旧行为）。

    ★ 配置一旦出现，就"先能拒绝"：白名单为空、路径不是绝对路径、**点名**的
      引擎不在，全部在启动期报错。绝不静默退回本机直跑 —— 那等于边界不存在
      但看起来存在。

    ★ 唯一允许的降级是显式写进记录的：没点名 ``engine``（默认 bwrap）而 bwrap
      恰好不在 PATH 时，执行端降到 path_guard（进程层），并把
      ``degraded=path_guard`` 写进执行记录。点名了却不存在仍按配置错误处理。
    """

    if data is None:
        return None
    if not isinstance(data, Mapping):
        raise ConfigError("[executor.sandbox] must be a table")
    try:
        sandbox = BwrapSandbox.from_config(data)
    except ValueError as exc:
        raise ConfigError(f"executor.sandbox: {exc}") from exc
    if sandbox.engine_explicit:
        try:
            sandbox.ensure_available()
        except SandboxUnavailable as exc:
            raise ConfigError(f"executor.sandbox: {exc}") from exc
    return sandbox


def _build_panel(data: Any) -> Any:
    if not isinstance(data, Mapping):
        raise ConfigError("[panel] must be a table")
    kind = _str(data, "kind", "text")
    if kind != "text":
        raise ConfigError("panel.kind must be 'text' (no other panel is implemented)")
    return TextPanel()


__all__ = [
    "App",
    "ConfigError",
    "NotifyOptions",
    "build_app",
    "load_config",
    "open_store",
    "read_notify",
]
