#!/usr/bin/env python3
"""Check the capability table.

Two invariants are enforced here (design document section 3.3):

* every entry has a non-empty ``evidence`` field — a capability without a way
  to verify its result must not enter the table;
* ids are unique and structurally valid.

Run it directly, or from CI::

    python3 scripts/check_capabilities.py
    python3 scripts/check_capabilities.py --path capabilities.toml

The same check runs at application startup, so a bad table cannot be deployed
silently either.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from xys_superagent.adapters.capabilities_toml import (  # noqa: E402
    DEFAULT_CAPABILITIES_PATH,
    load_capabilities,
)
from xys_superagent.core.capabilities import CapabilityError  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--path",
        type=Path,
        default=DEFAULT_CAPABILITIES_PATH,
        help="capability table to check (default: repository root capabilities.toml)",
    )
    args = parser.parse_args(argv)
    try:
        table = load_capabilities(args.path)
        table.require_evidence()
    except CapabilityError as exc:
        print(f"VIOLATION {exc}")
        print("FAILED: the capability table is not usable")
        return 1
    print(
        f"capabilities: {len(table.capabilities)} entries, "
        f"ids={len(table.ids)}, all with evidence"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
