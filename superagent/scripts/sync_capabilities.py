#!/usr/bin/env python3
"""A39: sync AIO capability ids into superagent's capability table.

The All_in_one_mcp object table (``data/capability_objects.toml``) owns the
``capability_id`` set and its provider mapping; superagent's
``capabilities.toml`` is the read-only copy used by profiles and runtime
bindings.  This script compares the two sets:

    python3 scripts/sync_capabilities.py \
        --objects /path/to/capability_objects.toml \
        --target capabilities.toml
    python3 scripts/sync_capabilities.py \
        --objects /path/to/capability_objects.toml \
        --target capabilities.toml --write

Without ``--write`` it only reports missing / extra ids.  With ``--write`` it
appends one ``[[capability]]`` block for each missing id and never rewrites an
existing block: the eight entries already in the table stay byte-for-byte
untouched.  The AIO object table is only ever opened for reading.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@dataclass(frozen=True)
class AioCapability:
    """One capability_id in AIO with the provider rows that implement it."""

    capability_id: str
    providers: tuple[str, ...]
    adapters: tuple[str, ...]
    data_scopes: tuple[str, ...]
    purpose: str = ""

    @property
    def provider(self) -> str:
        return self.providers[0]


@dataclass(frozen=True)
class SyncReport:
    objects_path: Path
    target_path: Path
    aio_ids: tuple[str, ...]
    target_ids: tuple[str, ...]
    missing: tuple[str, ...]
    extra: tuple[str, ...]
    written: tuple[str, ...]


#: Conservative write-ish words used when AIO's object rows do not declare a
#: side effect.  AIO's own binding code uses WRITE_VERBS on the tool name as a
#: fallback; the extra words cover common mutating MCP tool names too.  When a
#: capability has several providers, any mutating provider makes the capability
#: a write capability (the gateway may route to that provider).
_WRITE_TOKENS = frozenset(
    {
        "write",
        "create",
        "delete",
        "remove",
        "update",
        "edit",
        "modify",
        "move",
        "rename",
        "mkdir",
        "append",
        "upload",
        "send",
        "post",
        "put",
        "patch",
        "apply",
        "commit",
        "push",
        "exec",
        "execute",
        "run",
        "split",
        "download",
        "index",
        "render",
        "prepare",
        "start",
        "click",
        "drag",
        "type",
        "fill",
        "select",
        "navigate",
        "press",
        "scroll",
        "manage",
        "set",
        "add",
        "save",
        "install",
        "uninstall",
        "upgrade",
        "reset",
        "clear",
        "clean",
        "copy",
    }
)

_SKILL_ADAPTERS = frozenset({"skill_dir"})


class SyncError(ValueError):
    """The input files cannot be compared or written safely."""


def _read_toml(path: Path) -> dict[str, Any]:
    try:
        with path.open("rb") as handle:
            data = tomllib.load(handle)
    except FileNotFoundError as exc:
        raise SyncError(f"file does not exist: {path}") from exc
    except OSError as exc:
        raise SyncError(f"cannot read {path}: {exc}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise SyncError(f"{path} is not valid TOML: {exc}") from exc
    if not isinstance(data, dict):
        raise SyncError(f"{path}: top level must be a table")
    return data


def load_aio_capabilities(objects_path: str | Path) -> tuple[AioCapability, ...]:
    """Read AIO's provider rows and group them by capability_id, in file order."""

    path = Path(objects_path)
    data = _read_toml(path)
    rows = data.get("provider")
    if not isinstance(rows, list):
        raise SyncError(f"{path}: missing [[provider]] array")

    order: list[str] = []
    providers: dict[str, list[str]] = {}
    adapters: dict[str, list[str]] = {}
    scopes: dict[str, list[str]] = {}
    purposes: dict[str, str] = {}

    def add(capability_id: str, row: Mapping[str, Any] | None = None) -> None:
        if capability_id not in providers:
            order.append(capability_id)
            providers[capability_id] = []
            adapters[capability_id] = []
            scopes[capability_id] = []
            purposes[capability_id] = ""
        if row is None:
            return
        provider_id = row.get("provider_id")
        if not isinstance(provider_id, str) or not provider_id.strip():
            raise SyncError(f"{path}: provider row for {capability_id!r} has no provider_id")
        provider_id = provider_id.strip()
        if provider_id not in providers[capability_id]:
            providers[capability_id].append(provider_id)
        adapter = str(row.get("adapter") or "").strip()
        if adapter and adapter not in adapters[capability_id]:
            adapters[capability_id].append(adapter)
        scope = str(row.get("data_scope") or "").strip()
        if scope and scope not in scopes[capability_id]:
            scopes[capability_id].append(scope)
        for key in ("purpose", "name", "when"):
            value = row.get(key)
            if isinstance(value, str) and value.strip() and not purposes[capability_id]:
                purposes[capability_id] = value.strip()
                break

    # Optional [[capability]] rows may supply purpose/side_effect metadata in
    # future object tables; capability ids still come from provider rows.
    raw_caps = data.get("capability")
    if isinstance(raw_caps, list):
        for row in raw_caps:
            if not isinstance(row, Mapping):
                continue
            capability_id = row.get("capability_id") or row.get("id")
            if isinstance(capability_id, str) and capability_id.strip():
                add(capability_id.strip(), None)

    for index, row in enumerate(rows, 1):
        if not isinstance(row, Mapping):
            raise SyncError(f"{path}: provider row {index} is not a table")
        capability_id = row.get("capability_id")
        if not isinstance(capability_id, str) or not capability_id.strip():
            raise SyncError(f"{path}: provider row {index} has no capability_id")
        add(capability_id.strip(), row)

    capabilities: list[AioCapability] = []
    for capability_id in order:
        if not providers[capability_id]:
            continue
        capabilities.append(
            AioCapability(
                capability_id=capability_id,
                providers=tuple(providers[capability_id]),
                adapters=tuple(adapters[capability_id]),
                data_scopes=tuple(scopes[capability_id]),
                purpose=purposes[capability_id],
            )
        )
    if not capabilities:
        raise SyncError(f"{path}: no capability_id found in [[provider]] rows")
    return tuple(capabilities)


def load_target_ids(target_path: str | Path) -> tuple[str, ...]:
    """Read only the ids of existing [[capability]] entries, preserving order."""

    path = Path(target_path)
    data = _read_toml(path)
    rows = data.get("capability", data.get("capabilities"))
    if rows is None:
        raise SyncError(f"{path}: missing [[capability]] array")
    if not isinstance(rows, list):
        raise SyncError(f"{path}: [[capability]] must be an array of tables")
    ids: list[str] = []
    seen: set[str] = set()
    for index, row in enumerate(rows, 1):
        if not isinstance(row, Mapping):
            raise SyncError(f"{path}: capability entry {index} is not a table")
        raw_id = row.get("id")
        if not isinstance(raw_id, str) or not raw_id.strip():
            raise SyncError(f"{path}: capability entry {index} has no id")
        capability_id = raw_id.strip()
        if capability_id in seen:
            raise SyncError(f"{path}: duplicate capability id {capability_id!r}")
        seen.add(capability_id)
        ids.append(capability_id)
    return tuple(ids)


def _tokens(text: str) -> list[str]:
    return [token for token in re.split(r"[^a-z0-9]+", text.lower()) if token]


def _infer_kind(capability: AioCapability) -> str:
    if capability.capability_id.startswith("mcp.") or capability.provider.startswith("mcp:"):
        return "mcp"
    if (
        any(adapter in _SKILL_ADAPTERS for adapter in capability.adapters)
        or capability.provider.startswith("skill:")
        or all(provider.startswith("skill:") for provider in capability.providers)
    ):
        return "skill"
    return "tool"


def _infer_side_effect(capability: AioCapability) -> str:
    for provider in capability.providers:
        if any(token in _WRITE_TOKENS for token in _tokens(provider)):
            return "write"
    if any(token in _WRITE_TOKENS for token in _tokens(capability.capability_id)):
        return "write"
    return "read"


def _label(capability: AioCapability) -> str:
    if capability.purpose:
        return capability.purpose
    return capability.capability_id.rsplit(".", 1)[-1]


def _toml_value(value: str) -> str:
    # JSON basic strings are valid TOML basic strings (same escapes).
    return json.dumps(value, ensure_ascii=False)


def _toml_list(values: Sequence[str]) -> str:
    return "[" + ", ".join(_toml_value(value) for value in values) + "]"


def capability_entry(capability: AioCapability) -> dict[str, Any]:
    """Build the new capability row, without touching any existing row."""

    label = _label(capability)
    provider = capability.provider
    adapter = capability.adapters[0] if capability.adapters else ""
    scope = capability.data_scopes[0] if capability.data_scopes else ""
    evidence = (
        f"AIO capability {capability.capability_id} via {provider} "
        f"(adapter={adapter or 'unknown'}, data_scope={scope or 'unknown'}) "
        "returns a result that can be checked against the ticket inputs"
    )
    return {
        "id": capability.capability_id,
        "name": label,
        "when": label,
        "inputs": ["—"],
        "outputs": ["—"],
        "provider": provider,
        "providers": list(capability.providers),
        "cost": "medium",
        "evidence": evidence,
        "kind": _infer_kind(capability),
        "side_effect": _infer_side_effect(capability),
        "deps": [],
        "version_summary": "rev1",
    }


def format_capability_block(entry: Mapping[str, Any]) -> str:
    """Stable TOML block formatting, one field per line in the table's style."""

    lines = [
        "[[capability]]",
        f"id = {_toml_value(str(entry['id']))}",
        f"name = {_toml_value(str(entry['name']))}",
        f"when = {_toml_value(str(entry['when']))}",
        f"inputs = {_toml_list(entry['inputs'])}",
        f"outputs = {_toml_list(entry['outputs'])}",
        f"provider = {_toml_value(str(entry['provider']))}",
        f"providers = {_toml_list(entry['providers'])}",
        f"cost = {_toml_value(str(entry['cost']))}",
        f"evidence = {_toml_value(str(entry['evidence']))}",
        f"kind = {_toml_value(str(entry['kind']))}",
        f"side_effect = {_toml_value(str(entry['side_effect']))}",
        f"deps = {_toml_list(entry['deps'])}",
        f"version_summary = {_toml_value(str(entry['version_summary']))}",
    ]
    return "\n".join(lines)


def sync(
    objects_path: str | Path,
    target_path: str | Path,
    *,
    write: bool = False,
) -> SyncReport:
    objects = Path(objects_path)
    target = Path(target_path)
    aio = load_aio_capabilities(objects)
    aio_ids = tuple(item.capability_id for item in aio)
    target_ids = load_target_ids(target)
    target_set = set(target_ids)
    aio_set = set(aio_ids)
    missing = tuple(capability_id for capability_id in aio_ids if capability_id not in target_set)
    extra = tuple(capability_id for capability_id in target_ids if capability_id not in aio_set)
    written: tuple[str, ...] = ()

    if write and missing:
        original = target.read_text(encoding="utf-8")
        by_id = {item.capability_id: item for item in aio}
        blocks = [
            format_capability_block(capability_entry(by_id[capability_id]))
            for capability_id in missing
        ]
        prefix = original
        if prefix and not prefix.endswith("\n"):
            prefix += "\n"
        if prefix:
            prefix += "\n"
        updated = prefix + "\n\n".join(blocks) + "\n"
        # Fail before replacing if the appended file cannot be parsed back.
        try:
            parsed = tomllib.loads(updated)
        except tomllib.TOMLDecodeError as exc:
            raise SyncError(f"generated capability table is not valid TOML: {exc}") from exc
        parsed_ids = {
            str(row.get("id"))
            for row in parsed.get("capability", [])
            if isinstance(row, Mapping)
        }
        if not set(missing) <= parsed_ids:
            raise SyncError("generated capability table is missing expected ids")
        target.write_text(updated, encoding="utf-8")
        written = missing

    return SyncReport(
        objects_path=objects,
        target_path=target,
        aio_ids=aio_ids,
        target_ids=target_ids,
        missing=missing,
        extra=extra,
        written=written,
    )


def render_report(report: SyncReport) -> str:
    lines = [
        f"AIO objects: {report.objects_path} ({len(report.aio_ids)} capabilities)",
        f"target: {report.target_path} ({len(report.target_ids)} capabilities)",
        f"missing: {len(report.missing)}",
    ]
    lines.extend(f"  - {capability_id}" for capability_id in report.missing)
    lines.append(f"extra: {len(report.extra)}")
    lines.extend(f"  - {capability_id}" for capability_id in report.extra)
    if report.written:
        lines.append(f"written: {len(report.written)} entries appended")
    elif report.missing:
        lines.append("written: 0 (dry run; pass --write to append missing entries)")
    else:
        lines.append("written: 0 (already in sync)")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--objects", required=True, type=Path, help="AIO capability_objects.toml")
    parser.add_argument(
        "--target",
        type=Path,
        default=ROOT / "capabilities.toml",
        help="superagent capabilities.toml (default: repository root)",
    )
    parser.add_argument(
        "--write",
        action="store_true",
        help="append [[capability]] blocks for missing ids (never rewrites existing blocks)",
    )
    args = parser.parse_args(argv)
    try:
        report = sync(args.objects, args.target, write=args.write)
    except SyncError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    print(render_report(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
