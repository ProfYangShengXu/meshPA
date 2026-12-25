"""Read the §18.2 object table (providers / profiles / agents) from TOML.

The file is owned by the capability management side (All_in_one_mcp's
``data/capability_objects.toml``).  This adapter only parses it; it never
writes, and it does not fall back to a second schema.  ``core/profiles.py``
holds the shape and the revision rule.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

from ..core.capabilities import CapabilityTable
from ..core.profiles import ProfileError, ProfileTable


def load_profile_table(path: str | Path) -> ProfileTable:
    target = Path(path)
    try:
        with target.open("rb") as handle:
            data = tomllib.load(handle)
    except FileNotFoundError as exc:
        raise ProfileError("PROFILE_MISSING", f"object table does not exist: {target}") from exc
    except OSError as exc:
        raise ProfileError("PROFILE_MISSING", f"cannot read object table {target}: {exc}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ProfileError("PROFILE_INVALID", f"{target} is not valid TOML: {exc}") from exc
    return ProfileTable.from_mapping(data, where=str(target))


def provider_ids_for(capabilities: CapabilityTable, capability_ids: tuple[str, ...]) -> tuple[str, ...]:
    """Expand capability ids to their provider (catalog) ids, preserving order.

    A capability with several providers contributes all of them: the gateway
    decides which implementation is healthy; the binding must contain the ids
    the session is allowed to see/call.

    The AIO object table also allows a profile to name a catalog id directly
    (``skill:arxiv``, ``tool:...``) or a wildcard (``skill:*``).  That is the
    same rule AIO's ``ingest.capability_objects.check_object_ids`` uses, so an
    already-catalog-shaped reference is kept as-is instead of being treated as
    an unknown capability id.
    """

    out: list[str] = []
    for capability_id in capability_ids:
        capability = capabilities.get(capability_id)
        if capability is None:
            if capability_id.endswith("*") or capability_id.startswith(
                ("skill:", "tool:", "mcp:", "pkg:")
            ):
                if capability_id not in out:
                    out.append(capability_id)
                continue
            raise ProfileError(
                "PROFILE_UNKNOWN_CAPABILITY",
                f"profile references capability {capability_id!r} which is not in the capability table",
            )
        for provider_id in capability.providers:
            if provider_id not in out:
                out.append(provider_id)
    return tuple(out)


__all__ = ["load_profile_table", "provider_ids_for"]
