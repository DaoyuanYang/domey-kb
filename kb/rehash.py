"""M4 全量重归类（rehash）：把「缓存看不见的陈旧归类」强制对账。

与增量 scan 的区别：scan 只重建 ChangeSet 命中 + 维护队列（按行字段判过期），
rehash 对**每个 doc 重新计算 derived_hash**（含 buckets 参数），能捕获
config 关键词变更这类缓存完全看不见的漂移。

模式语义：
- llm 模式：missing / degraded / prompt·model 过期 / hash 不符 → 重新归类
  （LLM 优先，预算内；失败回退规则）
- rule 模式：只重归类「rule 身份且 hash 不符」的（config 变更自愈）；
  已有 LLM 产物不动（离线不毁掉已花的钱）
- 归类结果 bucket 变了 → 计 moved；assignments 改写、桶 digest 经
  execute_digests 对账重建；meta 计数清零

rehash 基于最近一次扫描的内容快照（改完文件先 `kb scan` 再 rehash）。
"""

from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass, field

from kb.cascade import execute_digests
from kb.config import KBConfig
from kb.llm.base import LLMRequest, derived_hash
from kb.llm.errors import LLMUnavailable
from kb.llm.prompts import load_prompt
from kb.models import ChangeSet
from kb.rebuild import (
    LLM_ATTEMPTS,
    RULE_MODEL,
    RULE_PROMPT_VERSION,
    _parse_json,
    assign_params,
    rule_classify,
)
from kb.store import Store, now_iso

LLM_MAX_TOKENS = 1000


@dataclass
class RehashOutcome:
    product_rows: list[dict] = field(default_factory=list)
    assignment_rows: list[dict] = field(default_factory=list)
    assignment_deletes: list[str] = field(default_factory=list)
    rebuilt: list[str] = field(default_factory=list)
    moved: int = 0
    pending: int = 0
    llm_stats: dict = field(default_factory=dict)


def _llm_identity(llm) -> str:
    return str(getattr(llm, "model", None) or llm.name)


def reclassify_docs(
    store: Store,
    cfg: KBConfig,
    llm,
    exclude_unit_ids: set[str] | None = None,
    spent_tokens: int = 0,
    dry_run: bool = False,
) -> RehashOutcome:
    """对每个 doc 单元做缓存感知的强制归类对账（staged writes，不落盘）。"""
    out = RehashOutcome()
    out.llm_stats = {
        "calls": 0, "cache_hits": 0, "tokens_in": 0, "tokens_out": 0,
        "ms": 0, "degraded": 0, "budget_hit": False,
    }
    if dry_run or not cfg.buckets:
        return out

    llm_on = llm is not None and getattr(llm, "configured", False)
    try:
        classify_prompt = load_prompt("classify")
    except FileNotFoundError:
        classify_prompt = None
        llm_on = False

    exclude = exclude_unit_ids or set()
    budget = cfg.max_tokens_per_scan
    spent = spent_tokens
    now = now_iso()

    prior = {
        r["unit_id"]: dict(r)
        for r in store.conn.execute(
            "SELECT unit_id, bucket, source_hash FROM assignments"
        ).fetchall()
    }
    docs = store.conn.execute(
        "SELECT unit_id, relpath, anchor_path, heading, content_hash, content"
        " FROM units WHERE level='doc' ORDER BY relpath"
    ).fetchall()

    for doc in docs:
        uid = doc["unit_id"]
        if uid in exclude:
            continue
        content = doc["content"]
        if not content:
            continue  # 回填未完成/失败 → 等下轮
        content_hash = doc["content_hash"]
        params = assign_params(cfg)
        p_row = store.conn.execute(
            "SELECT derived_hash, prompt_version, model, degraded"
            " FROM products WHERE derived_id=?",
            (f"assign:unit:{uid}",),
        ).fetchone()

        # ---- 缓存感知跳过 ----
        if p_row is not None:
            if llm_on and classify_prompt is not None:
                identity_ok = (
                    not p_row["degraded"]
                    and p_row["prompt_version"] == classify_prompt.version
                    and p_row["model"] == _llm_identity(llm)
                )
                expected = derived_hash(
                    "assign", classify_prompt.version, _llm_identity(llm),
                    params, [content_hash],
                )
                if identity_ok and p_row["derived_hash"] == expected:
                    out.llm_stats["cache_hits"] += 1
                    continue
            elif not llm_on:
                if p_row["prompt_version"] == RULE_PROMPT_VERSION:
                    expected = derived_hash(
                        "assign", RULE_PROMPT_VERSION, RULE_MODEL,
                        params, [content_hash],
                    )
                    if p_row["derived_hash"] == expected:
                        out.llm_stats["cache_hits"] += 1
                        continue
                else:
                    # rule 模式不毁 LLM 产物
                    out.llm_stats["cache_hits"] += 1
                    continue

        # ---- 重新归类 ----
        payload: dict | None = None
        method = "rule"
        degraded = 1
        tokens_in = tokens_out = 0
        if llm_on and classify_prompt is not None:
            if spent >= budget:
                out.llm_stats["budget_hit"] = True
                out.pending += 1
            else:
                user = _format_classify(classify_prompt.text, cfg, doc)
                req = LLMRequest(
                    system="你是严格的 JSON 输出器，只输出要求的 JSON 对象。",
                    user=user,
                    max_tokens=LLM_MAX_TOKENS,
                    purpose="assign",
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
                        b = parsed.get("bucket")
                        if b in cfg.buckets:
                            payload = {"bucket": b, "confidence": parsed.get(
                                "confidence", 0.5)}
                            method, degraded = "llm", 0
                            tokens_in, tokens_out = resp.tokens_in, resp.tokens_out
                            break
                    except (ValueError, json.JSONDecodeError, AttributeError):
                        continue
                if payload is None:
                    out.llm_stats["degraded"] += 1
                    out.pending += 1
        if payload is None:
            payload = rule_classify(content, cfg.buckets)
            if payload is None:
                # 归不出类：删旧归属（进 unassigned，计入漂移分子）
                if uid in prior:
                    out.assignment_deletes.append(uid)
                    out.rebuilt.append(f"assign:unit:{uid}")
                continue

        if uid in prior and prior[uid]["bucket"] != payload["bucket"]:
            out.moved += 1  # 新增分配不计 moved（churn 在 drift 侧计）

        pver, pmodel = (
            (classify_prompt.version, _llm_identity(llm))
            if llm_on and classify_prompt is not None
            else (RULE_PROMPT_VERSION, RULE_MODEL)
        )
        expected = derived_hash("assign", pver, pmodel, params, [content_hash])
        out.product_rows.append({
            "derived_id": f"assign:unit:{uid}",
            "kind": "assign",
            "target": uid,
            "derived_hash": expected,
            "payload": json.dumps(payload, ensure_ascii=False),
            "provider": "llm" if method == "llm" else "rule",
            "prompt_version": pver,
            "model": pmodel,
            "tokens_in": tokens_in,
            "tokens_out": tokens_out,
            "degraded": degraded,
            "created_at": now,
        })
        out.rebuilt.append(f"assign:unit:{uid}")
        out.assignment_rows.append({
            "unit_id": uid,
            "bucket": payload["bucket"],
            "method": method,
            "source_hash": content_hash,
            "updated_at": now,
        })
    return out


def _format_classify(text: str, cfg: KBConfig, doc) -> str:
    """按 classify prompt 实际占位符填充（与 rebuild.call_llm 同口径）。"""
    try:
        return text.format(
            level="文档",
            heading=doc["heading"] or doc["relpath"],
            buckets="\n".join(f"- {b}" for b in cfg.buckets),
            content=(doc["content"] or "")[:6000],
        )
    except (KeyError, IndexError):
        return text


def run_rehash(
    root, cfg: KBConfig, store: Store, llm, dry_run: bool = False
) -> dict:
    """`kb rehash` 主体：全量重归类 + digest 对账 + 计数清零（调用方持 ScanLock）。"""
    from kb.pipeline import ScanLock  # 局部导入避免环

    t0 = time.monotonic()
    with ScanLock(root / ".kb"):
        outcome = reclassify_docs(store, cfg, llm, dry_run=dry_run)
        dig = execute_digests(
            store, cfg, llm, ChangeSet(),
            staged_assignment_rows=outcome.assignment_rows,
            staged_product_rows=outcome.product_rows,
            spent_tokens=(
                outcome.llm_stats.get("tokens_in", 0)
                + outcome.llm_stats.get("tokens_out", 0)
            ),
            dry_run=dry_run,
        )
        duration_ms = int((time.monotonic() - t0) * 1000)
        if dry_run:
            return {
                "moved": outcome.moved, "rebuilt": len(outcome.rebuilt),
                "duration_ms": duration_ms, "dry_run": True,
                "llm": outcome.llm_stats,
            }

        now = now_iso()
        with store.conn:
            for did in outcome.assignment_deletes:
                store.conn.execute(
                    "DELETE FROM assignments WHERE unit_id=?", (did,)
                )
            for did in dig.deleted:
                store.conn.execute(
                    "DELETE FROM products WHERE derived_id=?", (did,)
                )
            for pr in outcome.product_rows + dig.product_rows:
                store.conn.execute(
                    "INSERT OR REPLACE INTO products (derived_id, kind, target,"
                    " derived_hash, payload, provider, prompt_version, model,"
                    " tokens_in, tokens_out, degraded, created_at)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        pr["derived_id"], pr["kind"], pr["target"],
                        pr["derived_hash"], pr["payload"], pr.get("provider"),
                        pr.get("prompt_version"), pr.get("model"),
                        pr.get("tokens_in"), pr.get("tokens_out"),
                        pr.get("degraded", 0), pr["created_at"],
                    ),
                )
            for ar in outcome.assignment_rows:
                store.conn.execute(
                    "INSERT OR REPLACE INTO assignments"
                    " (unit_id, bucket, method, source_hash, updated_at)"
                    " VALUES (?,?,?,?,?)",
                    (
                        ar["unit_id"], ar["bucket"], ar["method"],
                        ar["source_hash"], ar["updated_at"],
                    ),
                )
            for did in dig.dependency_deletes:
                store.conn.execute(
                    "DELETE FROM dependencies WHERE derived_id=?", (did,)
                )
            for derived_id, upstream_id, upstream_hash in dig.dependency_rows:
                store.conn.execute(
                    "INSERT OR REPLACE INTO dependencies"
                    " (derived_id, upstream_id, upstream_hash) VALUES (?,?,?)",
                    (derived_id, upstream_id, upstream_hash),
                )
            # 计数清零
            store.conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES"
                " ('assign_churn','0'), ('rehash_pending','0'),"
                " ('last_rehash_at',?)",
                (now,),
            )
            stats = {
                "moved": outcome.moved,
                "rebuilt": len(outcome.rebuilt) + len(dig.rebuilt),
                "duration_ms": duration_ms,
                "llm": {
                    **outcome.llm_stats,
                    "calls": outcome.llm_stats["calls"] + dig.llm_stats["calls"],
                    "tokens_in": outcome.llm_stats["tokens_in"]
                    + dig.llm_stats["tokens_in"],
                    "tokens_out": outcome.llm_stats["tokens_out"]
                    + dig.llm_stats["tokens_out"],
                    "degraded": outcome.llm_stats["degraded"]
                    + dig.llm_stats["degraded"],
                },
            }
            store.conn.execute(
                "INSERT INTO scans (scan_id, trigger, started_at, finished_at,"
                " status, stats) VALUES (?,?,?,?,?,?)",
                (
                    uuid.uuid4().hex, "rehash", now, now, "ok",
                    json.dumps(stats, ensure_ascii=False),
                ),
            )
    return {
        "moved": outcome.moved,
        "buckets": len({ar["bucket"] for ar in outcome.assignment_rows}),
        "rebuilt": len(outcome.rebuilt) + len(dig.rebuilt),
        "duration_ms": duration_ms,
        "llm": stats["llm"],
    }
