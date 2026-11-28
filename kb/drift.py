"""M4 结构自愈：归类漂移度量 + rehash 排期（pipeline stage 4 纯函数）。

漂移模型（hash table 负载因子风格，DESIGN §9）：

    churn_delta = 内容 leaf 变更导致换桶的 doc 数
                （rule→llm 同桶升级、纯移动、新增分配、配置类换桶不计）
    drift_ratio = (meta.assign_churn + churn_delta + 未分配 doc 数) / doc 总数

- 新增分配不计 churn：它把「未分配债务」移入已分配，分子净变化为 0/负，
  且随库增长计数会积累假漂移；债务本身由 unassigned 项计量
- `meta.assign_churn`：自上次 rehash 以来的累计换桶数（rehash 清零）
- ratio ≥ threshold → `stats.drift.scheduled=true` + `meta.rehash_pending=1`
- `[drift] auto_rehash=true` 时，下一次 scan（且 LLM 可用）自动执行 rehash
"""

from __future__ import annotations

from dataclasses import asdict, dataclass

from kb.config import KBConfig
from kb.models import ChangeSet


@dataclass
class DriftResult:
    ratio: float
    threshold: float
    churn: int          # 累计（含本轮 delta）
    churn_delta: int
    unassigned: int
    docs_total: int
    scheduled: bool

    def to_dict(self) -> dict:
        return asdict(self)


def churn_delta(store, changes: ChangeSet, staged_assignment_rows: list[dict]) -> int:
    """本轮「内容变更导致换桶」的 doc 数（只认 content 驱动的换桶）。"""
    prior = {
        r["unit_id"]: dict(r)
        for r in store.conn.execute(
            "SELECT unit_id, bucket, source_hash FROM assignments"
        ).fetchall()
    }
    delta = 0
    for ar in staged_assignment_rows:
        p = prior.get(ar["unit_id"])
        if p is None:
            continue  # 新增分配：债务从 unassigned 移到 assigned，不计 churn
        if p["bucket"] != ar["bucket"] and p["source_hash"] != ar["source_hash"]:
            delta += 1  # 内容变更导致换桶
        # 同桶升级（rule→llm）、同内容换桶（配置类）→ 不计
    return delta


def compute_drift(
    store, changes: ChangeSet, cfg: KBConfig, staged_assignment_rows: list[dict]
) -> DriftResult:
    stored_churn = int(store.get_meta("assign_churn") or "0")
    delta = churn_delta(store, changes, staged_assignment_rows)

    removed_docs = sum(1 for c in changes.removed if c.level.value == "doc")
    added_docs = sum(1 for c in changes.added if c.level.value == "doc")
    docs_total = (
        store.conn.execute(
            "SELECT COUNT(*) FROM units WHERE level='doc'"
        ).fetchone()[0]
        - removed_docs
        + added_docs
    )
    # 已分配：DB 归属（剔除本轮删除）∪ staged 新写入
    assigned = {
        r["unit_id"]
        for r in store.conn.execute(
            """
            SELECT a.unit_id FROM assignments a
            JOIN units u ON u.unit_id = a.unit_id WHERE u.level='doc'
            """
        ).fetchall()
    } - {c.unit_id for c in changes.removed if c.level.value == "doc"}
    assigned |= {ar["unit_id"] for ar in staged_assignment_rows}
    unassigned = max(0, docs_total - len(assigned))

    if docs_total <= 0:
        ratio = 0.0
    else:
        ratio = round((stored_churn + delta + unassigned) / docs_total, 4)
    return DriftResult(
        ratio=ratio,
        threshold=cfg.drift_threshold,
        churn=stored_churn + delta,
        churn_delta=delta,
        unassigned=unassigned,
        docs_total=docs_total,
        scheduled=ratio >= cfg.drift_threshold,
    )


def should_auto_rehash(store, cfg: KBConfig, llm) -> bool:
    """auto_rehash opt-in + 上轮已排期 + LLM 可用（watch/离线永不自动花钱）。"""
    if not cfg.auto_rehash:
        return False
    if llm is None or not getattr(llm, "configured", False):
        return False
    return store.get_meta("rehash_pending") == "1"
