"""内容摘要：按相对路径 + 文件字节生成规范清单，供发布与快照校验共用。

清单只描述“哪些文件、每个文件内容是什么”，不依赖修改时间、大小或 Git
提交号。同一份正文与依赖，在任何机器上重算都应得到同一个摘要。
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

MANIFEST_FORMAT = 1


def sha256_bytes(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def sha256_file(path: str | Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return "sha256:" + digest.hexdigest()


def canonical_bytes(value: Any) -> bytes:
    """确定性序列化：键排序、无多余空白、UTF-8。"""

    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def digest_of(value: Any) -> str:
    return sha256_bytes(canonical_bytes(value))


def collect_files(root: str | Path) -> list[dict[str, Any]]:
    """列出根目录下所有普通文件（跳过符号链接与点文件/点目录）。

    规范清单要能证明“正文与全部发布依赖”；符号链接会指向快照之外，
    因此直接拒绝出现在清单里，而不是悄悄跟随。
    """

    root = Path(root)
    files: list[dict[str, Any]] = []
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            continue
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        if any(part.startswith(".") for part in rel.split("/")):
            continue
        files.append(
            {
                "path": rel,
                "sha256": sha256_file(path),
                "bytes": path.stat().st_size,
            }
        )
    return files


def manifest_of(root: str | Path) -> dict[str, Any]:
    return {"format": MANIFEST_FORMAT, "files": collect_files(root)}


def _body(manifest: dict[str, Any]) -> dict[str, Any]:
    """清单摘要只取文件表；format 参与，便于将来升级口径。"""

    files = [
        {"path": str(item["path"]), "sha256": str(item["sha256"]), "bytes": int(item["bytes"])}
        for item in manifest.get("files") or []
    ]
    files.sort(key=lambda item: item["path"])
    return {"format": int(manifest.get("format", MANIFEST_FORMAT)), "files": files}


def manifest_digest(manifest: dict[str, Any]) -> str:
    return digest_of(_body(manifest))


def verify_manifest(root: str | Path, manifest: dict[str, Any]) -> list[dict[str, str]]:
    """比对目录现状与清单，返回差异；空列表表示一致。"""

    expected = {str(item["path"]): str(item["sha256"]) for item in _body(manifest)["files"]}
    actual = {item["path"]: item["sha256"] for item in collect_files(root)}
    problems: list[dict[str, str]] = []
    for path in sorted(set(expected) | set(actual)):
        if path not in actual:
            problems.append({"path": path, "problem": "missing"})
        elif path not in expected:
            problems.append({"path": path, "problem": "unexpected"})
        elif expected[path] != actual[path]:
            problems.append({"path": path, "problem": "changed"})
    return problems
