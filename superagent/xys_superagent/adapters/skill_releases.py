"""The use-side half of A11's publish protocol.

A11 publishes an immutable skill snapshot and writes ``index/catalog.json``
inside All_in_one_mcp.  The publishing side stopped there: nothing on the use
side (superagent) read the new ``(skill_id, skill_digest)`` back, so a task
could name a skill capability and be dispatched with no evidence that the
version it was written against still exists.

This module is the read side, plus the small hook that runs *after* a
successful publish:

* :func:`sync_releases` reads the catalog the publisher just switched in,
  verifies the catalog's own digest, and appends one
  ``(skill_id, digest, revision)`` record per skill to a local registry.
  A new digest bumps ``revision``; re-running the hook on the same digest is
  idempotent.
* :func:`read_release` raises :class:`SkillReleaseMissing` when the registry
  or the skill entry is absent.  It never falls back to "latest".
* :func:`verify_release` re-reads the catalog and refuses a registry entry
  whose digest no longer matches it (a tampered registry or a switched
  catalog), raising :class:`SkillReleaseTampered`.

Nothing here writes into All_in_one_mcp.  The catalog is its file; this is a
reader.  That keeps the id space and the publish lock in one owner.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping

REGISTRY_FORMAT = 1
CATALOG_FORMAT = 1

#: Fields MCP's ``ingest.publish._catalog_projection`` hashes.  Kept in the
#: same order and shape so the two implementations agree on the digest.
_CATALOG_KEYS = (
    "skill_id",
    "skill_digest",
    "display_version",
    "source",
    "hosts",
    "scope",
    "base_digest",
    "evidence",
)


class SkillReleaseError(RuntimeError):
    """The release registry cannot be read or trusted."""


class SkillReleaseMissing(SkillReleaseError):
    """The registry has no entry for the skill the task asked for."""


class SkillReleaseTampered(SkillReleaseError):
    """The registry and the published catalog disagree about the digest."""


@dataclass(frozen=True)
class SkillRelease:
    """One use-side pin: this skill, this digest, this revision."""

    skill_id: str
    digest: str
    revision: int
    catalog_digest: str = ""
    recorded_at: float = 0.0

    def __post_init__(self) -> None:
        if not isinstance(self.skill_id, str) or not self.skill_id.strip():
            raise SkillReleaseError("release.skill_id must be a non-empty string")
        if not isinstance(self.digest, str) or not self.digest.strip():
            raise SkillReleaseError("release.digest must be a non-empty string")
        if not isinstance(self.revision, int) or isinstance(self.revision, bool):
            raise SkillReleaseError("release.revision must be an integer")
        if self.revision < 1:
            raise SkillReleaseError("release.revision must be >= 1")

    def to_dict(self) -> dict[str, Any]:
        return {
            "skill_id": self.skill_id,
            "digest": self.digest,
            "revision": self.revision,
            "catalog_digest": self.catalog_digest,
            "recorded_at": self.recorded_at,
        }

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> "SkillRelease":
        if not isinstance(data, Mapping):
            raise SkillReleaseError("a release record must be a mapping")
        try:
            revision = int(data.get("revision", 1))
        except (TypeError, ValueError) as exc:
            raise SkillReleaseError("release.revision is not an integer") from exc
        return cls(
            skill_id=str(data.get("skill_id", "")),
            digest=str(data.get("digest", "")),
            revision=revision,
            catalog_digest=str(data.get("catalog_digest", "")),
            recorded_at=float(data.get("recorded_at", 0.0) or 0.0),
        )


def _canonical(value: Any) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


def catalog_projection(entries: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """The exact projection MCP hashes; see ``ingest.publish``."""

    skills: list[dict[str, Any]] = []
    for entry in sorted(entries, key=lambda item: str(item.get("skill_id", ""))):
        item = {key: entry.get(key) for key in _CATALOG_KEYS}
        item["hosts"] = sorted(str(x) for x in (item.get("hosts") or []))
        item["scope"] = sorted(str(x) for x in (item.get("scope") or []))
        item["evidence"] = sorted(str(x) for x in (item.get("evidence") or []))
        skills.append(item)
    return {"format": CATALOG_FORMAT, "skills": skills}


def catalog_digest(entries: Iterable[Mapping[str, Any]]) -> str:
    return "sha256:" + hashlib.sha256(_canonical(catalog_projection(entries))).hexdigest()


def load_catalog(catalog_path: str | Path) -> dict[str, Any]:
    """Read a published catalog and verify its own digest before trusting it."""

    path = Path(catalog_path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise SkillReleaseMissing(f"skill catalog does not exist: {path}") from exc
    except (OSError, ValueError) as exc:
        raise SkillReleaseError(f"cannot read skill catalog {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise SkillReleaseError(f"skill catalog root is not an object: {path}")
    expected = str(data.get("catalog_digest", ""))
    actual = catalog_digest(data.get("entries") or [])
    if expected != actual:
        raise SkillReleaseTampered(
            f"skill catalog digest mismatch: recorded {expected or '(missing)'}, "
            f"recomputed {actual}"
        )
    return data


def _read_registry(registry_path: str | Path) -> dict[str, Any]:
    path = Path(registry_path)
    if not path.is_file():
        return {"format": REGISTRY_FORMAT, "releases": []}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SkillReleaseError(f"cannot read release registry {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise SkillReleaseError(f"release registry root is not an object: {path}")
    records = data.get("releases")
    if not isinstance(records, list):
        raise SkillReleaseError(f"release registry has no releases array: {path}")
    return {"format": int(data.get("format", REGISTRY_FORMAT)), "releases": records}


def _write_registry(registry_path: str | Path, releases: list[dict[str, Any]]) -> None:
    """Atomic replace: a reader never sees a half-written registry."""

    path = Path(registry_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(
        {"format": REGISTRY_FORMAT, "releases": releases},
        ensure_ascii=False,
        indent=2,
        sort_keys=True,
    ) + "\n"
    fd, temp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
    finally:
        if temp_path.exists():
            temp_path.unlink(missing_ok=True)


def sync_releases(
    catalog_path: str | Path,
    registry_path: str | Path,
    *,
    now: float | None = None,
) -> list[SkillRelease]:
    """Hook run after a successful publish: pin every catalog entry locally.

    The catalog is verified first.  A skill whose digest changed gets the next
    revision; the same digest keeps its revision, so a retried hook cannot make
    a version look newer than it is.
    """

    catalog = load_catalog(catalog_path)
    entries = list(catalog.get("entries") or [])
    current = _read_registry(registry_path)
    existing = {
        str(item.get("skill_id", "")): item
        for item in current["releases"]
        if isinstance(item, dict)
    }
    stamp = time.time() if now is None else float(now)
    updated: list[dict[str, Any]] = []
    result: list[SkillRelease] = []
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        skill_id = str(entry.get("skill_id", "")).strip()
        digest = str(entry.get("skill_digest", "")).strip()
        if not skill_id or not digest:
            raise SkillReleaseError(
                f"catalog entry is missing skill_id/skill_digest: {entry!r}"
            )
        prior = existing.get(skill_id)
        revision = 1
        if prior is not None:
            try:
                prior_revision = int(prior.get("revision", 1))
            except (TypeError, ValueError):
                prior_revision = 1
            same = str(prior.get("digest", "")) == digest
            revision = prior_revision if same else prior_revision + 1
        release = SkillRelease(
            skill_id=skill_id,
            digest=digest,
            revision=max(1, revision),
            catalog_digest=str(catalog.get("catalog_digest", "")),
            recorded_at=stamp,
        )
        updated.append(release.to_dict())
        result.append(release)
    # Skills that dropped out of the catalog are removed from the use side:
    # it may not keep serving a version the publisher no longer lists.
    _write_registry(registry_path, updated)
    return result


def read_release(registry_path: str | Path, skill_id: str) -> SkillRelease:
    """Read one pin.  Missing is an error; it never means "use the latest"."""

    if not isinstance(skill_id, str) or not skill_id.strip():
        raise SkillReleaseMissing("skill_id must be a non-empty string")
    data = _read_registry(registry_path)
    if not Path(registry_path).is_file():
        raise SkillReleaseMissing(
            f"release registry does not exist: {registry_path}; "
            "publish the skill and run the publish hook first"
        )
    for item in data["releases"]:
        if isinstance(item, Mapping) and str(item.get("skill_id", "")) == skill_id:
            return SkillRelease.from_mapping(item)
    raise SkillReleaseMissing(f"no published release for skill {skill_id!r}")


def verify_release(release: SkillRelease, catalog_path: str | Path) -> SkillRelease:
    """Refuse a pin the published catalog no longer agrees with."""

    if not isinstance(release, SkillRelease):
        raise SkillReleaseError("verify_release() needs a SkillRelease")
    catalog = load_catalog(catalog_path)
    for entry in catalog.get("entries") or []:
        if not isinstance(entry, Mapping):
            continue
        if str(entry.get("skill_id", "")) != release.skill_id:
            continue
        published = str(entry.get("skill_digest", ""))
        if published != release.digest:
            raise SkillReleaseTampered(
                f"skill {release.skill_id!r} was pinned at {release.digest!r} "
                f"but the published catalog says {published!r}"
            )
        return release
    raise SkillReleaseTampered(
        f"skill {release.skill_id!r} is pinned but no longer in the published catalog"
    )


def resolve_release(
    registry_path: str | Path, catalog_path: str | Path, skill_id: str
) -> SkillRelease:
    """Read and verify in one step: the only form a caller should use."""

    return verify_release(read_release(registry_path, skill_id), catalog_path)


def main(argv: list[str] | None = None) -> int:
    """Publish-side hook CLI: run after ``ingest.publish --apply`` succeeds.

    ``python3 -m xys_superagent.adapters.skill_releases --catalog <index> \\
        --registry <use-side file>``

    Exit 0 means every catalog entry is pinned and readable; any error is
    printed and returns non-zero instead of leaving the use side stale.
    """

    import argparse
    import sys

    parser = argparse.ArgumentParser(
        description="Pin a successful MCP skill publish for the use side"
    )
    parser.add_argument("--catalog", required=True, help="MCP index/catalog.json")
    parser.add_argument("--registry", required=True, help="use-side release registry")
    args = parser.parse_args(argv)
    try:
        releases = sync_releases(args.catalog, args.registry)
    except SkillReleaseError as exc:
        print(f"skill_releases: {exc}", file=sys.stderr)
        return 2
    for release in releases:
        print(
            f"{release.skill_id}\t{release.digest}\trevision={release.revision}",
            file=sys.stdout,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "SkillRelease",
    "SkillReleaseError",
    "SkillReleaseMissing",
    "SkillReleaseTampered",
    "catalog_digest",
    "catalog_projection",
    "load_catalog",
    "main",
    "read_release",
    "resolve_release",
    "sync_releases",
    "verify_release",
]
