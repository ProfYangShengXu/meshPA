"""单技能发布协议：候选目录 → 规范清单摘要 → 只读快照 → 版本锁 → 加载事件。

对应评审 §17.3 的五步与工单 A11：

1. 候选目录``candidates/<skill_id>/<candidate_id>/``只放正文与依赖，元数据放同级
   ``.candidate.json``；摘要按相对路径 + 文件内容生成，不依赖 mtime / Git 提交号。
2. ``publish`` 先校验候选基线仍是当前发布版本、引用文件存在、宿主与 scope 没有
   扩张，然后写一份不可变快照 ``published/<skill_id>/<skill_digest>/``。
3. 索引 ``index/catalog.json`` 同时固定 ``catalog_digest`` 与每个技能的
   ``skill_digest``；旧的 catalog 快照保留在 ``index/catalogs/``，旧任务可继续解析。
4. 加载事件追加到 ``events/loading.jsonl``，记录 caller / session / skill / digest /
   结果；宿主验收后再用 ``record_outcome`` 追加 outcome，不把「加载成功」当成
   「任务成功」。

本模块只做离线 CLI，不启动常驻服务，也不改 Hermes 的编辑流程。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from core import digest as digests

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SKILLS_DIR = ROOT / "data" / "skills"
INDEX_FORMAT = 1
REFERENCE_RE = re.compile(r"\b(?:references|scripts|assets)/[A-Za-z0-9._/-]+")
SOURCE_PREFIXES = ("references/", "scripts/", "assets/")


class PublishError(RuntimeError):
    """发布被拒绝或校验失败。"""


class VersionExpired(PublishError):
    """请求的版本不在发布目录里。必须显式报错，不许回退到最新版本。"""

    def __init__(self, skill_id: str, requested: str, available: Iterable[str] = ()) -> None:
        self.skill_id = skill_id
        self.requested = requested
        self.available = list(available)
        super().__init__(
            f"版本失效：{skill_id} 请求 {requested or '（未提供）'}，"
            f"可用 {self.available or '无'}"
        )


class SnapshotTampered(PublishError):
    """发布目录还在，但内容与清单不一致。"""

    def __init__(self, skill_id: str, digest: str, problems: Iterable[dict[str, str]] = ()) -> None:
        self.skill_id = skill_id
        self.digest = digest
        self.problems = list(problems)
        super().__init__(f"快照校验失败：{skill_id} {digest} 差异 {self.problems[:5]}")


# ---------------------------------------------------------------------------
# 路径与 JSON
# ---------------------------------------------------------------------------


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def encode_component(value: str) -> str:
    """把摘要这类逻辑名编码成跨平台安全的单级路径组件。

    唯一真源：所有落盘目录 / 文件名都走这里，而不是直接把 ``sha256:...``
    当目录名（Windows 上冒号非法，WinError 267）。幂等：对已编码值再调用不变。
    """

    return str(value).replace(":", "-")


def digest_from_component(name: str) -> str:
    """读取侧把新名 ``sha256-...`` / 旧名 ``sha256:...`` 归一到同一个摘要。"""

    text = str(name)
    # WSL/DrvFs 上旧冒号名在 Windows 侧会显示成 U+F03A，读取时一并认。
    if "\uf03a" in text:
        text = text.replace("\uf03a", ":")
    if text.startswith("sha256-"):
        text = "sha256:" + text[len("sha256-") :]
    return text


def _component_candidates(digest: str) -> list[str]:
    canonical = digest_from_component(digest)
    candidates: list[str] = []
    for name in (encode_component(canonical), canonical):
        if name not in candidates:
            candidates.append(name)
    return candidates


def _find_component(parent: Path, digest: str, suffix: str = "") -> Path | None:
    """先试新编码名，再试旧冒号名（含 Windows 侧看到的 U+F03A 形态）。"""

    if not parent.is_dir():
        return None
    canonical = digest_from_component(digest)
    candidates = _component_candidates(canonical)
    for name in candidates:
        target = parent / f"{name}{suffix}"
        try:
            if target.exists():
                return target
        except OSError:
            continue
    # 某些文件系统/挂载层对旧名字的呈现方式不同，退回按目录项归一匹配。
    try:
        entries = list(parent.iterdir())
    except OSError:
        return None
    for name in candidates:
        expected = f"{name}{suffix}"
        for entry in entries:
            if entry.name == expected:
                return entry
    for entry in entries:
        if suffix and not entry.name.endswith(suffix):
            continue
        base = entry.name[: -len(suffix)] if suffix else entry.name
        if digest_from_component(base) == canonical:
            return entry
    return None


def _skills(skills_dir: str | Path) -> Path:
    return Path(skills_dir)


def index_path(skills_dir: str | Path) -> Path:
    return _skills(skills_dir) / "index" / "catalog.json"


def catalogs_dir(skills_dir: str | Path) -> Path:
    return _skills(skills_dir) / "index" / "catalogs"


def manifests_dir(skills_dir: str | Path) -> Path:
    return _skills(skills_dir) / "index" / "manifests"


def published_dir(skills_dir: str | Path) -> Path:
    return _skills(skills_dir) / "published"


def candidates_dir(skills_dir: str | Path) -> Path:
    return _skills(skills_dir) / "candidates"


def events_path(skills_dir: str | Path) -> Path:
    return _skills(skills_dir) / "events" / "loading.jsonl"


def _read_json(path: str | Path) -> dict[str, Any]:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise PublishError(f"无法读取 JSON {path}：{exc}") from exc
    if not isinstance(data, dict):
        raise PublishError(f"JSON 根不是对象：{path}")
    return data


def write_json_atomic(path: str | Path, value: Any) -> str:
    """同目录临时文件 + fsync + os.replace，返回写入内容的 sha256。"""

    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    fd, temp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(temp_path, target)
    finally:
        if temp_path.exists():
            temp_path.unlink(missing_ok=True)
    return digests.sha256_file(target)


# ---------------------------------------------------------------------------
# 规范清单摘要
# ---------------------------------------------------------------------------


def skill_manifest(skill_dir: str | Path) -> dict[str, Any]:
    return digests.manifest_of(skill_dir)


def skill_digest(skill_dir: str | Path) -> str:
    return digests.manifest_digest(skill_manifest(skill_dir))


def _catalog_projection(entries: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """catalog_digest 的规范投影：排除 published_at 这类易变字段。"""

    keys = ("skill_id", "skill_digest", "display_version", "source", "hosts", "scope", "base_digest", "evidence")
    skills = []
    for entry in sorted(entries, key=lambda item: str(item.get("skill_id", ""))):
        item = {key: entry.get(key) for key in keys}
        item["hosts"] = sorted(str(x) for x in (item.get("hosts") or []))
        item["scope"] = sorted(str(x) for x in (item.get("scope") or []))
        item["evidence"] = sorted(str(x) for x in (item.get("evidence") or []))
        skills.append(item)
    return {"format": INDEX_FORMAT, "skills": skills}


def catalog_digest(entries: Iterable[dict[str, Any]]) -> str:
    return digests.digest_of(_catalog_projection(entries))


def load_index(skills_dir: str | Path) -> dict[str, Any] | None:
    """读取当前发布索引；索引自身摘要不一致直接拒绝。"""

    path = index_path(skills_dir)
    if not path.is_file():
        return None
    index = _read_json(path)
    expected = str(index.get("catalog_digest", ""))
    actual = catalog_digest(index.get("entries") or [])
    if expected != actual:
        raise PublishError(f"发布索引摘要不一致：记录 {expected}，重算 {actual}")
    return index


def load_catalog_snapshot(skills_dir: str | Path, digest: str) -> dict[str, Any] | None:
    canonical = digest_from_component(digest)
    path = _find_component(catalogs_dir(skills_dir), canonical, ".json")
    if path is None or not path.is_file():
        return None
    snapshot = _read_json(path)
    if str(snapshot.get("catalog_digest", "")) != canonical:
        raise PublishError(f"catalog 快照自述摘要不一致：{path}")
    return snapshot


# ---------------------------------------------------------------------------
# 候选目录
# ---------------------------------------------------------------------------


def _normalise(values: Iterable[str] | None) -> list[str]:
    return sorted({str(value).strip() for value in (values or []) if str(value).strip()})


def _copy_tree(source: Path, target: Path) -> str:
    manifest = digests.manifest_of(source)
    for item in manifest["files"]:
        dest = target / item["path"]
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source / item["path"], dest)
        # copy2 会连 0444 只读位一起复制；候选目录必须可编辑，发布时再收紧。
        try:
            os.chmod(dest, 0o644)
        except OSError:
            pass
    copied = digests.manifest_digest(digests.manifest_of(target))
    expected = digests.manifest_digest(manifest)
    if copied != expected:
        raise PublishError(f"复制后摘要不一致：{copied} != {expected}")
    return copied


def _check_source(source: Path) -> None:
    if not source.is_dir():
        raise PublishError(f"技能目录不存在：{source}")
    if not (source / "SKILL.md").is_file():
        raise PublishError(f"技能目录缺少 SKILL.md：{source}")
    for path in source.rglob("*"):
        if path.is_symlink():
            raise PublishError(f"技能目录含符号链接，拒绝发布：{path}")


def check_references(skill_dir: str | Path) -> list[str]:
    """检查 SKILL.md 里写到的 references/ scripts/ assets/ 路径是否都随发布。"""

    root = Path(skill_dir)
    missing: list[str] = []
    for skill_md in ("SKILL.md", "skill.md"):
        path = root / skill_md
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        for match in REFERENCE_RE.findall(text):
            if not match.startswith(SOURCE_PREFIXES):
                continue
            if not (root / match).is_file():
                missing.append(match)
    return sorted(set(missing))


def make_candidate(
    source: str | Path,
    skills_dir: str | Path = DEFAULT_SKILLS_DIR,
    *,
    skill_id: str = "",
    hosts: Iterable[str] | None = None,
    scope: Iterable[str] | None = None,
    evidence: Iterable[str] | None = None,
    base_digest: str = "",
    display_version: str = "",
    candidate_id: str = "",
) -> dict[str, Any]:
    """把来源技能复制成候选目录；不改来源目录。"""

    source_path = Path(source).resolve()
    _check_source(source_path)
    skill_id = (skill_id or source_path.name).strip()
    if not skill_id:
        raise PublishError("skill_id 不能为空")
    base = base_digest or skill_digest(source_path)
    candidate_id = candidate_id or (
        f"{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-"
        f"{base.split(':')[-1][:8]}-{uuid.uuid4().hex[:4]}"
    )
    content = candidates_dir(skills_dir) / skill_id / candidate_id
    if content.exists():
        raise PublishError(f"候选目录已存在：{content}")
    content.parent.mkdir(parents=True, exist_ok=True)
    content.mkdir(parents=True)
    copied = _copy_tree(source_path, content)
    metadata = {
        "skill_id": skill_id,
        "candidate_id": candidate_id,
        "candidate_digest": copied,
        "base_digest": base,
        "display_version": display_version,
        "source": str(source_path),
        "source_digest": skill_digest(source_path),
        "hosts": _normalise(hosts),
        "scope": _normalise(scope),
        "evidence": _normalise(evidence),
        "created_at": _now(),
    }
    meta_path = content.with_name(f"{candidate_id}.candidate.json")
    write_json_atomic(meta_path, metadata)
    return {
        "candidate": str(content),
        "metadata": str(meta_path),
        "skill_id": skill_id,
        "base_digest": base,
        "candidate_digest": copied,
        "source": str(source_path),
    }


def _candidate_metadata(candidate: str | Path) -> tuple[Path, dict[str, Any]]:
    path = Path(candidate)
    if path.suffix == ".json" and path.is_file():
        meta = _read_json(path)
        content = path.with_name(str(meta.get("candidate_id") or path.stem))
        return content, meta
    content = path
    meta_path = content.with_name(f"{content.name}.candidate.json")
    if not meta_path.is_file():
        raise PublishError(f"候选目录缺少元数据：{meta_path}")
    return content, _read_json(meta_path)


# ---------------------------------------------------------------------------
# 发布
# ---------------------------------------------------------------------------


def _entry_for(entries: Iterable[dict[str, Any]], skill_id: str) -> dict[str, Any] | None:
    for entry in entries:
        if str(entry.get("skill_id", "")) == skill_id:
            return entry
    return None


def _available(skills_dir: str | Path, skill_id: str) -> list[str]:
    root = published_dir(skills_dir) / skill_id
    if not root.is_dir():
        return []
    return sorted(
        {
            digest_from_component(path.name)
            for path in root.iterdir()
            if path.is_dir() and not path.name.startswith(".")
        }
    )


def publish(
    candidate: str | Path,
    skills_dir: str | Path = DEFAULT_SKILLS_DIR,
    *,
    apply: bool = False,
) -> dict[str, Any]:
    """把候选发布成不可变快照并切换索引；默认只出计划（dry-run）。"""

    content, meta = _candidate_metadata(candidate)
    if not content.is_dir():
        raise PublishError(f"候选内容目录不存在：{content}")
    skill_id = str(meta.get("skill_id", "")).strip()
    if not skill_id:
        raise PublishError("候选元数据缺少 skill_id")
    missing = check_references(content)
    if missing:
        raise PublishError(f"候选引用了未随发布文件的路径：{missing}")

    current_index = load_index(skills_dir)
    entries = list((current_index or {}).get("entries") or [])
    current = _entry_for(entries, skill_id)
    before_catalog = str((current_index or {}).get("catalog_digest", ""))

    base = str(meta.get("base_digest", ""))
    source = Path(str(meta.get("source", "")))
    if current is not None:
        if base != str(current.get("skill_digest", "")):
            raise PublishError(
                f"过期基线：候选基于 {base or '（空）'}，当前已发布 "
                f"{current.get('skill_digest', '')}；请在新基线上重新合并候选"
            )
    elif base and source.is_dir():
        # 首次发布：来源目录若已被别人改过，候选就不再基于当前基线。
        if skill_digest(source) != base:
            raise PublishError(f"来源基线已变化：{source} 不再是 {base}")

    hosts = _normalise(meta.get("hosts"))
    scope = _normalise(meta.get("scope"))
    expansion: dict[str, list[str]] = {}
    if current is not None:
        old_hosts = set(str(x) for x in (current.get("hosts") or []))
        old_scope = set(str(x) for x in (current.get("scope") or []))
        added_hosts = sorted(set(hosts) - old_hosts)
        added_scope = sorted(set(scope) - old_scope)
        if added_hosts or added_scope:
            expansion = {"hosts": added_hosts, "scope": added_scope}
            raise PublishError(f"候选扩大了权限，拒绝发布：{expansion}")

    digest = skill_digest(content)
    component = encode_component(digest)
    snapshot = published_dir(skills_dir) / skill_id / component
    manifest_path = manifests_dir(skills_dir) / skill_id / f"{component}.json"
    reused = snapshot.is_dir()
    if reused:
        if not manifest_path.is_file():
            raise PublishError(f"快照已存在但缺少清单：{manifest_path}")
        problems = digests.verify_manifest(snapshot, _read_json(manifest_path))
        if problems:
            raise SnapshotTampered(skill_id, digest, problems)

    display_version = str(meta.get("display_version") or (current or {}).get("display_version") or "")
    entry = {
        "skill_id": skill_id,
        "skill_digest": digest,
        "display_version": display_version,
        "source": str(meta.get("source", "")),
        "hosts": hosts,
        "scope": scope,
        "base_digest": base,
        "evidence": _normalise(meta.get("evidence")),
        "published_at": _now(),
    }
    others = [item for item in entries if str(item.get("skill_id", "")) != skill_id]
    next_entries = others + [entry]
    after_catalog = catalog_digest(next_entries)

    result: dict[str, Any] = {
        "skill_id": skill_id,
        "candidate": str(content),
        "skill_digest": digest,
        "base_digest": base,
        "before_catalog_digest": before_catalog,
        "after_catalog_digest": after_catalog,
        "snapshot": str(snapshot),
        "snapshot_reused": reused,
        "display_version": display_version,
        "hosts": hosts,
        "scope": scope,
        "expansion": expansion,
        "applied": False,
    }
    if not apply:
        return result

    if not reused:
        _publish_snapshot(content, snapshot, manifest_path, digest)
    catalog_snapshot = {
        "format": INDEX_FORMAT,
        "catalog_digest": after_catalog,
        "published_at": _now(),
        "entries": next_entries,
    }
    write_json_atomic(
        catalogs_dir(skills_dir) / f"{encode_component(after_catalog)}.json",
        catalog_snapshot,
    )
    write_json_atomic(
        index_path(skills_dir),
        {
            "format": INDEX_FORMAT,
            "catalog_digest": after_catalog,
            "published_at": _now(),
            "entries": next_entries,
        },
    )
    result["applied"] = True
    return result


def _publish_snapshot(content: Path, snapshot: Path, manifest_path: Path, digest: str) -> None:
    snapshot.parent.mkdir(parents=True, exist_ok=True)
    temp = snapshot.parent / f".tmp-{snapshot.name}-{uuid.uuid4().hex[:8]}"
    try:
        temp.mkdir()
        copied = _copy_tree(content, temp)
        if copied != digest:
            raise PublishError(f"快照复制后摘要不一致：{copied} != {digest}")
        manifest = digests.manifest_of(temp)
        if digests.manifest_digest(manifest) != digest:
            raise PublishError("快照清单摘要不一致")
        # 先把清单写进索引区，再让快照目录出现在正式路径上。
        write_json_atomic(manifest_path, manifest)
        os.replace(temp, snapshot)
    finally:
        if temp.exists():
            shutil.rmtree(temp, ignore_errors=True)
    # 只读位是尽力而为：DrvFs 上目录 chmod 可能不生效，真正的防线是加载前重算清单。
    for path in [snapshot, *snapshot.rglob("*")]:
        try:
            os.chmod(path, 0o555 if path.is_dir() else 0o444)
        except OSError:
            pass


def resolve(skills_dir: str | Path, skill_id: str, digest: str) -> dict[str, Any]:
    """按 skill_id + digest 解析快照；失败必须显式报错，不许回退到最新。"""

    available = _available(skills_dir, skill_id)
    if not digest:
        raise VersionExpired(skill_id, "", available)
    canonical = digest_from_component(digest)
    snapshot = _find_component(published_dir(skills_dir) / skill_id, canonical)
    if snapshot is None or not snapshot.is_dir():
        raise VersionExpired(skill_id, digest, available)
    manifest_path = _find_component(manifests_dir(skills_dir) / skill_id, canonical, ".json")
    if manifest_path is None or not manifest_path.is_file():
        raise SnapshotTampered(skill_id, digest, [{"path": "manifest", "problem": "missing"}])
    manifest = _read_json(manifest_path)
    problems = digests.verify_manifest(snapshot, manifest)
    if problems:
        raise SnapshotTampered(skill_id, digest, problems)
    return {
        "skill_id": skill_id,
        "skill_digest": canonical,
        "path": str(snapshot),
        "manifest": str(manifest_path),
        "manifest_digest": digests.manifest_digest(manifest),
        "files": [item["path"] for item in manifest.get("files") or []],
    }


# ---------------------------------------------------------------------------
# 加载事件
# ---------------------------------------------------------------------------


def record_loading(
    skills_dir: str | Path,
    *,
    caller: str,
    skill_id: str,
    skill_digest: str,
    catalog_digest: str = "",
    session: str = "",
    file_path: str = "",
    result: str = "ok",
    detail: str = "",
) -> dict[str, Any]:
    event = {
        "type": "loading",
        "event_id": "evt_" + uuid.uuid4().hex[:16],
        "ts": _now(),
        "caller": caller or "unknown",
        "session": session,
        "skill_id": skill_id,
        "skill_digest": skill_digest,
        "catalog_digest": catalog_digest,
        "file_path": file_path,
        "result": result,
        "detail": detail[:500],
    }
    _append_event(skills_dir, event)
    return event


def record_outcome(
    skills_dir: str | Path,
    event_id: str,
    outcome: str,
    *,
    detail: str = "",
) -> dict[str, Any]:
    event = {
        "type": "outcome",
        "event_id": "evt_" + uuid.uuid4().hex[:16],
        "ts": _now(),
        "ref_event_id": event_id,
        "outcome": outcome,
        "detail": detail[:500],
    }
    _append_event(skills_dir, event)
    return event


def _append_event(skills_dir: str | Path, event: dict[str, Any]) -> None:
    path = events_path(skills_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(event, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    try:
        os.write(fd, line.encode("utf-8"))
    finally:
        os.close(fd)


def read_events(skills_dir: str | Path, *, skill_id: str = "", kind: str = "") -> list[dict[str, Any]]:
    path = events_path(skills_dir)
    if not path.is_file():
        return []
    events: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        if kind and event.get("type") != kind:
            continue
        if skill_id and event.get("skill_id") != skill_id:
            continue
        events.append(event)
    return events


def usage_summary(skills_dir: str | Path, skill_id: str) -> dict[str, Any]:
    """只靠加载事件统计使用，不读 Hermes 的本地使用账。"""

    loads = [e for e in read_events(skills_dir, skill_id=skill_id, kind="loading") if e.get("result") == "ok"]
    callers: dict[str, int] = {}
    for event in loads:
        caller = str(event.get("caller") or "unknown")
        callers[caller] = callers.get(caller, 0) + 1
    return {
        "skill_id": skill_id,
        "loads": len(loads),
        "callers": callers,
        "last_loaded_at": loads[-1]["ts"] if loads else "",
        "event_ids": [str(event.get("event_id", "")) for event in loads],
    }


def archive_guard(skills_dir: str | Path, skill_id: str, *, hermes_usage: int = 0) -> dict[str, Any]:
    """归档判据：共享加载事件与本地使用账任一有记录，就不自动归档。"""

    summary = usage_summary(skills_dir, skill_id)
    archive = summary["loads"] == 0 and hermes_usage == 0
    reason = (
        "无任何加载记录，可进入归档候选"
        if archive
        else f"有 {summary['loads']} 次共享加载（caller={summary['callers']}，"
        f"本地账 {hermes_usage}），不得因本地统计盲区被误归档"
    )
    return {"archive": archive, "reason": reason, "usage": summary, "hermes_usage": hermes_usage}


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _normalise_args(values: list[str] | None, sep: str = ",") -> list[str]:
    out: list[str] = []
    for value in values or []:
        out.extend(part.strip() for part in value.split(sep))
    return _normalise(out)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="单技能发布：候选 → 清单摘要 → 只读快照 → 版本锁")
    parser.add_argument("--skills-dir", default=str(DEFAULT_SKILLS_DIR))
    sub = parser.add_subparsers(dest="command", required=True)

    cand = sub.add_parser("candidate", help="从来源目录生成候选")
    cand.add_argument("--source", required=True)
    cand.add_argument("--skill-id", default="")
    cand.add_argument("--hosts", action="append", default=[])
    cand.add_argument("--scope", action="append", default=[])
    cand.add_argument("--evidence", action="append", default=[])
    cand.add_argument("--base-digest", default="")
    cand.add_argument("--display-version", default="")
    cand.add_argument("--candidate-id", default="")

    pub = sub.add_parser("publish", help="发布候选（默认 dry-run）")
    pub.add_argument("--candidate", required=True)
    pub.add_argument("--apply", action="store_true", help="实际写快照并切换索引")

    sub.add_parser("index", help="打印当前发布索引")

    res = sub.add_parser("resolve", help="解析 skill_id + digest")
    res.add_argument("--skill-id", required=True)
    res.add_argument("--digest", required=True)

    load = sub.add_parser("load", help="按锁定版本加载文件并记录加载事件")
    load.add_argument("--skill-id", required=True)
    load.add_argument("--digest", required=True)
    load.add_argument("--caller", default="unknown")
    load.add_argument("--session", default="")
    load.add_argument("--catalog-digest", default="")
    load.add_argument("--file", default="SKILL.md")

    ev = sub.add_parser("events", help="打印加载事件")
    ev.add_argument("--skill-id", default="")

    out = sub.add_parser("outcome", help="为一次加载追加宿主验收结果")
    out.add_argument("--event-id", required=True)
    out.add_argument("--outcome", required=True)
    out.add_argument("--detail", default="")

    use = sub.add_parser("usage", help="按 skill_id 统计共享加载与归档判据")
    use.add_argument("--skill-id", required=True)
    use.add_argument("--hermes-usage", type=int, default=0)

    args = parser.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")

    try:
        if args.command == "candidate":
            result = make_candidate(
                args.source,
                args.skills_dir,
                skill_id=args.skill_id,
                hosts=_normalise_args(args.hosts),
                scope=_normalise_args(args.scope),
                evidence=_normalise_args(args.evidence),
                base_digest=args.base_digest,
                display_version=args.display_version,
                candidate_id=args.candidate_id,
            )
        elif args.command == "publish":
            result = publish(args.candidate, args.skills_dir, apply=args.apply)
        elif args.command == "index":
            index = load_index(args.skills_dir)
            result = index or {"format": INDEX_FORMAT, "catalog_digest": "", "entries": []}
        elif args.command == "resolve":
            result = resolve(args.skills_dir, args.skill_id, args.digest)
        elif args.command == "load":
            resolved = resolve(args.skills_dir, args.skill_id, args.digest)
            base = Path(resolved["path"])
            raw = str(args.file or "SKILL.md").replace("\\", "/")
            if raw.startswith("/") or ".." in Path(raw).parts:
                raise PublishError(f"file 必须是快照内相对路径：{raw}")
            target = (base / raw).resolve()
            if base.resolve() != target and base.resolve() not in target.parents:
                raise PublishError(f"file 越界：{raw}")
            if not target.is_file():
                raise PublishError(f"快照内文件不存在：{raw}")
            text = target.read_text(encoding="utf-8")
            event = record_loading(
                args.skills_dir,
                caller=args.caller,
                session=args.session,
                skill_id=args.skill_id,
                skill_digest=args.digest,
                catalog_digest=args.catalog_digest,
                file_path=raw,
                result="ok",
            )
            sys.stdout.write(text)
            print(
                json.dumps({"event_id": event["event_id"], "caller": event["caller"]}, ensure_ascii=False),
                file=sys.stderr,
            )
            return 0
        elif args.command == "events":
            result = {"events": read_events(args.skills_dir, skill_id=args.skill_id)}
        elif args.command == "outcome":
            result = record_outcome(args.skills_dir, args.event_id, args.outcome, detail=args.detail)
        else:  # usage
            result = archive_guard(args.skills_dir, args.skill_id, hermes_usage=args.hermes_usage)
    except VersionExpired as exc:
        print(
            json.dumps(
                {
                    "code": "VERSION_EXPIRED",
                    "skill_id": exc.skill_id,
                    "requested": exc.requested,
                    "available": exc.available,
                    "message": str(exc),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 2
    except SnapshotTampered as exc:
        print(
            json.dumps(
                {
                    "code": "SNAPSHOT_TAMPERED",
                    "skill_id": exc.skill_id,
                    "digest": exc.digest,
                    "problems": exc.problems[:20],
                    "message": str(exc),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 2
    except PublishError as exc:
        print(f"publish: {exc}", file=sys.stderr)
        return 2

    print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
