"""Read the capability table from TOML.

TOML is used because the standard library already parses it (``tomllib``) and
the rest of this project's configuration is TOML too.  YAML would need a
third-party dependency for no gain here.

The table lives at the repository root (``capabilities.toml``) so that it is
one file a person can read and edit without touching code.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

from ..core.capabilities import CapabilityError, CapabilityTable

#: ``.../xys_superagent/adapters/capabilities_toml.py`` -> repository root.
DEFAULT_CAPABILITIES_PATH = Path(__file__).resolve().parents[2] / "capabilities.toml"


def load_capabilities(path: str | Path | None = None) -> CapabilityTable:
    """Parse the table at ``path`` (default: the repository root)."""

    target = Path(path) if path is not None else DEFAULT_CAPABILITIES_PATH
    try:
        with target.open("rb") as handle:
            data = tomllib.load(handle)
    except FileNotFoundError as exc:
        raise CapabilityError(f"capability table does not exist: {target}") from exc
    except OSError as exc:
        raise CapabilityError(f"cannot read capability table {target}: {exc}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise CapabilityError(f"{target} is not valid TOML: {exc}") from exc
    return CapabilityTable.from_mapping(data, where=str(target))


__all__ = ["DEFAULT_CAPABILITIES_PATH", "load_capabilities"]
