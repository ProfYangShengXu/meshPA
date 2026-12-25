#!/usr/bin/env python3
"""A23 · shadow observer and one-key switch (architecture review §9).

Usage, from the repository root::

    # run a shadow comparison; write Markdown + JSON under --out
    python3 scripts/a23_shadow_report.py --db track/ledger.db --out reports/a23

    # one-key stop / start / status (writes only the control file)
    python3 scripts/a23_shadow_report.py --out reports/a23 --disable
    python3 scripts/a23_shadow_report.py --out reports/a23 --enable
    python3 scripts/a23_shadow_report.py --out reports/a23 --status

Exit codes: 0 compared (or disabled/status), 2 shadow failed (§9 gate),
3 the ledger could not be read, 4 the switch was off but a report was forced.

The observer reads the ledger with SQLite ``mode=ro`` (see
``xys_superagent.adapters.observer_sqlite``); it writes only under ``--out``.
The loop is not imported, not started and not signalled.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
import tomllib
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from xys_superagent.adapters.observer_sqlite import (  # noqa: E402
    Correlation,
    LedgerView,
    ObserverError,
    correlate,
    read_ledger,
)
from xys_superagent.app.shadow_switch import ShadowSwitch  # noqa: E402
from xys_superagent.core.rebuild import rebuild  # noqa: E402
from xys_superagent.core.shadow import (  # noqa: E402
    AWAITING_ANSWER,
    CANCEL,
    GATE_CATEGORIES,
    OTHER,
    STAGE,
    ShadowComparison,
    compare,
)

OBSERVER_VERSION = "a23-shadow-1"


# -- observation: version, entry, samples --------------------------------------


def _git(*args: str) -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(ROOT), *args],
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return result.stdout.strip()


def _entry(config_path: str | None) -> dict[str, Any]:
    """The real entry point: what the configured run actually instantiates."""

    if not config_path:
        return {"config": None}
    path = Path(config_path).expanduser()
    try:
        config = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        return {"config": str(path), "error": str(exc)}
    executor = config.get("executor", {}) if isinstance(config.get("executor"), Mapping) else {}
    sources = config.get("sources", {}) if isinstance(config.get("sources"), Mapping) else {}
    return {
        "config": str(path),
        "database": (config.get("app") or {}).get("database"),
        "executor": {
            key: executor.get(key)
            for key in ("kind", "command", "endpoint", "agent", "cwd")
            if key in executor
        },
        "sources": {
            name: {
                key: value.get(key)
                for key in ("kind", "path", "workspace")
                if isinstance(value, Mapping) and key in value
            }
            for name, value in sources.items()
        },
        "notify": {
            key: (config.get("notify") or {}).get(key)
            for key in ("send", "target", "outbox")
            if isinstance(config.get("notify"), Mapping) and key in config["notify"]
        },
    }


def _version() -> dict[str, Any]:
    status = _git("status", "--porcelain")
    return {
        "observer": OBSERVER_VERSION,
        "repo_head": _git("rev-parse", "HEAD"),
        "repo_dirty_paths": len(status.splitlines()) if status else 0,
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
    }


def _sample(view: LedgerView) -> dict[str, Any]:
    kinds: dict[str, int] = {}
    for record in view.records:
        kinds[record.kind] = kinds.get(record.kind, 0) + 1
    keys = [record.key for record in view.records]
    tickets = sorted(view.tickets.values(), key=lambda item: (item.created_at, item.id))
    return {
        "record_kinds": dict(sorted(kinds.items())),
        "first_records": keys[:5],
        "last_records": keys[-5:],
        "ticket_ids": [ticket.id for ticket in tickets[:5]],
        "ticket_total": len(tickets),
    }


# -- rendering -----------------------------------------------------------------


@dataclass(frozen=True)
class ReportContext:
    view: LedgerView
    comparison: ShadowComparison
    correlation: Correlation
    entry: Mapping[str, Any]
    version: Mapping[str, Any]
    switch: Mapping[str, Any]
    label: str = ""


def _value(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _diff_rows(comparison: ShadowComparison, category: str) -> list[str]:
    rows = []
    for item in comparison.by_category(category):
        rows.append(
            f"| `{item.ticket_id}` | `{item.field}` | `{_value(item.old)}` | "
            f"`{_value(item.new)}` | {item.explanation or '**未解释**'} | "
            f"{', '.join(f'`{k}`' for k in item.evidence) or '—'} |"
        )
    return rows


def render_markdown(context: ReportContext) -> str:
    view = context.view
    comparison = context.comparison
    correlation = context.correlation
    version = context.version
    summary = comparison.summary()
    lines: list[str] = []
    lines.append("# 影子对比报告（A23 · §9 观察 / 影子计算）")
    lines.append("")
    if context.label:
        lines.append(f"**样本**：{context.label}")
        lines.append("")
    lines.append("## 0. 版本与实际入口（观察）")
    lines.append("")
    lines.append("| 项 | 值 |")
    lines.append("|---|---|")
    lines.append(f"| 生成时间 | {version['generated_at']} |")
    lines.append(f"| 观察器版本 | `{version['observer']}` |")
    lines.append(f"| 仓库 HEAD | `{version['repo_head'] or 'unknown'}` |")
    lines.append(f"| 工作区脏文件数 | {version['repo_dirty_paths']} |")
    lines.append(f"| 账本 | `{view.path}` |")
    lines.append(f"| 账本 schema | {view.schema_version} |")
    lines.append(f"| 账本 sha256 | `{view.sha256}` |")
    entry = context.entry
    if entry.get("config"):
        lines.append(f"| 配置 | `{entry['config']}` |")
        lines.append(f"| 执行入口 | `{json.dumps(entry.get('executor', {}), ensure_ascii=False)}` |")
        lines.append(f"| 来源 | `{json.dumps(entry.get('sources', {}), ensure_ascii=False)}` |")
    lines.append("")
    sample = _sample(view)
    lines.append("代表性事件样本：")
    lines.append("")
    lines.append(f"- 记录种类：`{json.dumps(sample['record_kinds'], ensure_ascii=False)}`")
    lines.append(f"- 首 5 条记录 key：{', '.join(f'`{k}`' for k in sample['first_records'])}")
    lines.append(f"- 末 5 条记录 key：{', '.join(f'`{k}`' for k in sample['last_records'])}")
    lines.append("")
    lines.append("## 1. 只读证据")
    lines.append("")
    lines.append("观察器以 SQLite `mode=ro` + `PRAGMA query_only=ON` 打开账本，全程只 SELECT。")
    lines.append("")
    lines.append("| 项 | 值 |")
    lines.append("|---|---|")
    lines.append(f"| 记录数 | {view.counts.get('records', 0)} |")
    lines.append(f"| 旧票数 | {view.counts.get('tickets', 0)} |")
    lines.append(f"| 触发数 | {view.counts.get('triggers', 0)} |")
    lines.append(
        "| 读前/读后 sha256 | "
        + ("一致（只读校验通过）" if view.read_only_verified else "**不一致**")
        + " |"
    )
    lines.append("")
    lines.append("## 2. 只读关联：旧票 / 桥任务 / 回执")
    lines.append("")
    matched = sum(
        1 for link in correlation.links if link.trigger_matched and not link.missing
    )
    lines.append(f"- 旧票 {len(correlation.links)} 张，三键齐全（触发 + 桥任务 + 回执）{matched} 张。")
    lines.append(f"- 缺键/未匹配合计 **{correlation.missing_total}** 处；未按标题或摘要强行合并。")
    lines.append("")
    if correlation.unmatched_tickets:
        lines.append(
            f"- 旧票缺关联键：{', '.join(f'`{t}`' for t in correlation.unmatched_tickets)}"
        )
    if correlation.unmatched_triggers:
        lines.append(
            "- 未匹配触发："
            + ", ".join(
                f"`{item['key']}`" for item in correlation.unmatched_triggers
            )
        )
    if correlation.unmatched_receipts:
        lines.append(
            "- 孤立回执（ticket_id 指向不存在旧票）："
            + ", ".join(f"`{k}`" for k in correlation.unmatched_receipts)
        )
    if correlation.keyless_receipts:
        lines.append(
            "- 缺键回执（无 ticket_id/assignment）："
            + ", ".join(f"`{k}`" for k in correlation.keyless_receipts)
        )
    if correlation.orphan_bridge_tasks:
        lines.append(
            "- 孤立桥任务（assignment 无对应旧票）："
            + ", ".join(f"`{k}`" for k in correlation.orphan_bridge_tasks)
        )
    if not correlation.missing_total:
        lines.append("- 本样本没有缺键项。")
    lines.append("")
    lines.append("## 3. 影子对比总览")
    lines.append("")
    lines.append("| 项 | 值 |")
    lines.append("|---|---|")
    lines.append(f"| 旧结果（tickets 表） | {comparison.old_count} 张 |")
    lines.append(f"| 新逻辑（rebuild 只算） | {comparison.new_count} 张 |")
    lines.append(f"| 仅旧有新无 | {len(comparison.only_old)} |")
    lines.append(f"| 仅新有旧无 | {len(comparison.only_new)} |")
    lines.append(f"| 有差异的票 | {len(comparison.tickets)} 张 |")
    lines.append(f"| 取消差异 | {summary[CANCEL]} |")
    lines.append(f"| 待答差异 | {summary[AWAITING_ANSWER]} |")
    lines.append(f"| 阶段差异（非取消/待答） | {summary[STAGE]} |")
    lines.append(f"| 其他差异 | {summary[OTHER]} |")
    lines.append(f"| 未解释（§9 门禁） | **{summary['unexplained']}** |")
    lines.append(f"| 未解释（非门禁） | {summary['warnings']} |")
    lines.append(f"| 影子结论 | {'**失败 → 停用新计算并保留样本**' if comparison.failed else '通过（门禁差异全部有因果记录）'} |")
    lines.append("")
    lines.append("## 4. 取消与待答的差异（§9 必须回答）")
    lines.append("")
    lines.append(f"### 4.1 取消：{summary[CANCEL]} 处")
    lines.append("")
    if summary[CANCEL]:
        lines.append("| 票 | 字段 | 旧 | 新 | 解释 | 证据记录 |")
        lines.append("|---|---|---|---|---|---|")
        lines.extend(_diff_rows(comparison, CANCEL))
    else:
        lines.append(
            "本样本的旧票/账本中没有取消记录或取消标记，新逻辑也没有制造取消终态，"
            "因此取消差异为 0。"
        )
    if comparison.orphan_cancellations:
        lines.append("")
        lines.append(
            "孤立取消（取消记录指向不存在旧票，未合并）："
            + ", ".join(f"`{k}`" for k in comparison.orphan_cancellations)
        )
    lines.append("")
    lines.append(f"### 4.2 待答：{summary[AWAITING_ANSWER]} 处")
    lines.append("")
    if summary[AWAITING_ANSWER]:
        lines.append("| 票 | 字段 | 旧 | 新 | 解释 | 证据记录 |")
        lines.append("|---|---|---|---|---|---|")
        lines.extend(_diff_rows(comparison, AWAITING_ANSWER))
    else:
        lines.append("新旧两侧的 pending_question / answer_unconfirmed / answered_since_report 全部一致。")
    lines.append("")
    lines.append("## 5. 其他差异")
    lines.append("")
    for category, title in ((STAGE, "阶段"), (OTHER, "其他字段")):
        items = comparison.by_category(category)
        lines.append(f"### {title}：{len(items)} 处")
        lines.append("")
        if items:
            lines.append("| 票 | 字段 | 旧 | 新 | 解释 | 证据记录 |")
            lines.append("|---|---|---|---|---|---|")
            lines.extend(_diff_rows(comparison, category))
            lines.append("")
        else:
            lines.append("无。")
            lines.append("")
    if comparison.only_old or comparison.only_new:
        lines.append("### 只有一侧存在的票（不做标题配对）")
        lines.append("")
        if comparison.only_old:
            lines.append("- 仅旧有新无：" + ", ".join(f"`{x}`" for x in comparison.only_old))
        if comparison.only_new:
            lines.append("- 仅新有旧无：" + ", ".join(f"`{x}`" for x in comparison.only_new))
        lines.append("")
    lines.append("## 6. 一键停用开关")
    lines.append("")
    lines.append("| 项 | 值 |")
    lines.append("|---|---|")
    lines.append(f"| 开关文件 | `{context.switch['path']}` |")
    lines.append(f"| 当前状态 | {'**已停用**' if not context.switch['enabled'] else '启用'} |")
    lines.append(f"| 环境覆盖 | `{context.switch.get('env_override') or '—'}` |")
    lines.append("")
    lines.append("停用后本命令在读账本之前退出，不计算、不写报告；观察器与 Loop 是两个进程，")
    lines.append("账本又是只读句柄，因此停用观察器不影响原流程。")
    lines.append("")
    lines.append("## 7. 结论")
    lines.append("")
    if comparison.failed:
        lines.append(
            "影子失败：存在无法解释的取消/待答差异（或仅一侧存在的票）。"
            "按 §9 停用新计算，并把本报告与 `failure-sample-*.json` 一起保留。"
        )
    else:
        lines.append(
            "影子通过：取消与待答差异均可由账本中的显式记录解释；"
            "且新逻辑没有写账本、没有派发、没有通知。"
        )
    lines.append("")
    return "\n".join(lines)


# -- run -----------------------------------------------------------------------


def _failure_sample(context: ReportContext | None, reason: str) -> dict[str, Any]:
    sample: dict[str, Any] = {
        "at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "reason": reason,
    }
    if context is None:
        return sample
    comparison = context.comparison
    view = context.view
    ids = {item.ticket_id for item in comparison.unexplained}
    ids.update(comparison.only_old)
    ids.update(comparison.only_new)
    sample.update(
        {
            "ledger": view.path,
            "sha256": view.sha256,
            "unexplained": [item.to_dict() for item in comparison.unexplained],
            "only_old": list(comparison.only_old),
            "only_new": list(comparison.only_new),
            "records": [
                {"key": record.key, "kind": record.kind, "payload": dict(record.payload)}
                for record in view.records
                if str(record.payload.get("ticket_id", "")) in ids
                or any(
                    isinstance(item, Mapping) and str(item.get("id", "")) in ids
                    for item in (record.payload.get("tickets", ()) or ())
                )
            ],
            "tickets": {
                ticket_id: dict(view.raw_tickets.get(ticket_id, {}))
                for ticket_id in sorted(ids)
            },
        }
    )
    return sample


def run(args: argparse.Namespace) -> int:
    out = Path(args.out).expanduser()
    switch = ShadowSwitch(args.switch or (out / "shadow.switch"))

    if args.disable:
        status = switch.disable(reason=args.reason or "manual")
        print(json.dumps(status, ensure_ascii=False, indent=2))
        return 0
    if args.enable:
        status = switch.enable(reason=args.reason or "manual")
        print(json.dumps(status, ensure_ascii=False, indent=2))
        return 0
    if args.status:
        print(json.dumps(switch.status(), ensure_ascii=False, indent=2))
        return 0

    if not args.db:
        print("error: --db is required to run a shadow comparison", file=sys.stderr)
        return 3
    status = switch.status()
    if not status["enabled"] and not args.force:
        print(
            json.dumps(
                {
                    "enabled": False,
                    "skipped": "shadow disabled by switch; ledger was not read",
                    "switch": status,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    try:
        view = read_ledger(args.db)
    except ObserverError as exc:
        print(f"observer error: {exc}", file=sys.stderr)
        return 3

    entry = _entry(args.config)
    version = _version()
    try:
        snapshot = rebuild(view.records)
        correlation = correlate(view)
        comparison = compare(
            view.tickets,
            snapshot,
            view.records,
            old_raw=view.raw_tickets,
        )
    except Exception as exc:  # noqa: BLE001 - the sample is the deliverable
        out.mkdir(parents=True, exist_ok=True)
        sample = _failure_sample(None, f"{type(exc).__name__}: {exc}")
        path = out / f"failure-sample-{int(time.time())}.json"
        path.write_text(json.dumps(sample, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"shadow computation failed: {exc}; sample kept at {path}", file=sys.stderr)
        if args.auto_disable:
            switch.disable(reason="shadow computation raised")
        return 2

    context = ReportContext(
        view=view,
        comparison=comparison,
        correlation=correlation,
        entry=entry,
        version=version,
        switch=switch.status(),
        label=args.label,
    )

    out.mkdir(parents=True, exist_ok=True)
    markdown = render_markdown(context)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    stem = args.name or "shadow-report"
    md_path = out / f"{stem}.md"
    json_path = out / f"{stem}.json"
    md_path.write_text(markdown + "\n", encoding="utf-8")
    payload = {
        "observer": version,
        "ledger": {
            "path": view.path,
            "sha256": view.sha256,
            "schema_version": view.schema_version,
            "counts": dict(view.counts),
            "read_only": True,
        },
        "entry": entry,
        "samples": _sample(view),
        "correlation": correlation.to_dict(),
        "shadow": comparison.to_dict(),
        "switch": context.switch,
        "label": context.label,
        "generated_stamp": stamp,
    }
    json_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )

    if comparison.failed:
        sample_path = out / f"failure-sample-{stamp}.json"
        sample_path.write_text(
            json.dumps(_failure_sample(context, "shadow gate failed"), ensure_ascii=False, indent=2)
            + "\n",
            encoding="utf-8",
        )
        if args.auto_disable:
            switch.disable(reason="shadow gate failed")
        if not args.json:
            print(markdown)
        print(
            f"shadow failed: {len(comparison.unexplained)} unexplained gate `"
            f"difference(s); sample kept at {sample_path}",
            file=sys.stderr,
        )
        return 2

    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
    else:
        print(markdown)
    print(f"wrote {md_path} and {json_path}", file=sys.stderr)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", help="ledger path (opened read-only)")
    parser.add_argument("--out", default="reports/a23-shadow", help="report directory")
    parser.add_argument("--switch", default=None, help="switch file path")
    parser.add_argument("--config", default=None, help="optional TOML for the real entry")
    parser.add_argument("--label", default="", help="human label for this sample")
    parser.add_argument("--name", default="shadow-report", help="report file stem")
    parser.add_argument("--json", action="store_true", help="print the JSON payload")
    parser.add_argument("--force", action="store_true", help="run even if the switch is off")
    parser.add_argument(
        "--auto-disable",
        action="store_true",
        help="flip the switch off when the shadow gate fails",
    )
    parser.add_argument("--enable", action="store_true", help="enable the observer")
    parser.add_argument("--disable", action="store_true", help="disable the observer")
    parser.add_argument("--status", action="store_true", help="print switch status")
    parser.add_argument("--reason", default="", help="reason recorded by the switch")
    return parser


def main(argv: list[str] | None = None) -> int:
    return run(build_parser().parse_args(argv))


if __name__ == "__main__":
    raise SystemExit(main())
