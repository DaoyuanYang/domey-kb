"""问答编排：混合检索（FTS + 语义 RRF 融合）→ 引用 prompt → LLM → 答案。

状态语义（INTERACTION.md §3.6）：
- ok                    已配置且调用成功
- llm_not_configured    未配 LLM —— 200 + 检索 sources（降级不崩）
- retrieval_only        检索无结果 —— 200 + 空 sources
- LLMUnavailable        配置了但调用故障 —— 抛出 → 502（与未配置区分）
"""

from __future__ import annotations

import re
import time

from kb.llm.base import LLMRequest

MAX_QUESTION_CHARS = 4000
TOP_K_DEFAULT = 8
PER_CHANNEL = 20          # 每路召回条数
SOURCE_MAX_CHARS = 1500   # 每条资料截断
RRF_K = 60

# 问答检索：问题句不是短语（"猫咪喜欢什么"不会原文出现在文档里），
# 所以走「分词打分」而非 FTS 短语匹配 —— CJK 滑动二元 + 拉丁词，
# 按命中 term 数排序、同分偏好更聚焦的短单元。搜索页仍保持短语行为。
_CJK_RUN = re.compile(r"[\u4e00-\u9fff]+")
_LATIN_WORD = re.compile(r"[A-Za-z0-9_]{2,}")
_STOP_TERMS = {
    "什么", "怎么", "哪些", "为何", "是否", "如何", "这个", "那个", "一下",
    "为什么", "怎么样", "是不是", "有没有", "the", "and", "for", "what",
    "how", "why", "this", "that",
}


def extract_terms(question: str) -> list[str]:
    """问题 → 检索词：CJK 连续段切二元（单字保留），拉丁取词，过滤停用。"""
    terms: set[str] = set()
    for m in _CJK_RUN.finditer(question):
        run = m.group()
        if len(run) == 1:
            terms.add(run)
        else:
            for i in range(len(run) - 1):
                terms.add(run[i : i + 2])
    terms.update(_LATIN_WORD.findall(question))
    return sorted(t for t in terms if t not in _STOP_TERMS)


def term_search(store, terms: list[str], limit: int = PER_CHANNEL):
    """按命中 term 数打分排序；返回 (命中总数, 截断后的行列表)。"""
    if not terms:
        return 0, []
    rows = store.conn.execute(
        """
        SELECT unit_id, level, relpath, anchor_path, heading, content
        FROM units
        WHERE content IS NOT NULL AND content != '' AND level != 'doc'
        """
    ).fetchall()
    scored = []
    for r in rows:
        content = r["content"]
        score = sum(1 for t in terms if t in content)
        if score > 0:
            scored.append((score, len(content), r))
    # 同分偏好更短（更聚焦）的单元
    scored.sort(key=lambda x: (-x[0], x[1]))
    return len(scored), [r for _, _, r in scored[:limit]]


class InvalidQuestion(ValueError):
    """空问题 / 超长问题（→ HTTP 400）。"""


def rrf_fuse(rank_lists: list[list[str]]) -> list[str]:
    """Reciprocal Rank Fusion：score = Σ 1/(k + rank)，rank 从 1 起。"""
    scores: dict[str, float] = {}
    for ranked in rank_lists:
        for i, unit_id in enumerate(ranked):
            scores[unit_id] = scores.get(unit_id, 0.0) + 1.0 / (RRF_K + i + 1)
    return sorted(scores, key=lambda k: -scores[k])


def hybrid_retrieve(
    store, question: str, top_k: int = TOP_K_DEFAULT, semantic=None
) -> tuple[list[dict], dict]:
    """返回 (sources, retrieval_stats)。semantic = SemanticIndex | None。

    通道 1 = term 打分（分词命中数），通道 2 = 语义向量；RRF 融合。
    """
    terms = extract_terms(question)
    kw_total, kw_rows = term_search(store, terms, limit=PER_CHANNEL)
    kw_ranked = [r["unit_id"] for r in kw_rows]
    rows_by_id = {r["unit_id"]: r for r in kw_rows}

    sem_ranked: list[str] = []
    sem_degraded = None
    if semantic is not None and getattr(semantic, "configured", False):
        try:
            sem = semantic.search(question, limit=PER_CHANNEL)
            if sem.get("degraded") is None:
                sem_ranked = [r["unit_id"] for r in sem["results"]]
            else:
                sem_degraded = sem["degraded"]
        except Exception:  # noqa: BLE001 — 语义通道失败不影响问答
            sem_degraded = "semantic_unavailable"

    fused_ids = rrf_fuse([kw_ranked, sem_ranked] if sem_ranked else [kw_ranked])
    fused_ids = fused_ids[:top_k]

    sources: list[dict] = []
    for n, unit_id in enumerate(fused_ids, start=1):
        row = rows_by_id.get(unit_id)
        if row is None:
            # 语义通道独有命中 → 补查
            row = store.conn.execute(
                "SELECT unit_id, level, relpath, anchor_path, heading, content"
                " FROM units WHERE unit_id=?",
                (unit_id,),
            ).fetchone()
        if row is None:
            continue
        content = (row["content"] or "").strip()
        if len(content) > SOURCE_MAX_CHARS:
            content = content[:SOURCE_MAX_CHARS] + "…"
        sources.append({
            "n": n,
            "unit_id": row["unit_id"],
            "level": row["level"],
            "relpath": row["relpath"],
            "anchor_path": row["anchor_path"],
            "heading": row["heading"],
            "snippet": content,
        })

    stats = {
        "terms": terms,
        "keyword_hits": kw_total,
        "semantic_hits": len(sem_ranked),
        "fused": len(sources),
    }
    if sem_degraded:
        stats["semantic_degraded"] = sem_degraded
    return sources, stats


def build_prompt(question: str, sources: list[dict]) -> tuple[str, str]:
    """(system, user)。资料带 [n] 头 + relpath#anchor，模型必须据此标注引用。"""
    system = (
        "你是知识库问答助手。只能依据提供的参考资料回答，"
        "在句中用 [n] 形式标注引用编号；资料不足以回答时明确说明不知道，"
        "不要编造。回答使用简洁中文。"
    )
    blocks = []
    for s in sources:
        anchor = s["anchor_path"] or "(根)"
        blocks.append(
            f"[{s['n']}] {s['relpath']}#{anchor} [{s['level']}]\n{s['snippet']}"
        )
    user = (
        "参考资料：\n\n" + "\n\n".join(blocks) + f"\n\n问题：{question}"
    )
    return system, user


def answer_question(
    store,
    question: str,
    llm=None,
    semantic=None,
    top_k: int = TOP_K_DEFAULT,
) -> dict:
    question = (question or "").strip()
    if not question:
        raise InvalidQuestion("问题为空")
    if len(question) > MAX_QUESTION_CHARS:
        raise InvalidQuestion(f"问题超过 {MAX_QUESTION_CHARS} 字")

    t0 = time.monotonic()
    sources, retrieval = hybrid_retrieve(store, question, top_k=top_k, semantic=semantic)
    retrieve_ms = int((time.monotonic() - t0) * 1000)

    if not sources:
        return {
            "status": "retrieval_only",
            "message": "未找到相关片段",
            "sources": [],
            "retrieval": retrieval,
            "timings_ms": {"retrieve": retrieve_ms},
        }

    if llm is None or not getattr(llm, "configured", False):
        return {
            "status": "llm_not_configured",
            "message": "未配置 LLM，仅展示相关片段（设置 ANTHROPIC_API_KEY 并启用 [llm] provider=anthropic 后可得完整回答）",
            "sources": sources,
            "retrieval": retrieval,
            "timings_ms": {"retrieve": retrieve_ms},
        }

    system, user = build_prompt(question, sources)
    t1 = time.monotonic()
    resp = llm.generate(
        LLMRequest(system=system, user=user, max_tokens=16000, purpose="ask")
    )
    llm_ms = int((time.monotonic() - t1) * 1000)

    return {
        "status": "ok",
        "answer": resp.text,
        "sources": sources,
        "retrieval": retrieval,
        "model": resp.model,
        "tokens_in": resp.tokens_in,
        "tokens_out": resp.tokens_out,
        "timings_ms": {"retrieve": retrieve_ms, "llm": llm_ms},
    }
