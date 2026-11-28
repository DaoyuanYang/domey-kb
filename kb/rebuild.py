"""M2 增量重建：summary / assign 产物的规划与执行（pipeline stage 3）。

职责边界：
- plan_rebuild   纯读：ChangeSet + 现有 products → 重建队列（含 LLM 升级维护队列）
- execute_rebuild 对队列执行 规则/LLM 生成 → staged writes（不碰 units 表）
- staged writes 由 store.apply_scan 在同一事务落盘

缓存两层（DESIGN §6）：
① 未变单元不进队列（ChangeSet 驱动；维护队列只补「缺失/降级/过期」）
② 进队列的先比对 derived_hash，命中零成本跳过

模式语义：
- rule 模式（llm 缺席 / --offline）：只补缺失产物；已有产物（含 LLM 产物）不动
- llm 模式：补缺失 + 升级 degraded / prompt 过期 / model 不符的产物
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field

from kb.config import KBConfig
from kb.llm.base import LLMRequest, derived_hash
from kb.llm.errors import LLMUnavailable
from kb.llm.prompts import Prompt, load_prompt
from kb.models import ChangeSet, UnitLevel
from kb.store import Store, now_iso

RULE_PROMPT_VERSION = "rule-v1"
RULE_MODEL = "rule"
SUMMARY_MAX_CHARS = 160
LLM_MAX_TOKENS = 1000
LLM_ATTEMPTS = 2
KINDS = ("summary", "assign")

_JSON_BLOCK = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.S)


# ---------------------------------------------------------------- 模型

@dataclass
class UnitTarget:
    unit_id: str
    level: UnitLevel
    relpath: str
    anchor_path: str
    heading: str | None
    content_hash: str
    content: str | None = None  # None → 执行时从 DB 读


@dataclass
class RebuildPlan:
    targets: list[UnitTarget] = field(default_factory=list)
    delete_derived: list[str] = field(default_factory=list)  # removed 单元的产物


@dataclass
class RebuildOutcome:
    product_rows: list[dict] = field(default_factory=list)
    assignment_rows: list[dict] = field(default_factory=list)
    delete_derived: list[str] = field(default_factory=list)
    rebuilt: list[str] = field(default_factory=list)
    pending: int = 0
    llm_stats: dict = field(default_factory=dict)


# ---------------------------------------------------------------- 规则路径（零网络）

def strip_frontmatter(text: str) -> tuple[str, list[str]]:
    """去掉 YAML frontmatter，返回 (正文, frontmatter tags)。幂等。"""
    if not text.startswith("---"):
        return text, []
    m = re.match(r"^---\s*\n(.*?)\n---\s*\n?", text, re.S)
    if not m:
        return text, []
    fm = m.group(1)
    tags: list[str] = []
    in_tags = False
    for line in fm.splitlines():
        if re.match(r"^tags\s*:", line):
            in_tags = True
            inline = line.split(":", 1)[1].strip().strip("[]")
            if inline:
                tags.extend(t.strip() for t in inline.split(",") if t.strip())
            continue
        if in_tags:
            lm = re.match(r"^\s*-\s*(.+)$", line)
            if lm:
                tags.append(lm.group(1).strip().strip("\"'"))
            else:
                in_tags = False
    return text[m.end():], tags


def _first_paragraph(body: str, limit: int = SUMMARY_MAX_CHARS) -> str:
    for block in re.split(r"\n\s*\n", body):
        line = " ".join(seg.strip() for seg in block.strip().splitlines() if seg.strip())
        if not line or line.startswith("#") or line.startswith("```"):
            continue
        line = re.sub(r"[#*`>|\[\]()]", "", line).strip()
        if line:
            return line[:limit] + ("…" if len(line) > limit else "")
    return ""


def rule_summarize(content: str, buckets: dict[str, list[str]]) -> dict:
    body, fm_tags = strip_frontmatter(content or "")
    summary = _first_paragraph(body)
    tags = list(fm_tags)
    seen = set(tags)
    for kws in buckets.values():
        for kw in kws:
            if kw in body and kw not in seen:
                tags.append(kw)
                seen.add(kw)
            if len(tags) >= 5:
                break
        if len(tags) >= 5:
            break
    return {"summary": summary, "tags": tags[:5]}


def assign_params(cfg: KBConfig) -> dict:
    """归类产物 hash 参数：桶名 + 关键词全量入参。

    只放桶名会让「桶内关键词增删」对 derived_hash 完全不可见
    （scan 和 rehash 都会缓存命中）——关键词变更必须让 hash 变。
    """
    return {"buckets": {b: sorted(kws) for b, kws in cfg.buckets.items()}}


def rule_classify(content: str, buckets: dict[str, list[str]]) -> dict | None:
    """关键词打分归类；全部 0 命中 → None（不分配，等待 LLM 升级）。"""
    body, _ = strip_frontmatter(content or "")
    best_bucket, best_score = None, 0
    for bucket, kws in buckets.items():
        score = sum(body.count(kw) for kw in kws)
        if score > best_score:
            best_bucket, best_score = bucket, score
    if best_bucket is None:
        return None
    confidence = round(best_score / (best_score + 3.0), 3)
    return {"bucket": best_bucket, "confidence": confidence}


# ---------------------------------------------------------------- 规划

def _required_kinds(level: UnitLevel, cfg: KBConfig) -> tuple[str, ...]:
    kinds = ["summary"]
    if level == UnitLevel.DOC and cfg.buckets:
        kinds.append("assign")
    return tuple(kinds)


def _llm_identity(llm) -> str:
    return str(getattr(llm, "model", None) or llm.name)


def plan_rebuild(
    store: Store,
    changes: ChangeSet,
    cfg: KBConfig,
    llm,
) -> RebuildPlan:
    plan = RebuildPlan()
    llm_on = llm is not None and getattr(llm, "configured", False)
    targets: dict[str, UnitTarget] = {}

    # 1) ChangeSet 驱动：added/changed/moved 的 doc/section
    for ch in changes.added + changes.changed + changes.moved:
        if ch.level not in (UnitLevel.DOC, UnitLevel.SECTION):
            continue
        targets[ch.unit_id] = UnitTarget(
            unit_id=ch.unit_id,
            level=ch.level,
            relpath=ch.relpath,
            anchor_path=ch.anchor_path,
            heading=ch.heading,
            content_hash=ch.new_hash or "",
            content=ch.new_content,
        )

    # 2) removed：产物随之删除（assignments 由 FK 级联）
    for ch in changes.removed:
        for kind in KINDS:
            plan.delete_derived.append(f"{kind}:unit:{ch.unit_id}")

    # 3) 维护队列：补缺失；llm 模式下另升级 degraded/过期产物
    try:
        summarize_prompt = load_prompt("summarize")
        classify_prompt = load_prompt("classify")
    except FileNotFoundError:
        summarize_prompt = classify_prompt = None  # 打包缺失 → 维护队列停摆，不阻塞

    stored: dict[tuple[str, str], dict] = {}
    if summarize_prompt is not None:
        rows = store.conn.execute(
            "SELECT derived_id, kind, target, prompt_version, model, degraded"
            " FROM products WHERE kind IN ('summary','assign')"
        ).fetchall()
        for r in rows:
            stored[(r["kind"], r["target"])] = dict(r)

    def stale_or_missing(kind: str, unit_id: str) -> bool:
        row = stored.get((kind, unit_id))
        if row is None:
            return True
        if not llm_on:
            return False  # rule 模式：已有产物一律不动
        if row["degraded"]:
            return True
        if kind == "summary" and summarize_prompt is None:
            return False
        if kind == "assign" and classify_prompt is None:
            return False
        want_ver = (
            summarize_prompt.version if kind == "summary" else classify_prompt.version
        )
        return row["prompt_version"] != want_ver or row["model"] != _llm_identity(llm)

    if summarize_prompt is not None:
        rows = store.conn.execute(
            "SELECT unit_id, level, relpath, anchor_path, heading, content_hash"
            " FROM units WHERE level IN ('doc','section')"
        ).fetchall()
        for r in rows:
            kinds = _required_kinds(UnitLevel(r["level"]), cfg)
            if any(stale_or_missing(k, r["unit_id"]) for k in kinds):
                uid = r["unit_id"]
                if uid not in targets:
                    targets[uid] = UnitTarget(
                        unit_id=uid,
                        level=UnitLevel(r["level"]),
                        relpath=r["relpath"],
                        anchor_path=r["anchor_path"],
                        heading=r["heading"],
                        content_hash=r["content_hash"],
                        content=None,  # 执行时从 DB 读
                    )

    plan.targets = sorted(
        targets.values(), key=lambda t: (t.level.value, t.relpath, t.anchor_path)
    )
    return plan


# ---------------------------------------------------------------- 执行

def _parse_json(text: str) -> dict:
    m = _JSON_BLOCK.search(text)
    raw = m.group(1) if m else text.strip()
    start, end = raw.find("{"), raw.rfind("}")
    if start == -1 or end <= start:
        raise ValueError("LLM 输出不含 JSON 对象")
    obj = json.loads(raw[start : end + 1])
    if not isinstance(obj, dict):
        raise ValueError("LLM 输出不是 JSON 对象")
    return obj


def execute_rebuild(
    plan: RebuildPlan,
    store: Store,
    cfg: KBConfig,
    llm,
    dry_run: bool = False,
) -> RebuildOutcome:
    outcome = RebuildOutcome(delete_derived=list(plan.delete_derived))
    outcome.llm_stats = {
        "calls": 0, "cache_hits": 0, "tokens_in": 0, "tokens_out": 0,
        "ms": 0, "degraded": 0, "budget_hit": False,
    }
    if dry_run or not plan.targets:
        return outcome

    llm_on = llm is not None and getattr(llm, "configured", False)
    try:
        summarize_prompt = load_prompt("summarize")
        classify_prompt = load_prompt("classify")
    except FileNotFoundError:
        # 打包缺失：只落 deletes，不生成（扫描不失败）
        return outcome
    now = now_iso()
    budget = cfg.max_tokens_per_scan
    spent = 0

    content_cache: dict[str, str | None] = {}

    def unit_content(t: UnitTarget) -> str:
        if t.content is not None:
            return t.content
        if t.unit_id not in content_cache:
            row = store.conn.execute(
                "SELECT content, content_hash FROM units WHERE unit_id=?",
                (t.unit_id,),
            ).fetchone()
            # 只信任 hash 一致的 DB 内容：changeset 目标在 persist 前 DB 还是旧值
            if row is None or row["content_hash"] != t.content_hash:
                content_cache[t.unit_id] = ""
            else:
                content_cache[t.unit_id] = row["content"] or ""
        return content_cache[t.unit_id]

    def identities(kind: str) -> tuple[str, str]:
        """(prompt_version, model) —— 当前模式下的期望身份。"""
        if llm_on:
            p = summarize_prompt if kind == "summary" else classify_prompt
            return p.version, _llm_identity(llm)
        return RULE_PROMPT_VERSION, RULE_MODEL

    def call_llm(prompt: Prompt, kind: str, heading: str, body: str):
        """返回 (payload, tokens_in, tokens_out) 或 None（失败/预算尽 → 走规则）。"""
        nonlocal spent
        if spent >= budget:
            outcome.llm_stats["budget_hit"] = True
            return None
        user = prompt.text.format(
            level="文档",
            heading=heading or "(无标题)",
            buckets="\n".join(f"- {b}" for b in cfg.buckets),
            content=body[:6000],
        )
        req = LLMRequest(
            system="你是严格的 JSON 输出器，只输出要求的 JSON 对象。",
            user=user,
            max_tokens=LLM_MAX_TOKENS,
            purpose=kind,
        )
        last_err: Exception | None = None
        for _ in range(LLM_ATTEMPTS):
            t0 = time.monotonic()
            try:
                resp = llm.generate(req)
            except LLMUnavailable as e:
                last_err = e
                time.sleep(0.05)
                continue
            outcome.llm_stats["ms"] += int((time.monotonic() - t0) * 1000)
            outcome.llm_stats["calls"] += 1
            outcome.llm_stats["tokens_in"] += resp.tokens_in
            outcome.llm_stats["tokens_out"] += resp.tokens_out
            spent += resp.tokens_in + resp.tokens_out
            try:
                return _parse_json(resp.text), resp.tokens_in, resp.tokens_out
            except (ValueError, json.JSONDecodeError) as e:
                last_err = e
                continue
        # 全部尝试失败 → 规则降级（provider 故障静默降级，扫描绝不失败）
        outcome.llm_stats["degraded"] += 1
        return None

    for t in plan.targets:
        content = unit_content(t)
        if not content:
            continue
        body, _ = strip_frontmatter(content)
        kinds = _required_kinds(t.level, cfg)
        for kind in kinds:
            prompt = summarize_prompt if kind == "summary" else classify_prompt
            params = (
                {"max_chars": SUMMARY_MAX_CHARS}
                if kind == "summary"
                else assign_params(cfg)
            )
            prompt_version, model = identities(kind)
            expected = derived_hash(
                kind, prompt_version, model, params, [t.content_hash]
            )
            derived_id = f"{kind}:unit:{t.unit_id}"
            row = store.conn.execute(
                "SELECT derived_hash FROM products WHERE derived_id=?", (derived_id,)
            ).fetchone()
            if row is not None and row["derived_hash"] == expected:
                outcome.llm_stats["cache_hits"] += 1
                continue

            payload: dict | None = None
            method = "rule"
            degraded = 1
            tokens_in = tokens_out = 0
            if llm_on:
                got = call_llm(prompt, kind, t.heading or "", body)
                if got is not None:
                    payload, tokens_in, tokens_out = got
                    method, degraded = "llm", 0
            if payload is None:
                if kind == "summary":
                    payload = rule_summarize(content, cfg.buckets)
                else:
                    payload = rule_classify(content, cfg.buckets)
                    if payload is None:
                        # 无关键词命中：不分配（等 LLM 升级），不产 summary 之外的产物
                        outcome.pending += 1 if llm_on else 0
                        continue

            outcome.product_rows.append({
                "derived_id": derived_id,
                "kind": kind,
                "target": t.unit_id,
                "derived_hash": expected,
                "payload": json.dumps(payload, ensure_ascii=False),
                "provider": "llm" if method == "llm" else "rule",
                "prompt_version": prompt_version,
                "model": model,
                "tokens_in": tokens_in,
                "tokens_out": tokens_out,
                "degraded": degraded,
                "created_at": now,
            })
            outcome.rebuilt.append(derived_id)
            if kind == "assign":
                outcome.assignment_rows.append({
                    "unit_id": t.unit_id,
                    "bucket": payload["bucket"],
                    "method": method,
                    "source_hash": t.content_hash,
                    "updated_at": now,
                })
            if llm_on and degraded:
                outcome.pending += 1

    return outcome
