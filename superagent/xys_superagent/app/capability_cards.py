"""Read-only §18.2 card check against the All_in_one_mcp catalog.

The §18.2 object table says the *management module* owns CapabilityCard, and
``ingest/check_ids.py`` owns the id-space guard.  That module lives in the
All_in_one_mcp tree.  Writing a card into ``data/catalog.jsonl`` from here
would do two unsafe things at once:

* bypass the publisher's ``index/catalog.json`` + ``catalog_digest`` switch, so
  the catalog and its self-check would disagree; and
* introduce provider ids (``skill:dsh-harness-tuning``,
  ``mcp:pocketnode-semantic``) that are not in the 298-row catalog yet.

So this module does not write.  It projects the same ``capabilities.toml`` rows
into §18.2 card payloads, runs the real ``python -m ingest.check_ids`` guard
(read-only, inside the MCP tree), and prints the explicit pending-merge list
plus that command's exit code.  A caller can then merge in the MCP repository,
where the catalog lock lives.

Usage::

    python3 -m xys_superagent.app.capability_cards --mcp-root /path/to/All_in_one_mcp
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Iterable

from ..adapters.capabilities_toml import (
    DEFAULT_CAPABILITIES_PATH,
    load_capabilities,
)
from .capability_runtime import capability_card

#: Hard-coded fallback for this machine only; ``--mcp-root`` or the environment
#: always win, so tests never depend on it.
DEFAULT_MCP_ROOT = Path(
    os.environ.get(
        "ALL_IN_ONE_MCP",
        "/mnt/c/Users/45140/OneDrive/Desktop/code/All_in_one_mcp",
    )
)


class CardCheckError(RuntimeError):
    """The check could not run (missing tree, bad TOML, unusable output)."""


def load_cards(capabilities_path: str | Path = DEFAULT_CAPABILITIES_PATH) -> list[dict[str, Any]]:
    """Project the capability table into §18.2 card payloads."""

    table = load_capabilities(capabilities_path)
    return [capability_card(capability) for capability in table.capabilities]


def _catalog_path(mcp_root: Path, catalog: str | Path | None) -> Path:
    return Path(catalog) if catalog is not None else mcp_root / "data" / "catalog.jsonl"


def run_check_ids(
    *,
    capabilities_path: str | Path,
    mcp_root: str | Path,
    catalog: str | Path | None = None,
    objects: str | Path | None = None,
    timeout_s: float = 120.0,
) -> tuple[int, dict[str, Any] | None, str]:
    """Run the MCP guard read-only; return ``(exit_code, report, stderr)``."""

    root = Path(mcp_root)
    if not (root / "ingest" / "check_ids.py").is_file():
        raise CardCheckError(f"not an All_in_one_mcp tree: {root}")
    catalog_path = _catalog_path(root, catalog)
    if not catalog_path.is_file():
        raise CardCheckError(f"catalog does not exist: {catalog_path}")
    command = [
        sys.executable,
        "-m",
        "ingest.check_ids",
        "--catalog",
        str(catalog_path),
        "--capabilities",
        str(capabilities_path),
    ]
    objects_path = Path(objects) if objects is not None else root / "data" / "capability_objects.toml"
    if objects_path.is_file():
        command.extend(["--objects", str(objects_path)])
    try:
        completed = subprocess.run(
            command,
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=timeout_s,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CardCheckError(f"cannot run ingest.check_ids: {exc}") from exc
    report: dict[str, Any] | None
    try:
        report = json.loads(completed.stdout) if completed.stdout.strip() else None
    except ValueError:
        report = None
    return completed.returncode, report, completed.stderr.strip()


def pending_cards(
    cards: Iterable[dict[str, Any]], report: dict[str, Any] | None
) -> list[dict[str, Any]]:
    """Cards whose provider ids the catalog does not contain yet."""

    if not report:
        return []
    missing = set(report.get("missing") or ())
    missing.update(report.get("missing_extra_providers") or ())
    pending: list[dict[str, Any]] = []
    for card in cards:
        absent = [pid for pid in card.get("provider_ids", ()) if pid in missing]
        if absent:
            pending.append({**card, "missing_provider_ids": absent})
    return pending


def check_cards(
    *,
    capabilities_path: str | Path = DEFAULT_CAPABILITIES_PATH,
    mcp_root: str | Path = DEFAULT_MCP_ROOT,
    catalog: str | Path | None = None,
    objects: str | Path | None = None,
) -> dict[str, Any]:
    """Full read-only report: cards, guard output, pending merge, exit code."""

    root = Path(mcp_root)
    cards = load_cards(capabilities_path)
    exit_code, report, stderr = run_check_ids(
        capabilities_path=capabilities_path,
        mcp_root=root,
        catalog=catalog,
        objects=objects,
    )
    pending = pending_cards(cards, report)
    return {
        "capabilities_path": str(capabilities_path),
        "mcp_root": str(root),
        "catalog": str(_catalog_path(root, catalog)),
        "check_ids_exit_code": exit_code,
        "check_ids_stderr": stderr,
        "check_ids": report,
        "cards": cards,
        "pending_merge": pending,
        "wrote_catalog": False,
        "note": (
            "catalog not written: the publisher owns index/catalog.json and "
            "catalog_digest; merging here would bypass that lock. Pending "
            "cards are listed for the MCP management CLI to merge."
        ),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Read-only check of §18.2 capability cards against the MCP catalog"
    )
    parser.add_argument("--capabilities", default=str(DEFAULT_CAPABILITIES_PATH))
    parser.add_argument("--mcp-root", default=str(DEFAULT_MCP_ROOT))
    parser.add_argument("--catalog", default=None)
    parser.add_argument("--objects", default=None)
    args = parser.parse_args(argv)
    try:
        result = check_cards(
            capabilities_path=args.capabilities,
            mcp_root=args.mcp_root,
            catalog=args.catalog,
            objects=args.objects,
        )
    except (CardCheckError, OSError) as exc:
        print(f"capability_cards: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return int(result["check_ids_exit_code"])


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "CardCheckError",
    "DEFAULT_MCP_ROOT",
    "check_cards",
    "load_cards",
    "main",
    "pending_cards",
    "run_check_ids",
]
