"""扫描 skill 目录，生成 catalog 条目。

只索引 name / description / use_when；正文只做静态工具名提取，绝不进检索文本。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from collections import Counter
from pathlib import Path
from typing import Any, Iterable

import yaml

from core.models import Entry, KIND_SKILL
from ingest.normalize import tool_entry


# ---------------------------------------------------------------------------
# 手写 tool 种子：这些条目的 use_when / not_for 由我们写，不贴第三方原文。
# exec_ref 指向的服务器是否在本机启动，是运行期事实；v0 可调通的是 demo.* 与 echo。
# ---------------------------------------------------------------------------


def _schema(props: dict[str, tuple[str, bool]]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {name: {"type": js_type} for name, (js_type, _) in props.items()},
        "required": [name for name, (_, req) in props.items() if req],
    }


def _seed(
    name: str,
    group: str,
    use_when: str,
    props: dict[str, tuple[str, bool]],
    exec_ref: dict[str, Any],
    not_for: list[str] | None = None,
) -> Entry:
    return tool_entry(
        name=name,
        group=group,
        schema=_schema(props),
        exec_ref=exec_ref,
        use_when=use_when,
        not_for=not_for,
    )


TOOL_SEEDS: list[Entry] = [
    _seed(
        "pdf.tables.extract",
        "pdf",
        "需要把 PDF 中的表格转成结构化数据（csv 或 xlsx），并保留表头时",
        {"path": ("string", True), "page": ("integer", False), "page_range": ("string", False), "keep_header": ("boolean", False), "output": ("string", False)},
        {"adapter": "mcp_stdio", "command": "{python}", "args": ["-m", "servers.pdf_server"], "tool": "tables.extract"},
        ["纯文字 PDF", "需要 OCR 的扫描件", "整页截图"],
    ),
    _seed(
        "pdf.text.extract",
        "pdf",
        "需要从文字版 PDF 中抽取正文文本或表格文字，保留段落顺序时",
        {"path": ("string", True), "pages": ("string", False), "layout": ("boolean", False)},
        {"adapter": "mcp_stdio", "command": "{python}", "args": ["-m", "servers.pdf_server"], "tool": "text.extract"},
        ["扫描件", "需要识别表格结构"],
    ),
    _seed(
        "pdf.pages.split",
        "pdf_ops",
        "需要把一个 PDF 按页码范围拆成多个文件时",
        {"path": ("string", True), "ranges": ("string", True), "out_dir": ("string", False)},
        {"adapter": "mcp_stdio", "command": "{python}", "args": ["-m", "servers.pdf_server"], "tool": "pages.split"},
    ),
    _seed(
        "csv.write",
        "data",
        "需要把二维数据写成 CSV 文件，并指定列顺序时",
        {"path": ("string", True), "rows": ("array", True), "columns": ("array", False), "encoding": ("string", False)},
        {"adapter": "mcp_stdio", "command": "{python}", "args": ["-m", "servers.data_server"], "tool": "csv.write"},
        ["已有 CSV 只想读"],
    ),
    _seed(
        "xlsx.read",
        "data",
        "需要读取 xlsx 工作表中的行与列数据时",
        {"path": ("string", True), "sheet": ("string", False), "header": ("boolean", False)},
        {"adapter": "mcp_stdio", "command": "{python}", "args": ["-m", "servers.data_server"], "tool": "xlsx.read"},
    ),
    _seed(
        "asr.transcribe",
        "media",
        "需要把会议录音或音频文件转成文字时",
        {"path": ("string", True), "language": ("string", False), "timestamps": ("boolean", False)},
        {"adapter": "mcp_stdio", "command": "{python}", "args": ["-m", "servers.media_server"], "tool": "asr.transcribe"},
    ),
    _seed(
        "task.extract",
        "nlp",
        "需要从会议记录或长文本中抽取待办事项时",
        {"text": ("string", True), "source": ("string", False), "max_items": ("integer", False)},
        {"adapter": "mcp_stdio", "command": "{python}", "args": ["-m", "servers.nlp_server"], "tool": "task.extract"},
    ),
    _seed(
        "image.ocr",
        "vision",
        "需要识别图片中的文字，且图片不是 PDF 时",
        {"path": ("string", True), "lang": ("string", False)},
        {"adapter": "mcp_stdio", "command": "{python}", "args": ["-m", "servers.vision_server"], "tool": "image.ocr"},
    ),
    _seed(
        "web.fetch",
        "web",
        "需要抓取一个网页的正文或原始 HTML 时",
        {"url": ("string", True), "timeout": ("integer", False), "raw": ("boolean", False)},
        {"adapter": "mcp_stdio", "command": "{python}", "args": ["-m", "servers.web_server"], "tool": "fetch", "timeout": 20},
    ),
    _seed(
        "file.read",
        "fs",
        "需要读取本地文本文件内容，并按编码解码时",
        {"path": ("string", True), "encoding": ("string", False), "max_bytes": ("integer", False)},
        {"adapter": "mcp_stdio", "command": "{python}", "args": ["-m", "servers.fs_server"], "tool": "file.read"},
    ),
    _seed(
        "shell.run",
        "shell",
        "需要在本机执行一条命令并取回标准输出时",
        {"cmd": ("string", True), "cwd": ("string", False), "timeout": ("integer", False)},
        {"adapter": "mcp_stdio", "command": "{python}", "args": ["-m", "servers.shell_server"], "tool": "shell.run"},
        ["需要交互式终端", "长时间驻留进程"],
    ),
    _seed(
        "git.diff",
        "vcs",
        "需要查看仓库工作区或某次提交的代码差异时",
        {"repo": ("string", True), "rev": ("string", False), "path": ("string", False)},
        {"adapter": "cli", "command": "git", "prefix": ["diff"], "arg_map": ["rev", "path"]},
    ),
    _seed(
        "echo",
        "demo_cli",
        "需要原样回显一段文本，用于验证调用链时",
        {"text": ("string", True)},
        {
            "adapter": "cli",
            "command": "{python}",
            "prefix": ["-c", "import sys;print(sys.argv[1],end='')"],
            "arg_map": ["text"],
        },
    ),
    _seed(
        "demo.echo",
        "demo_stdio",
        "需要通过 stdio 外部服务原样回显一段文本时",
        {"text": ("string", True)},
        {"adapter": "mcp_stdio", "command": "{python}", "args": ["-m", "tests.fixtures.echo_mcp_server"], "tool": "echo"},
    ),
    _seed(
        "demo.word_count",
        "demo_stdio",
        "需要统计一段文本的词数时",
        {"text": ("string", True)},
        {"adapter": "mcp_stdio", "command": "{python}", "args": ["-m", "tests.fixtures.echo_mcp_server"], "tool": "word_count"},
    ),
]


# ---------------------------------------------------------------------------
# skill 扫描
# ---------------------------------------------------------------------------

DOTTED_RE = re.compile(r"\b[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*){1,3}\b")
BACKTICK_RE = re.compile(r"`([^`\n]{1,80})`")
FENCE_RE = re.compile(r"```[a-zA-Z0-9_+-]*\n(.*?)```", re.S)
FILE_EXT = {
    "md", "json", "yaml", "yml", "txt", "py", "js", "ts", "go", "rs", "java", "c", "cpp", "h",
    "html", "css", "pdf", "csv", "xlsx", "xls", "docx", "pptx", "png", "jpg", "jpeg", "svg",
    "toml", "ini", "cfg", "sh", "ps1", "sql", "db", "zip", "tar", "gz", "lock",
}
STDLIB_PREFIXES = {
    "re", "os", "sys", "json", "subprocess", "pathlib", "logging", "typing", "math", "time",
    "datetime", "collections", "functools", "itertools", "random", "base64", "hashlib", "urllib",
    "asyncio", "threading", "shutil", "tempfile", "csv", "sqlite3", "argparse", "dataclasses",
    "self", "cls",
}

KNOWN_TOOLS = {
    "web_extract", "web_search", "pymupdf", "marker-pdf", "pdftotext", "pdfimages", "tesseract",
    "python-docx", "python-pptx", "pandas", "ffmpeg", "playwright", "git", "rg", "curl", "jq",
    "pandoc", "libreoffice", "gh", "docker", "kubectl", "npm", "node", "python", "pip", "uv",
    "ollama", "whisper", "openpyxl", "matplotlib", "graphviz", "exiftool",
}


def _split_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    if not text.startswith("---"):
        return {}, text
    parts = text.split("---", 2)
    if len(parts) < 3:
        return {}, text
    try:
        meta = yaml.safe_load(parts[1]) or {}
    except Exception:
        meta = {}
    if not isinstance(meta, dict):
        meta = {}
    return meta, parts[2]


def derive_use_when(description: str, name: str) -> str:
    desc = (description or "").strip().replace("\n", " ")
    if not desc:
        return f"需要处理 {name} 相关任务时"
    match = re.search(r"[：:]\s*(.+)$", desc)
    if match and len(match.group(1).strip()) >= 8:
        return match.group(1).strip()
    return desc


def known_tool_names() -> set[str]:
    """已知 tool 名集合：就是 TOOL_SEEDS 里的 name，不再另立常量。"""

    return {entry.name for entry in TOOL_SEEDS}


def extract_tool_refs(body: str, skill_name: str, known: set[str] | None = None) -> list[str]:
    """静态提取正文里出现的工具名，取出现次数最多的前 2 个。

    正文里的 dotted token 大多是代码与文件路径（np.asarray / github.com / python.exe），
    不是可调用的 tool。所以候选一律与「已知 tool 名集合」取交集兜底：交集为空就直接
    返回 []，宁可不给提示，也不给 catalog 里不存在的名字。
    """

    allowed = known_tool_names() if known is None else set(known)

    counts: Counter[str] = Counter()
    for match in BACKTICK_RE.finditer(body):
        token = match.group(1).strip()
        if not token or token == skill_name:
            continue
        if DOTTED_RE.fullmatch(token):
            parts = token.split(".")
            if (
                token.rsplit(".", 1)[-1].lower() not in FILE_EXT
                and parts[0] not in STDLIB_PREFIXES
                and all(len(p) >= 2 for p in parts)
                and token.lower() not in {"e.g", "i.e", "etc"}
            ):
                counts[token] += 2
        elif token.lower() in KNOWN_TOOLS:
            counts[token.lower()] += 1
    for match in DOTTED_RE.finditer(body):
        token = match.group(0)
        if token.rsplit(".", 1)[-1].lower() in FILE_EXT:
            continue
        if token.split(".", 1)[0] in STDLIB_PREFIXES:
            continue
        if any(len(p) < 2 for p in token.split(".")):
            continue
        if token.lower() in {"e.g", "i.e", "etc"}:
            continue
        if token != skill_name:
            counts[token] += 1
    for block in FENCE_RE.findall(body):
        for line in block.splitlines():
            line = line.strip().lstrip("$").strip()
            if not line:
                continue
            word = re.split(r"\s+", line)[0].strip("\"'")
            if word in KNOWN_TOOLS:
                counts[word] += 1
    picked = [name for name, _ in counts.most_common() if name in allowed]
    return picked[:2]


def _version(meta: dict[str, Any], path: Path) -> str:
    raw = meta.get("version")
    if raw:
        return str(raw)
    stat = path.stat()
    digest = hashlib.sha1(f"{stat.st_mtime_ns}:{stat.st_size}".encode("utf-8")).hexdigest()
    return "git:" + digest[:8]


def _files(skill_dir: Path) -> list[str]:
    out: list[str] = []
    for child in sorted(skill_dir.rglob("*")):
        if not child.is_file() or child.name == "SKILL.md":
            continue
        rel = child.relative_to(skill_dir).as_posix()
        if any(part.startswith(".") for part in rel.split("/")):
            continue
        out.append(rel)
        if len(out) >= 40:
            break
    return out


def scan_skills(roots: Iterable[str | Path]) -> list[Entry]:
    entries: list[Entry] = []
    seen: set[str] = set()
    known = known_tool_names()
    for root in roots:
        root_path = Path(root)
        if not root_path.exists():
            continue
        for path in sorted(root_path.rglob("SKILL.md")):
            rel_parts = path.relative_to(root_path).parts
            if any(part.startswith(".") for part in rel_parts):
                continue  # .archive / .git 等不进池子
            try:
                text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            meta, body = _split_frontmatter(text)
            name = str(meta.get("name") or path.parent.name).strip()
            if not name or name in seen:
                continue
            seen.add(name)
            description = str(meta.get("description") or "").strip()
            skill_dir = path.parent
            rel_dir = skill_dir.relative_to(root_path).as_posix()
            entries.append(
                Entry(
                    id=f"skill:{name}",
                    kind=KIND_SKILL,
                    name=name,
                    version=_version(meta, path),
                    group=rel_parts[0] if len(rel_parts) > 2 else None,
                    status="promoted",
                    use_when=derive_use_when(description, name),
                    not_for=[],
                    files=_files(skill_dir),
                    tools=extract_tool_refs(body, name, known),
                    exec_ref={"adapter": "skill_dir", "root": str(root_path), "dir": rel_dir},
                    description=description,
                )
            )
    return entries


def default_roots() -> list[str]:
    env = os.environ.get("AIMCP_SKILLS_ROOTS")
    if env:
        return [p for p in env.split(os.pathsep) if p]
    candidates = [
        Path("/mnt/c/Users/45140/AppData/Local/hermes/skills"),
        Path("C:/Users/45140/AppData/Local/hermes/skills"),
        Path.home() / ".hermes" / "skills",
    ]
    return [str(p) for p in candidates if p.exists()]


def build_catalog(roots: Iterable[str | Path], include_tools: bool = True) -> list[Entry]:
    tools = list(TOOL_SEEDS) if include_tools else []
    skills = scan_skills(roots)
    return tools + skills


def write_catalog(entries: list[Entry], out: str | Path) -> None:
    path = Path(out)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        for entry in entries:
            fh.write(json.dumps(entry.to_dict(), ensure_ascii=False, separators=(",", ":")) + "\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="扫描 skill 目录并生成 data/catalog.jsonl")
    parser.add_argument("--root", action="append", default=[], help="skills 根目录，可重复")
    parser.add_argument("--out", default=str(Path(__file__).resolve().parent.parent / "data" / "catalog.jsonl"))
    parser.add_argument("--no-tools", action="store_true", help="只生成 skill 条目")
    args = parser.parse_args(argv)
    roots = args.root or default_roots()
    if not roots:
        print("没有找到 skills 根目录，请用 --root 指定", file=sys.stderr)
        return 2
    entries = build_catalog(roots, include_tools=not args.no_tools)
    write_catalog(entries, args.out)
    tools = sum(1 for e in entries if e.kind == "tool")
    skills = sum(1 for e in entries if e.kind == "skill")
    print(f"wrote {len(entries)} entries -> {args.out} (tool {tools} / skill {skills})", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
