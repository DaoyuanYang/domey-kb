"""M3 级联失效：依赖表 + 桶综述（digest）产物。

两段式失效检测（DESIGN §7）：
- 快查（cascade 阶段）：本轮 ChangeSet 涉及的桶 = 候选集合（保守超集）
- 确认（rebuild 阶段尾）：按「最终成员集 + doc content_hash」重算
  derived_hash，与存储值比对 —— 相同则零成本放行，不同才重建

digest 是首个多上游产物：upstream = 桶内全部成员 doc 单元的 content_hash
排序拼接（README §2.3：成员任一变化 → 该桶单独失效，其他桶零成本）。

模式语义镜像 kb/rebuild.py：
- rule 模式（llm 缺席 / --offline）：只在成员集变化（dependencies 快照比对）
  或产物缺失时重建；已有产物身份不动
- llm 模式：hash 不符 / degraded / prompt·model 过期 → 重建升级
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field

from kb.config import KBConfig
from kb.llm.base import LLMRequest, derived_hash
from kb.llm.errors import LLMUnavailable
from kb.llm.prompts import load_prompt
from kb.models import ChangeSet, UnitLevel
from kb.rebuild import (
    LLM_ATTEMPTS,
    RULE_MODEL,
    RULE_PROMPT_VERSION,
    _parse_json,
    rule_classify,
)
from kb.store import Store, now_iso

DIGEST_KIND = "digest"
DIGEST_MAX_TOKENS = 1000
DIGEST_SUMMARY_CHARS = 300


def digest_derived_id(bucket: str) -> str:
    return f"digest:bucket:{bucket}"


# ---------------------------------------------------------------- 快查（stage 2）

@dataclass
class CascadePlan:
    candidate_buckets: set[str] = field(default_factory=set)


def plan_cascade(store: Store, changes: ChangeSet, cfg: KBConfig) -> CascadePlan:
    """保守候选集：本轮变更可能波及的桶（用于 stats.invalidations）。

    涉及单元已有的归属桶 + 新增/变更 doc 的规则预览桶。
    section/paragraph 变更也计入（其 doc 父单元内容必然变化 → 成员 hash 变）。
    """
    plan = CascadePlan()
    if not cfg.buckets:
        return plan
    touched_units = {
        c.unit_id for c in changes.added + changes.changed + changes.moved
    } | {c.unit_id for c in changes.removed}
    if not touched_units:
        return plan
    rows = store.conn.execute("SELECT unit_id, bucket FROM assignments").fetchall()
    for r in rows:
        if r["unit_id"] in touched_units:
            plan.candidate_buckets.add(r["bucket"])
    # 新增/变更 doc 的规则预览桶（新归属可能落在的桶）
    for c in changes.added + changes.changed + changes.moved:
        if c.level != UnitLevel.DOC or not c.new_content:
            continue
        got = rule_classify(c.new_content, cfg.buckets)
        if got:
            plan.candidate_buckets.add(got["bucket"])
    return plan


# ---------------------------------------------------------------- 最终成员集

def final_membership(
    store: Store,
    changes: ChangeSet,
    cfg: KBConfig,
    staged_assignment_rows: list[dict],
) -> dict[str, list[tuple[str, str]]]:
    """扫描后的桶成员：bucket → [(unit_id, content_hash)]（仅 doc、仅已配置桶）。"""
    if not cfg.buckets:
        return {}
    removed = {c.unit_id for c in changes.removed}
    new_hash = {
        c.unit_id: c.new_hash
        for c in changes.added + changes.changed + changes.moved
        if c.new_hash
    }
    staged_bucket = {ar["unit_id"]: ar["bucket"] for ar in staged_assignment_rows}

    members: dict[str, list[tuple[str, str]]] = {b: [] for b in cfg.buckets}
    rows = store.conn.execute(
        """
        SELECT a.unit_id AS unit_id, a.bucket AS bucket, u.content_hash AS content_hash
        FROM assignments a JOIN units u ON u.unit_id = a.unit_id
        WHERE u.level='doc'
        """
    ).fetchall()
    seen: set[str] = set()
    for r in rows:
        uid = r["unit_id"]
        if uid in removed:
            continue
        bucket = staged_bucket.get(uid, r["bucket"])
        if bucket not in members:
            continue
        members[bucket].append((uid, new_hash.get(uid, r["content_hash"])))
        seen.add(uid)
    # 新增 doc（DB 里还没有 assignment 行）
    for uid, bucket in staged_bucket.items():
        if uid in seen or uid in removed or bucket not in members:
            continue
        if uid in new_hash:
            members[bucket].append((uid, new_hash[uid]))
    for b in members:
        members[b].sort()
    return members


def _stored_membership(store: Store, derived_id: str) -> list[str] | None:
    """依赖表里该产物的上游 hash 快照（排序）；无行 → None。"""
    rows = store.conn.execute(
        "SELECT upstream_hash FROM dependencies WHERE derived_id=?", (derived_id,)
    ).fetchall()
    if not rows:
        return None
    return sorted(r["upstream_hash"] for r in rows)


# ---------------------------------------------------------------- 执行（stage 3 尾）

@dataclass
class DigestOutcome:
    product_rows: list[dict] = field(default_factory=list)
    dependency_rows: list[tuple[str, str, str]] = field(default_factory=list)
    dependency_deletes: list[str] = field(default_factory=list)
    rebuilt: list[str] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)
    cache_hits: int = 0
    pending: int = 0
    llm_stats: dict = field(default_factory=dict)


def _summary_index(store: Store, staged_product_rows: list[dict]) -> dict[str, str]:
    """unit_id → summary 文本（staged 覆盖 DB）。规则 digest 用。"""
    out: dict[str, str] = {}
    rows = store.conn.execute(
        "SELECT target, payload FROM products WHERE kind='summary'"
    ).fetchall()
    for r in rows:
        try:
            out[r["target"]] = json.loads(r["payload"]).get("summary", "")
        except json.JSONDecodeError:
            pass
    for pr in staged_product_rows:
        if pr["kind"] != "summary":
            continue
        try:
            out[pr["target"]] = json.loads(pr["payload"]).get("summary", "")
        except json.JSONDecodeError:
            pass
    return out


def execute_digests(
    store: Store,
    cfg: KBConfig,
    llm,
    changes: ChangeSet,
    staged_assignment_rows: list[dict],
    staged_product_rows: list[dict],
    spent_tokens: int = 0,
    dry_run: bool = False,
) -> DigestOutcome:
    out = DigestOutcome()
    out.llm_stats = {
        "calls": 0, "cache_hits": 0, "tokens_in": 0, "tokens_out": 0,
        "ms": 0, "degraded": 0, "budget_hit": False,
    }
    if dry_run:
        return out
    if not cfg.buckets:
        # 配置清空 → 清掉遗留 digest
        stale = store.conn.execute(
            "SELECT derived_id FROM products WHERE kind=?", (DIGEST_KIND,)
        ).fetchall()
        for r in stale:
            out.deleted.append(r["derived_id"])
            out.dependency_deletes.append(r["derived_id"])
        return out

    llm_on = llm is not None and getattr(llm, "configured", False)
    try:
        digest_prompt = load_prompt("digest")
    except FileNotFoundError:
        digest_prompt = None
        llm_on = False  # 打包缺失 → digest 走规则，不阻塞

    members = final_membership(store, changes, cfg, staged_assignment_rows)
    summaries = _summary_index(store, staged_product_rows)
    now = now_iso()
    budget = cfg.max_tokens_per_scan
    spent = spent_tokens

    stored_rows = store.conn.execute(
        "SELECT derived_id, target, derived_hash, degraded FROM products"
        " WHERE kind=?",
        (DIGEST_KIND,),
    ).fetchall()
    stored = {r["target"]: dict(r) for r in stored_rows}
    desired_buckets = {b for b, ms in members.items() if ms}

    # 1) 消失的桶 → 删产物 + 删依赖
    for bucket, row in stored.items():
        if bucket not in desired_buckets:
            out.deleted.append(row["derived_id"])
            out.dependency_deletes.append(row["derived_id"])

    # 2) 期望对账 → 重建 / 缓存命中
    for bucket in sorted(desired_buckets):
        ups = members[bucket]
        upstream_hashes = sorted(h for _, h in ups)
        if llm_on and digest_prompt is not None:
            prompt_version, model = digest_prompt.version, _llm_identity(llm)
        else:
            prompt_version, model = RULE_PROMPT_VERSION, RULE_MODEL
        expected = derived_hash(
            DIGEST_KIND, prompt_version, model, {"bucket": bucket}, upstream_hashes
        )
        derived_id = digest_derived_id(bucket)
        row = stored.get(bucket)
        if row is not None:
            if llm_on:
                # hash 含身份：不符即重建（含升级 rule→llm / prompt 过期）；
                # degraded=1（上轮 LLM 失败降级）也重建升级
                if row["derived_hash"] == expected and not row["degraded"]:
                    out.cache_hits += 1
                    out.llm_stats["cache_hits"] += 1
                    continue
            else:
                # rule 模式：已有产物不动 —— 仅成员集变化（依赖快照比对）才重建
                snap = _stored_membership(store, derived_id)
                if snap is not None and snap == upstream_hashes:
                    out.cache_hits += 1
                    continue
                # snap 为 None（无依赖行）且产物存在 → 无法确认，按变化重建自愈

        payload: dict | None = None
        degraded = 1
        tokens_in = tokens_out = 0
        if llm_on and digest_prompt is not None:
            if spent >= budget:
                out.llm_stats["budget_hit"] = True
                out.pending += 1
            else:
                member_lines = []
                for uid, _h in ups:
                    rel = store.conn.execute(
                        "SELECT relpath FROM units WHERE unit_id=?", (uid,)
                    ).fetchone()
                    label = rel["relpath"] if rel else uid
                    member_lines.append(f"- {label}: {summaries.get(uid) or '(无摘要)'}")
                user = digest_prompt.text.format(
                    bucket=bucket,
                    count=len(ups),
                    members="\n".join(member_lines),
                )
                req = LLMRequest(
                    system="你是严格的 JSON 输出器，只输出要求的 JSON 对象。",
                    user=user,
                    max_tokens=DIGEST_MAX_TOKENS,
                    purpose="digest",
                )
                for _ in range(LLM_ATTEMPTS):
                    t0 = time.monotonic()
                    try:
                        resp = llm.generate(req)
                    except LLMUnavailable:
                        time.sleep(0.05)
                        continue
                    out.llm_stats["ms"] += int((time.monotonic() - t0) * 1000)
                    out.llm_stats["calls"] += 1
                    out.llm_stats["tokens_in"] += resp.tokens_in
                    out.llm_stats["tokens_out"] += resp.tokens_out
                    spent += resp.tokens_in + resp.tokens_out
                    try:
                        parsed = _parse_json(resp.text)
                        payload = {
                            "summary": str(parsed.get("summary", ""))[:600],
                            "member_count": len(ups),
                            "updated_at": now,
                        }
                        degraded = 0
                        tokens_in, tokens_out = resp.tokens_in, resp.tokens_out
                        break
                    except (ValueError, json.JSONDecodeError, AttributeError):
                        continue
                if payload is None:
                    out.llm_stats["degraded"] += 1
                    out.pending += 1
        if payload is None:
            first_lines = [
                (summaries.get(uid) or "").strip() for uid, _ in ups
            ]
            first_lines = [x for x in first_lines if x]
            joined = "；".join(first_lines)
            payload = {
                "summary": joined[:DIGEST_SUMMARY_CHARS]
                + ("…" if len(joined) > DIGEST_SUMMARY_CHARS else ""),
                "member_count": len(ups),
                "updated_at": now,
            }

        out.product_rows.append({
            "derived_id": derived_id,
            "kind": DIGEST_KIND,
            "target": bucket,
            "derived_hash": expected,
            "payload": json.dumps(payload, ensure_ascii=False),
            "provider": "llm" if degraded == 0 else "rule",
            "prompt_version": prompt_version,
            "model": model,
            "tokens_in": tokens_in,
            "tokens_out": tokens_out,
            "degraded": degraded,
            "created_at": now,
        })
        out.rebuilt.append(derived_id)
        out.dependency_deletes.append(derived_id)
        out.dependency_rows.extend((derived_id, uid, h) for uid, h in ups)
    return out


def _llm_identity(llm) -> str:
    return str(getattr(llm, "model", None) or llm.name)
