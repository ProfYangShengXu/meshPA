"""校验 superagent 声明的能力都在已发布的 MCP catalog 里。

依据：评审 §5.1 第 5 条「提供拟议的 diff、doctor、sync --dry-run 管理操作」，
以及 §5.1 第 2–3 条对「消失项」与「重复 ID」的检查要求。

两侧都只读：

* ``data/catalog.jsonl`` 是已发布的 catalog 快照，本脚本不写它，也不改任何 id；
* superagent 的 ``capabilities.toml`` 只解析 ``[[capability]]`` 的 ``id`` 与
  ``provider``，不写回。

provider 形如 ``skill:<name>`` / ``mcp:<server>`` / ``pkg:<name>``。断言是
``providers ⊆ catalog ids``；差集原样输出，不做前缀猜测，避免把真实的
``mcp:`` 与 catalog 的 ``tool:`` 命名差异掩盖掉。

用法::

    python -m ingest.check_ids
    python -m ingest.check_ids --catalog data/catalog.jsonl \
        --capabilities /path/to/capabilities.toml

退出码：0 全部命中；1 有差集或重复 id；2 输入不可读 / 格式不合法。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tomllib
from collections import Counter
from pathlib import Path
from typing import Any, Iterable

from ingest.capability_objects import (
    ObjectTableError,
    check_object_ids,
    load_object_table,
    object_failed,
    resolve_objects_path,
)

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CATALOG = ROOT / "data" / "catalog.jsonl"

# 默认 capabilities.toml 的位置：环境变量优先，其次 WSL / Windows 盘符两种写法。
CAPABILITIES_ENV = "SUPERAGENT_CAPABILITIES"
DEFAULT_CAPABILITIES_CANDIDATES = (
    Path("/mnt/d/code/xys-superagent-prototype/capabilities.toml"),
    Path("D:/code/xys-superagent-prototype/capabilities.toml"),
    Path("/d/code/xys-superagent-prototype/capabilities.toml"),
)


class CheckInputError(ValueError):
    """输入文件缺失或格式不合法（对应退出码 2）。"""


def resolve_capabilities_path(explicit: str | Path | None = None) -> Path:
    """按 显式参数 → 环境变量 → 默认候选 的顺序定位 capabilities.toml。"""

    if explicit:
        return Path(explicit)
    env = os.environ.get(CAPABILITIES_ENV)
    if env:
        return Path(env)
    for candidate in DEFAULT_CAPABILITIES_CANDIDATES:
        if candidate.is_file():
            return candidate
    return DEFAULT_CAPABILITIES_CANDIDATES[0]


def load_catalog_records(path: str | Path) -> list[dict[str, Any]]:
    """读 catalog.jsonl 的完整记录；坏行直接报错，不跳过。

    这是 A10 差异报告复用的唯一读取入口（A1 的断言器也走这里），
    避免再写一份「宽松跳过坏行」的解析器。
    """

    catalog_path = Path(path)
    if not catalog_path.is_file():
        raise CheckInputError(f"catalog 不存在: {catalog_path}")
    records: list[dict[str, Any]] = []
    with catalog_path.open("r", encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            try:
                raw = json.loads(line)
            except json.JSONDecodeError as exc:
                raise CheckInputError(f"{catalog_path}:{lineno} 不是合法 JSON: {exc}") from exc
            if not isinstance(raw, dict):
                raise CheckInputError(f"{catalog_path}:{lineno} 不是 JSON 对象")
            ident = raw.get("id")
            if not isinstance(ident, str) or not ident.strip():
                raise CheckInputError(f"{catalog_path}:{lineno} 缺少非空字符串 id")
            raw["id"] = ident.strip()
            kind = raw.get("kind")
            if not isinstance(kind, str) or not kind.strip():
                kind = raw["id"].split(":", 1)[0]
            raw["kind"] = kind.strip()
            records.append(raw)
    return records


def load_catalog(path: str | Path) -> list[dict[str, str]]:
    """读 catalog.jsonl，返回 ``[{id, kind}]``；坏行直接报错，不跳过。"""

    return [{"id": raw["id"], "kind": raw["kind"]} for raw in load_catalog_records(path)]


def duplicate_catalog_ids(ids: Iterable[str]) -> list[str]:
    """重复 id 的唯一断言：check_ids 与目录准入（K4）共用这一份，不另写一套。"""

    counts = Counter(str(ident) for ident in ids)
    return sorted(ident for ident, count in counts.items() if count > 1)


def load_capabilities(path: str | Path) -> list[dict[str, Any]]:
    """读 superagent capabilities.toml 的 ``[[capability]]``。

    取 id / provider，以及 §18.2 新字段 ``providers``（完整列表）与 ``deps``。
    额外 Provider 与依赖都必须在既有 id 空间里，由 :func:`check_ids` 一并断言。
    """

    cap_path = Path(path)
    if not cap_path.is_file():
        raise CheckInputError(f"capabilities.toml 不存在: {cap_path}")
    try:
        with cap_path.open("rb") as fh:
            data = tomllib.load(fh)
    except tomllib.TOMLDecodeError as exc:
        raise CheckInputError(f"{cap_path} 不是合法 TOML: {exc}") from exc

    raw_caps = data.get("capability")
    if not isinstance(raw_caps, list):
        raise CheckInputError(f"{cap_path} 缺少 [[capability]] 数组")
    capabilities: list[dict[str, Any]] = []
    for index, raw in enumerate(raw_caps, 1):
        if not isinstance(raw, dict):
            raise CheckInputError(f"{cap_path} 第 {index} 个 capability 不是表")
        cap_id = raw.get("id")
        provider = raw.get("provider")
        # §18.2 允许多个 Provider；旧字段 provider 仍保留。列表首个是默认实现，
        # 其余同样必须在 catalog 里（由 check_ids 逐条断言，不能只查第一个）。
        providers = raw.get("providers")
        extra_providers: list[str] = []
        if providers is not None:
            if not isinstance(providers, list) or not all(
                isinstance(item, str) and item.strip() for item in providers
            ):
                raise CheckInputError(f"{cap_path} capability {cap_id!r} 的 providers 必须是字符串数组")
            provider = providers[0] if providers else ""
            extra_providers = [item.strip() for item in providers[1:]]
        deps = raw.get("deps")
        if deps is not None and (
            not isinstance(deps, list) or not all(isinstance(item, str) and item.strip() for item in deps)
        ):
            raise CheckInputError(f"{cap_path} capability {cap_id!r} 的 deps 必须是字符串数组")
        if not isinstance(cap_id, str) or not cap_id.strip():
            raise CheckInputError(f"{cap_path} 第 {index} 个 capability 缺少非空字符串 id")
        if not isinstance(provider, str) or not provider.strip():
            raise CheckInputError(f"{cap_path} capability {cap_id!r} 缺少非空字符串 provider")
        capabilities.append(
            {
                "id": cap_id.strip(),
                "provider": provider.strip(),
                "extra_providers": extra_providers,
                "deps": [item.strip() for item in (deps or [])],
            }
        )
    return capabilities


def check_ids(
    catalog_path: str | Path = DEFAULT_CATALOG,
    capabilities_path: str | Path | None = None,
    objects_path: str | Path | None = None,
) -> dict[str, Any]:
    """执行断言，返回 ``{missing, missing_extra_providers, missing_deps, catalog, providers, objects?}``。

    * ``missing``：provider 差集（去重、保持声明顺序）；
    * ``missing_extra_providers``：``providers[]`` 里除首个之外的差集；
    * ``missing_deps``：``deps[]`` 里既不是能力 id、也不在 catalog 的差集；
    * ``catalog``：已发布快照的路径、条数、按 kind 分布、重复 id；
    * ``providers``：每条 capability 的 id / provider / 是否命中 catalog；
    * ``objects``：§18.2 新对象（Provider / Profile / Agent / 最小默认集）
      对同一 catalog 与能力 id 空间的差集。存在对象表时才出现。
    """

    catalog_file = Path(catalog_path)
    capabilities_file = resolve_capabilities_path(capabilities_path)

    entries = load_catalog(catalog_file)
    capabilities = load_capabilities(capabilities_file)

    catalog_ids = {entry["id"] for entry in entries}
    duplicate_ids = duplicate_catalog_ids(entry["id"] for entry in entries)

    providers: list[dict[str, Any]] = []
    missing: list[str] = []
    for capability in capabilities:
        provider = capability["provider"]
        present = provider in catalog_ids
        providers.append(
            {
                "capability": capability["id"],
                "provider": provider,
                "present": present,
            }
        )
        if not present and provider not in missing:
            missing.append(provider)

    # §18.2 的 providers[] 与 deps[] 也必须落在既有 id 空间里：
    # 多 Provider 不能借第二个位置绕过 catalog；依赖只能是能力 id 或 catalog id。
    capability_ids = {capability["id"] for capability in capabilities}
    missing_extra_providers: list[str] = []
    missing_deps: list[str] = []
    for capability in capabilities:
        for extra in capability.get("extra_providers", []):
            if extra not in catalog_ids and extra not in missing_extra_providers:
                missing_extra_providers.append(extra)
        for dep in capability.get("deps", []):
            if dep not in capability_ids and dep not in catalog_ids and dep not in missing_deps:
                missing_deps.append(dep)

    by_kind = Counter(entry["kind"] for entry in entries)
    report: dict[str, Any] = {
        "missing": missing,
        "missing_extra_providers": missing_extra_providers,
        "missing_deps": missing_deps,
        "catalog": {
            "path": str(catalog_file),
            "count": len(entries),
            "by_kind": dict(sorted(by_kind.items())),
            "duplicate_ids": duplicate_ids,
        },
        "providers": providers,
    }

    # 测试/调用方显式给了能力表时，不自动去读真实仓库的对象表，避免串数据；
    # 真实的 ``python -m ingest.check_ids``（能力表走默认解析）才自动发现。
    if objects_path is not None:
        resolved_objects = Path(objects_path)
    elif capabilities_path is None:
        resolved_objects = resolve_objects_path(None)
    else:
        resolved_objects = None
    if resolved_objects is not None and Path(resolved_objects).is_file():
        try:
            table = load_object_table(resolved_objects)
        except ObjectTableError as exc:
            raise CheckInputError(str(exc)) from exc
        object_report = check_object_ids(catalog_ids, [c["id"] for c in capabilities], table)
        object_report["path"] = str(resolved_objects)
        report["objects"] = object_report
    return report


def _failed(report: dict[str, Any]) -> bool:
    if (
        report["missing"]
        or report.get("missing_extra_providers")
        or report.get("missing_deps")
        or report["catalog"]["duplicate_ids"]
    ):
        return True
    return object_failed(report.get("objects") or {})


def _summary(report: dict[str, Any], capabilities_path: Path) -> str:
    catalog = report["catalog"]
    kinds = " / ".join(f"{kind} {count}" for kind, count in catalog["by_kind"].items())
    lines = [
        f"catalog {catalog['count']}（{kinds}）",
        f"capabilities {capabilities_path}：provider {len(report['providers'])} 条",
    ]
    if report["missing"]:
        lines.append(f"差集 {len(report['missing'])} 条：")
        for item in report["providers"]:
            if not item["present"]:
                lines.append(f"  - {item['capability']} -> {item['provider']}（不在 catalog）")
    else:
        lines.append("差集 0 条：所有 provider 都在 catalog 里")
    if report.get("missing_extra_providers"):
        lines.append(
            f"多 Provider 差集 {len(report['missing_extra_providers'])} 条："
            f"{', '.join(report['missing_extra_providers'])}"
        )
    if report.get("missing_deps"):
        lines.append(f"依赖差集 {len(report['missing_deps'])} 条：{', '.join(report['missing_deps'])}")
    if catalog["duplicate_ids"]:
        lines.append(f"重复 id {len(catalog['duplicate_ids'])} 条：{', '.join(catalog['duplicate_ids'])}")
    objects = report.get("objects")
    if objects:
        label = {
            "missing_providers": "provider 不在 catalog",
            "missing_provider_capabilities": "provider 指向未知能力",
            "missing_base_capabilities": "profile 基础能力未知",
            "missing_profiles": "agent 默认 profile 未知",
            "missing_minimal_default": "最小默认集含未知能力",
            "duplicate_providers": "重复 provider id",
            "duplicate_profiles": "重复 profile id",
            "duplicate_agents": "重复 agent id",
        }
        detail = [
            f"{text} {len(objects[key])} 条：{', '.join(objects[key])}"
            for key, text in label.items()
            if objects.get(key)
        ]
        if detail:
            lines.append("对象差集：")
            lines.extend(f"  - {item}" for item in detail)
        else:
            lines.append("对象差集 0 条：Provider / Profile / Agent 都在既有 id 空间里")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="断言 superagent capabilities 的 provider 都能在 catalog.jsonl 里找到"
    )
    parser.add_argument("--catalog", default=str(DEFAULT_CATALOG), help="已发布 catalog.jsonl")
    parser.add_argument(
        "--capabilities",
        default=None,
        help=f"superagent capabilities.toml；默认读 ${CAPABILITIES_ENV} 或固定路径",
    )
    parser.add_argument(
        "--objects",
        default=None,
        help="§18.2 对象表 capability_objects.toml；默认读 $CAPABILITY_OBJECTS 或 data/capability_objects.toml",
    )
    args = parser.parse_args(argv)

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")

    capabilities_path = resolve_capabilities_path(args.capabilities)
    try:
        report = check_ids(args.catalog, args.capabilities, args.objects)
    except CheckInputError as exc:
        print(f"check_ids: {exc}", file=sys.stderr)
        return 2

    print(json.dumps(report, ensure_ascii=False, indent=2))
    print(_summary(report, capabilities_path), file=sys.stderr)
    return 1 if _failed(report) else 0


if __name__ == "__main__":
    raise SystemExit(main())
