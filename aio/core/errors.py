"""错误模型：三分，不许合并，也不许把异常透到协议层。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


NOT_FOUND = "NOT_FOUND"
INVALID_ARGS = "INVALID_ARGS"
EXEC_FAILED = "EXEC_FAILED"
NOT_AVAILABLE = "NOT_AVAILABLE"
# 版本失效与快照被改是两件事：
# 前者是「请求的版本已经不在发布目录里」，后者是「目录在，但内容与清单不一致」。
# 两者都不能静默回退到最新版本。
VERSION_EXPIRED = "VERSION_EXPIRED"
SNAPSHOT_TAMPERED = "SNAPSHOT_TAMPERED"
# 会话级能力绑定拒绝：与"找不到/参数错/执行失败"分开，审计时一眼能看出是权限问题。
NOT_AUTHORIZED = "NOT_AUTHORIZED"
# 热池（list）没有能力对象表：可见集无从定义。不能退化成"整个目录可见"。
NEED_OBJECT_TABLE = "NEED_OBJECT_TABLE"


@dataclass
class Failure:
    code: str
    detail: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "detail": self.detail}

    @property
    def message(self) -> str:
        if self.code == NOT_FOUND:
            return f"未找到该条目：{self.detail.get('name', '')}。请先用 search 重新查找。"
        if self.code == INVALID_ARGS:
            return f"参数不合法：{self.detail.get('field', '')} 期望 {self.detail.get('expected', '')}，实际 {self.detail.get('got', '')}。"
        if self.code == NOT_AVAILABLE:
            return (
                f"该条目当前不可用（{self.detail.get('availability', 'unavailable')}）："
                f"{self.detail.get('reason', '探活失败')}。请换一个候选或等恢复后重试。"
            )
        if self.code == VERSION_EXPIRED:
            return (
                f"该技能版本已失效：请求 {self.detail.get('requested') or '（未提供）'}，"
                f"可用 {self.detail.get('available') or '无'}。"
                "原始版本已不可读取，请重新 search 选择后再调用。"
            )
        if self.code == SNAPSHOT_TAMPERED:
            return (
                f"技能快照校验失败（{self.detail.get('skill_id', '')} "
                f"{self.detail.get('digest', '')}）：{self.detail.get('reason', '内容与清单不一致')}。"
                "已拒绝加载，请重新发布或选择可用版本。"
            )
        if self.code == NEED_OBJECT_TABLE:
            return (
                "热池不可用：本次启动没有加载能力对象表（--capability-objects），"
                "无法确定「配给这个会话的能力」是哪几条。"
                "请带对象表启动；只想一条条找，请用 search。"
            )
        if self.code == NOT_AUTHORIZED:
            return (
                f"会话能力绑定拒绝（{self.detail.get('binding', '')}）："
                f"{self.detail.get('reason', '该能力不在本会话授权范围内')}。"
                "已拒绝调用；如确需该能力，请由宿主重新签发绑定。"
            )
        return f"执行失败（{self.detail.get('stage', 'call')}）：{self.detail.get('stderr_head', '')}"


def not_available(ident: str, availability: str, reason: str = "") -> Failure:
    return Failure(
        NOT_AVAILABLE,
        {
            "id": ident,
            "availability": availability,
            "reason": reason or "探活未通过",
        },
    )


def need_object_table() -> Failure:
    """热池没有对象表：不猜可见集，直接报配置问题。"""

    return Failure(NEED_OBJECT_TABLE, {"needed": "--capability-objects"})


def not_found(name: str, nearest: list[dict[str, Any]] | None = None) -> Failure:
    return Failure(
        NOT_FOUND,
        {
            "name": name,
            "nearest": nearest or [],
            "hint": "用 search 重新找，不要凭猜测拼名字。",
        },
    )


def invalid_args(field: str, expected: str, got: Any, hint: list[str] | None = None) -> Failure:
    return Failure(
        INVALID_ARGS,
        {
            "field": field,
            "expected": expected,
            "got": got,
            "hint": hint or [],
        },
    )


def exec_failed(stage: str, stderr: str, retryable: bool = False) -> Failure:
    head = (stderr or "").replace("\r\n", "\n").strip()
    if len(head) > 1024:
        head = head[:1024]
    return Failure(
        EXEC_FAILED,
        {"stage": stage, "stderr_head": head, "retryable": bool(retryable)},
    )


def version_expired(
    skill_id: str,
    requested: str,
    available: list[str] | None = None,
    reason: str = "",
) -> Failure:
    return Failure(
        VERSION_EXPIRED,
        {
            "skill_id": skill_id,
            "requested": requested,
            "available": list(available or []),
            "reason": reason,
        },
    )


def snapshot_tampered(
    skill_id: str,
    digest: str,
    problems: list[dict[str, str]] | None = None,
    reason: str = "",
) -> Failure:
    return Failure(
        SNAPSHOT_TAMPERED,
        {
            "skill_id": skill_id,
            "digest": digest,
            "problems": list(problems or [])[:20],
            "reason": reason or "内容与清单不一致",
        },
    )


def binding_denied(binding_code: str, reason: str, detail: dict[str, Any] | None = None) -> Failure:
    """把 ``core.binding.BindingError`` 翻成协议层失败，保留稳定原因码。"""

    payload: dict[str, Any] = {"binding": binding_code, "reason": reason}
    payload.update(detail or {})
    return Failure(NOT_AUTHORIZED, payload)
