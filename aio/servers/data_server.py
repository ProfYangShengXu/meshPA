"""data 服务：csv.write / xlsx.read。

csv.write 走标准库；xlsx.read 依赖 openpyxl，缺失时调用期报 dependency_missing。
"""

from __future__ import annotations

import csv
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

server: Server = Server("data-server", version=SERVER_VERSION)


def _rows(value: Any) -> list[list[Any]] | None:
    if not isinstance(value, list):
        return None
    out: list[list[Any]] = []
    for item in value:
        if isinstance(item, (list, tuple)):
            out.append(["" if cell is None else cell for cell in item])
        elif isinstance(item, dict):
            out.append(list(item.values()))
        else:
            out.append([item])
    return out


def _csv_write(args: dict[str, Any]) -> list[types.TextContent]:
    raw = str(args.get("path") or "").strip()
    if not raw:
        return failed("invalid_args", "path 必填（非空字符串）")
    path = absolute_path(raw)
    rows = _rows(args.get("rows"))
    if rows is None:
        return failed("invalid_args", "rows 必填（二维数组）")
    columns = args.get("columns")
    header: list[Any] | None = None
    if isinstance(columns, list):
        header = ["" if col is None else col for col in columns]
    encoding = str(args.get("encoding") or "utf-8")
    try:
        if path.parent and not path.parent.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding=encoding, newline="") as fh:
            writer = csv.writer(fh)
            if header is not None:
                writer.writerow(header)
            writer.writerows(rows)
    except OSError as exc:
        return failed("write_failed", f"{type(exc).__name__}: {exc}", path=str(path))
    except (LookupError, ValueError) as exc:
        return failed("encoding_failed", f"{type(exc).__name__}: {exc}", path=str(path))
    return ok(
        path=str(path),
        encoding=encoding,
        rows=len(rows),
        columns=len(header) if header is not None else 0,
        bytes=path.stat().st_size if path.exists() else 0,
    )


def _xlsx_read(args: dict[str, Any]) -> list[types.TextContent]:
    path, error = require_path(args)
    if error is not None:
        return error
    openpyxl = load_first("openpyxl")
    header = bool(args.get("header", True))
    try:
        book = openpyxl.load_workbook(filename=str(path), read_only=True, data_only=True)
    except Exception as exc:  # 损坏文件 / 非 xlsx 容器
        return failed("read_failed", f"{type(exc).__name__}: {exc}", path=str(path))
    try:
        name = str(args.get("sheet") or "")
        if name and name not in book.sheetnames:
            return failed("sheet_not_found", f"工作表不存在: {name}", path=str(path), sheets=list(book.sheetnames))
        sheet = book[name] if name else book[book.sheetnames[0]]
        title = str(sheet.title)
        values = [["" if cell is None else cell for cell in row] for row in sheet.iter_rows(values_only=True)]
    finally:
        book.close()
    head: list[Any] = []
    body = values
    if header and values:
        head = values[0]
        body = values[1:]
    return ok(path=str(path), sheet=title, header=head, rows=body, row_count=len(body))


@server.list_tools()
async def list_tools() -> list[types.Tool]:
    return [
        define_tool(
            "csv.write",
            "把二维数据写成 CSV 文件，可指定列顺序与编码。",
            {
                "path": {"type": "string"},
                "rows": {"type": "array"},
                "columns": {"type": "array"},
                "encoding": {"type": "string"},
            },
            ("path", "rows"),
        ),
        define_tool(
            "xlsx.read",
            "读取 xlsx 工作表中的行与列数据，header 为 true 时首行作为表头。",
            {
                "path": {"type": "string"},
                "sheet": {"type": "string"},
                "header": {"type": "boolean"},
            },
            ("path",),
        ),
    ]


call_guard(server, {"csv.write": _csv_write, "xlsx.read": _xlsx_read})


if __name__ == "__main__":
    serve(server)
