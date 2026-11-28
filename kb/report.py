"""可解释报告：动了什么 / 为什么动 / 哪些没动（README §4 原则 4）。

同一套渲染逻辑服务两个来源：
- 内存中的 ScanResult（刚跑完的 scan）
- DB 中 scans + changes 行（`kb report` 回看历史）
DB 无 leaf 列：leaf ⟺ reason != ancestor-dirty（落盘前已把连带改写为该 reason）。
"""

from __future__ import annotations

import json

from kb.models import REASON_ANCESTOR_DIRTY

_KIND_ZH = {
    "added": "新增",
    "changed": "修改",
    "removed": "删除",
    "moved": "移动",
}
_LEVEL_ZH = {"doc": "文档", "section": "章节", "paragraph": "段落"}

_REASONS_ZH = {
    "content": "内容变化",
    "ancestor-dirty": "连带（上游变更）",
    "file-rename": "文件重命名",
    "anchor-rename": "锚点变化（标题/位置）",
    "ordinal-reconcile": "位置对账（id 保留）",
    "file-add": "新文件",
    "file-delete": "文件删除",
    "ordinal-sync": "序号校正",
}


def _stats(scan: dict) -> dict:
    """scans.stats 从 DB 读出是 JSON 字符串，从内存来是 dict —— 统一成 dict。"""
    stats = scan.get("stats") or {}
    if isinstance(stats, str):
        if not stats:
            return {}
        try:
            parsed = json.loads(stats)
            return parsed if isinstance(parsed, dict) else {}
        except json.JSONDecodeError:
            return {}
    return stats if isinstance(stats, dict) else {}


def _is_leaf(row: dict) -> bool:
    if "leaf" in row and row["leaf"] is not None:
        return bool(row["leaf"])
    return row.get("reason") != REASON_ANCESTOR_DIRTY


def _fmt_unit(row: dict) -> str:
    anchor = row.get("anchor_path") or "(根)"
    level = _LEVEL_ZH.get(row.get("level", ""), row.get("level", ""))
    return f"{row['relpath']} :: {anchor} [{level}]"


def _sorted_rows(rows: list[dict]) -> list[dict]:
    level_order = {"doc": 0, "section": 1, "paragraph": 2}
    return sorted(
        rows,
        key=lambda r: (r.get("relpath", ""), level_order.get(r.get("level", ""), 9), r.get("anchor_path", "")),
    )


def render_scan(scan: dict, changes: list[dict], counts: int | None = None) -> str:
    stats = _stats(scan)
    ch = stats.get("changes", {})
    lines: list[str] = []
    lines.append(
        f"扫描完成 scan={scan.get('scan_id', '?')[:12]} "
        f"trigger={scan.get('trigger', '?')} status={scan.get('status', '?')}"
    )
    if stats:
        lines.append(
            f"文件: 磁盘 {stats.get('files_on_disk', '?')} | "
            f"读取 {stats.get('files_read', '?')} | "
            f"快路径 {stats.get('files_fast', '?')} | "
            f"跳过 {len(stats.get('files_skipped', {}))}"
        )
        lines.append(
            f"变更: 新增 {ch.get('added', 0)} | 修改 {ch.get('changed', 0)} | "
            f"删除 {ch.get('removed', 0)} | 移动 {ch.get('moved', 0)} | "
            f"连带 {sum(1 for r in changes if not _is_leaf(r))}"
        )

    # 【动了什么】
    lines.append("")
    lines.append("【动了什么】")
    if not changes:
        lines.append("  （无变更 —— 与上一轮完全一致）")
    else:
        for r in _sorted_rows(changes):
            mark = "●" if _is_leaf(r) else "○"
            kind = _KIND_ZH.get(r.get("kind", ""), r.get("kind", ""))
            lines.append(f"  {mark} [{kind}] {_fmt_unit(r)}")

    # 【为什么动】
    lines.append("")
    lines.append("【为什么动】")
    if not changes:
        lines.append("  （无）")
    else:
        reasons: dict[str, int] = {}
        for r in changes:
            reasons[r.get("reason", "?")] = reasons.get(r.get("reason", "?"), 0) + 1
        for reason, n in sorted(reasons.items(), key=lambda x: -x[1]):
            zh = _REASONS_ZH.get(reason, reason)
            lines.append(f"  {zh} ({reason}): {n} 个单元")

    # 【哪些没动】
    lines.append("")
    lines.append("【哪些没动】")
    total = counts if counts is not None else stats.get("units_total")
    if total is None:
        lines.append("  （未知）")
    else:
        changed_units = len(changes)
        unchanged = total - changed_units
        lines.append(f"  单元未变 {unchanged} / 共 {total}")
        skipped = stats.get("files_skipped", {})
        fast = stats.get("files_fast", 0)
        lines.append(f"  文件快路径复用 {fast} 个（零成本）")
        if skipped:
            for rel, reason in sorted(skipped.items()):
                lines.append(f"  跳过 {rel}: {reason}")

    # 【成本】（M5：每次扫描的 LLM 花费 + 漂移状态）
    lines.append("")
    lines.append("【成本】")
    llm = stats.get("llm") or {}
    if llm.get("calls"):
        budget = "，预算截断" if llm.get("budget_hit") else ""
        lines.append(
            f"  LLM 调用 {llm.get('calls', 0)}"
            f"（缓存命中 {llm.get('cache_hits', 0)}） | "
            f"tokens in {llm.get('tokens_in', 0)} / out {llm.get('tokens_out', 0)} | "
            f"耗时 {llm.get('ms', 0)}ms | 降级 {llm.get('degraded', 0)}{budget}"
        )
    else:
        lines.append("  LLM 调用 0（规则路径 / 零网络）")
    drift = stats.get("drift")
    if isinstance(drift, dict):
        note = "，已排期 rehash" if drift.get("scheduled") else ""
        lines.append(
            f"  漂移 ratio={drift.get('ratio', 0)}"
            f"（阈值 {drift.get('threshold', '?')}，未分配 {drift.get('unassigned', 0)}"
            f" / 共 {drift.get('docs_total', 0)} doc）{note}"
        )
    rh = stats.get("rehash")
    if isinstance(rh, dict) and rh.get("auto"):
        lines.append(f"  自动 rehash：换桶 {rh.get('moved', 0)}")
    return "\n".join(lines)


def scan_to_json(scan: dict, changes: list[dict], counts: int | None = None) -> dict:
    stats = _stats(scan)
    return {
        "scan_id": scan.get("scan_id"),
        "trigger": scan.get("trigger"),
        "status": scan.get("status"),
        "started_at": scan.get("started_at"),
        "finished_at": scan.get("finished_at"),
        "stats": stats,
        "changes": [
            {**r, "leaf": _is_leaf(r)} for r in _sorted_rows(changes)
        ],
        "totals": {
            "units": counts if counts is not None else stats.get("units_total"),
            "changed": len(changes),
        },
    }


def cost_summary(store) -> dict:
    """累计成本（M5）：聚合 scans.stats.llm（含 rehash 轮次，无 schema 变更）。"""
    out = {
        "scans": 0,
        "calls": 0,
        "cache_hits": 0,
        "tokens_in": 0,
        "tokens_out": 0,
        "ms": 0,
        "degraded": 0,
    }
    rows = store.conn.execute(
        "SELECT stats FROM scans WHERE status='ok'"
    ).fetchall()
    for row in rows:
        stats = _stats({"stats": row["stats"]})
        llm = stats.get("llm") or {}
        if not llm:
            continue
        out["scans"] += 1
        for k in ("calls", "cache_hits", "tokens_in", "tokens_out", "ms", "degraded"):
            out[k] += int(llm.get(k) or 0)
    return out
