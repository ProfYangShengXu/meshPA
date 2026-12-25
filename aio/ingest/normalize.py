"""入库归一：use_when / not_for / sig 由我们生成，不把第三方 description 原样透传。"""

from __future__ import annotations

from typing import Any

from core.models import Entry, Sig, KIND_TOOL


_TYPE_MAP = {
    "string": "string",
    "integer": "int",
    "number": "float",
    "boolean": "bool",
    "array": "list",
    "object": "dict",
}


def type_name(js_type: Any) -> str:
    if isinstance(js_type, list):
        js_type = next((t for t in js_type if t != "null"), "string")
    return _TYPE_MAP.get(str(js_type or "string"), "string")


def sig_from_schema(schema: dict[str, Any], max_optional: int | None = None) -> list[Sig]:
    """从原始 JSON Schema 生成精简签名；字段顺序保持原样。"""

    props = schema.get("properties") or {}
    required = set(schema.get("required") or [])
    sig: list[Sig] = []
    optional = 0
    for name, spec in props.items():
        spec = spec or {}
        req = name in required
        if not req:
            if max_optional is not None and optional >= max_optional:
                continue
            optional += 1
        sig.append(Sig(p=str(name), t=type_name(spec.get("type")), req=req))
    return sig


def template_use_when(name: str, group: str | None) -> str:
    """外部 description 不进上下文；这里只生成能力口径的短句。"""

    base = name.replace(".", " ").replace("_", " ")
    if group:
        return f"需要执行 {base}（{group} 组）这类操作时"
    return f"需要执行 {base} 这类操作时"


def tool_entry(
    *,
    name: str,
    group: str | None,
    schema: dict[str, Any],
    exec_ref: dict[str, Any],
    use_when: str | None = None,
    not_for: list[str] | None = None,
    version: str = "1.0.0",
    status: str = "promoted",
) -> Entry:
    return Entry(
        id=f"tool:{name}",
        kind=KIND_TOOL,
        name=name,
        version=version,
        group=group,
        status=status,
        use_when=use_when or template_use_when(name, group),
        not_for=list(not_for or []),
        sig=sig_from_schema(schema),
        schema=schema,
        exec_ref=dict(exec_ref),
    )
