"""pdf 服务：pdf.text.extract / pdf.tables.extract / pdf.pages.split。

实现依赖 pymupdf（import 名 pymupdf / 老名 fitz）；缺失时调用期报 dependency_missing。
catalog 的 exec_ref.tool 写的是短名（text.extract 等），所以两套名字都列出。
"""

from __future__ import annotations

import csv
import re
from pathlib import Path
from typing import Any

from mcp import types
from mcp.server import Server

from servers._common import (
    SERVER_VERSION,
    absolute_path,
    call_guard,
    define_tool,
    failed,
    load_first,
    ok,
    require_path,
    serve,
)

server: Server = Server("pdf-server", version=SERVER_VERSION)

RANGE_RE = re.compile(r"^\s*(\d+)\s*(?:-\s*(\d+))?\s*$")


def _page_spec(spec: Any) -> list[int] | None:
    """把 "1-3,5" 解析成 1 起的页码列表；空串表示全部页。"""

    if spec is None or (isinstance(spec, str) and not spec.strip()):
        return None
    if isinstance(spec, int):
        return [spec]
    out: list[int] = []
    for piece in str(spec).split(","):
        match = RANGE_RE.match(piece)
        if not match:
            return []
        start = int(match.group(1))
        end = int(match.group(2) or start)
        if start <= 0 or end < start:
            return []
        out.extend(range(start, end + 1))
    return out or None


def _open(path: Path):
    fitz = load_first("pymupdf", "fitz")
    return fitz.open(str(path))


def _text_extract(args: dict[str, Any]) -> list[types.TextContent]:
    path, error = require_path(args)
    if error is not None:
        return error
    pages = _page_spec(args.get("pages"))
    if pages == []:
        return failed("invalid_args", "pages 需要形如 \"1-3,5\" 的页码串")
    try:
        doc = _open(path)
    except Exception as exc:
        return failed("open_failed", f"{type(exc).__name__}: {exc}", path=str(path))
    try:
        total = doc.page_count
        wanted = pages if pages is not None else list(range(1, total + 1))
        wanted = [p for p in wanted if 1 <= p <= total]
        if not wanted:
            return failed("page_out_of_range", f"页码范围超出 1-{total}", path=str(path), pages=total)
        texts = [doc[p - 1].get_text("text") for p in wanted]
    finally:
        doc.close()
    return ok(
        path=str(path),
        pages=total,
        selected=wanted,
        text="\n".join(texts),
        page_texts=texts,
        layout=bool(args.get("layout", False)),
    )


def _tables_extract(args: dict[str, Any]) -> list[types.TextContent]:
    path, error = require_path(args)
    if error is not None:
        return error
    single = args.get("page")
    pages = _page_spec(args.get("page_range"))
    if pages == []:
        return failed("invalid_args", "page_range 需要形如 \"1-3,5\" 的页码串")
    if isinstance(single, int) and single > 0:
        pages = [single]
    keep_header = bool(args.get("keep_header", True))
    try:
        doc = _open(path)
    except Exception as exc:
        return failed("open_failed", f"{type(exc).__name__}: {exc}", path=str(path))
    tables: list[dict[str, Any]] = []
    try:
        total = doc.page_count
        wanted = pages if pages is not None else list(range(1, total + 1))
        wanted = [p for p in wanted if 1 <= p <= total]
        if not wanted:
            return failed("page_out_of_range", f"页码范围超出 1-{total}", path=str(path), pages=total)
        for number in wanted:
            page = doc[number - 1]
            finder = getattr(page, "find_tables", None)
            if finder is None:
                return failed("unsupported_pymupdf", "当前 pymupdf 版本不支持 find_tables")
            for index, found in enumerate(finder().tables):
                rows = [[("" if cell is None else cell) for cell in row] for row in found.extract()]
                header = rows[0] if (keep_header and rows) else []
                body = rows[1:] if (keep_header and rows) else rows
                tables.append({"page": number, "index": index, "header": header, "rows": body})
    finally:
        doc.close()
    written = ""
    target = str(args.get("output") or "").strip()
    if target:
        out_path = absolute_path(target, "output")
        try:
            if out_path.parent and not out_path.parent.exists():
                out_path.parent.mkdir(parents=True, exist_ok=True)
            with out_path.open("w", encoding="utf-8", newline="") as fh:
                writer = csv.writer(fh)
                for table in tables:
                    if table["header"]:
                        writer.writerow(table["header"])
                    writer.writerows(table["rows"])
        except OSError as exc:
            return failed("write_failed", f"{type(exc).__name__}: {exc}", path=str(out_path))
        written = str(out_path)
    return ok(path=str(path), tables=tables, table_count=len(tables), output=written)


def _pages_split(args: dict[str, Any]) -> list[types.TextContent]:
    path, error = require_path(args)
    if error is not None:
        return error
    ranges_raw = str(args.get("ranges") or "").strip()
    if not ranges_raw:
        return failed("invalid_args", "ranges 必填（形如 \"1-2,3\"）")
    groups: list[list[int]] = []
    for piece in ranges_raw.split(","):
        spec = _page_spec(piece)
        if not spec:
            return failed("invalid_args", f"ranges 片段无法解析: {piece!r}")
        groups.append(spec)
    try:
        doc = _open(path)
    except Exception as exc:
        return failed("open_failed", f"{type(exc).__name__}: {exc}", path=str(path))
    out_dir = absolute_path(str(args.get("out_dir") or path.parent), "out_dir")
    created: list[str] = []
    try:
        total = doc.page_count
        if not out_dir.exists():
            out_dir.mkdir(parents=True, exist_ok=True)
        for order, group in enumerate(groups, start=1):
            pages = [p for p in group if 1 <= p <= total]
            if not pages:
                return failed("page_out_of_range", f"页码范围超出 1-{total}", path=str(path), pages=total)
            part = load_first("pymupdf", "fitz").open()
            try:
                for number in pages:
                    part.insert_pdf(doc, from_page=number - 1, to_page=number - 1)
                label = f"{pages[0]}-{pages[-1]}" if len(pages) > 1 else f"{pages[0]}"
                target = out_dir / f"{path.stem}.p{label}.part{order}.pdf"
                part.save(str(target))
            finally:
                part.close()
            created.append(str(target))
    except OSError as exc:
        return failed("write_failed", f"{type(exc).__name__}: {exc}", path=str(path))
    finally:
        doc.close()
    return ok(path=str(path), out_dir=str(out_dir), files=created, parts=len(created))


_PDF_TOOLS = {
    "text.extract": _text_extract,
    "pdf.text.extract": _text_extract,
    "tables.extract": _tables_extract,
    "pdf.tables.extract": _tables_extract,
    "pages.split": _pages_split,
    "pdf.pages.split": _pages_split,
}


@server.list_tools()
async def list_tools() -> list[types.Tool]:
    text_tool = define_tool(
        "pdf.text.extract",
        "从文字版 PDF 中抽取正文文本，可限定页码、保留版式顺序。",
        {
            "path": {"type": "string"},
            "pages": {"type": "string"},
            "layout": {"type": "boolean"},
        },
        ("path",),
    )
    tables_tool = define_tool(
        "pdf.tables.extract",
        "把 PDF 中的表格转成结构化数据，可保留表头并写出 csv。",
        {
            "path": {"type": "string"},
            "page": {"type": "integer"},
            "page_range": {"type": "string"},
            "keep_header": {"type": "boolean"},
            "output": {"type": "string"},
        },
        ("path",),
    )
    split_tool = define_tool(
        "pdf.pages.split",
        "按页码范围把一个 PDF 拆成多个文件。",
        {
            "path": {"type": "string"},
            "ranges": {"type": "string"},
            "out_dir": {"type": "string"},
        },
        ("path", "ranges"),
    )
    # catalog 的 exec_ref.tool 是短名，两套名字都要能调通。
    alias_text = text_tool.model_copy(update={"name": "text.extract"})
    alias_tables = tables_tool.model_copy(update={"name": "tables.extract"})
    alias_split = split_tool.model_copy(update={"name": "pages.split"})
    return [text_tool, tables_tool, split_tool, alias_text, alias_tables, alias_split]


call_guard(server, _PDF_TOOLS)


if __name__ == "__main__":
    serve(server)
