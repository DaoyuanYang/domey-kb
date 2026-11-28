"""读侧检索：关键词（FTS5 trigram + LIKE 双路）与语义（M7 接入）的门面。

中文口径（本机实测，见 INTERACTION.md §6）：
- len(q) >= 3 且 FTS5 可用 → units_fts MATCH（短语引用防语法注入）+ bm25 + snippet
- len(q) < 3  → LIKE 兜底（转义 %_），mode_used="keyword_like"，属正常路径
- FTS5 不可用 → 全量 LIKE + degraded="fts_unavailable"
"""

from __future__ import annotations

import re
import sqlite3

from kb.models import UnitLevel
from kb.store import Store

MAX_LIMIT = 50
DEFAULT_LIMIT = 20


class InvalidQuery(ValueError):
    """空查询或非法参数（→ HTTP 400）。"""


def _escape_like(q: str) -> str:
    return q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _fts_phrase(q: str) -> str:
    """FTS5 短语字面量：双引号包裹，内部引号翻倍 —— 用户输入永不进语法层。"""
    return '"' + q.replace('"', '""') + '"'


def _like_snippet(text: str | None, q: str, width: int = 60) -> str:
    """LIKE 路径手工高亮：命中位置前后截断，唯一允许的标记是 <mark>。"""
    if not text:
        return ""
    idx = text.lower().find(q.lower())
    if idx < 0:
        return text[: width * 2] + ("…" if len(text) > width * 2 else "")
    start = max(0, idx - width)
    end = min(len(text), idx + len(q) + width)
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(text) else ""
    return (
        prefix
        + text[start:idx]
        + "<mark>"
        + text[idx : idx + len(q)]
        + "</mark>"
        + text[idx + len(q) : end]
        + suffix
    )


class SearchEngine:
    def __init__(self, store: Store):
        self.store = store

    # ------------------------------------------------------------ 能力探测

    def fts_available(self) -> bool:
        try:
            self.store.conn.execute(
                'SELECT count(*) FROM units_fts WHERE units_fts MATCH \'"probe"\''
            ).fetchone()
            return True
        except sqlite3.Error:
            return False

    def capabilities(self) -> dict:
        ok = self.fts_available()
        return {"fts5": ok, "fts_tokenizer": "trigram" if ok else None}

    # ------------------------------------------------------------ 关键词

    def keyword_search(
        self,
        q: str,
        level: str | None = None,
        limit: int = DEFAULT_LIMIT,
        offset: int = 0,
    ) -> dict:
        q = (q or "").strip()
        if not q:
            raise InvalidQuery("q 为空")
        limit = max(1, min(int(limit), MAX_LIMIT))
        offset = max(0, int(offset))
        level_clause = ""
        level_params: tuple = ()
        if level:
            try:
                UnitLevel(level)
            except ValueError:
                raise InvalidQuery(f"非法 level: {level}")
            level_clause = " AND u.level = ?"
            level_params = (level,)

        if len(q) >= 3 and self.fts_available():
            return self._fts_search(q, level_clause, level_params, limit, offset)
        return self._like_search(q, level_clause, level_params, limit, offset)

    def _fts_search(self, q, level_clause, level_params, limit, offset) -> dict:
        conn = self.store.conn
        match = _fts_phrase(q)
        where = f"WHERE f.units_fts MATCH ?{level_clause}"
        params: tuple = (match, *level_params)
        try:
            total = conn.execute(
                f"SELECT count(*) FROM units_fts f JOIN units u ON u.rowid = f.rowid {where}",
                params,
            ).fetchone()[0]
            rows = conn.execute(
                f"""
                SELECT u.unit_id, u.level, u.relpath, u.anchor_path, u.heading,
                       bm25(units_fts) AS rank,
                       snippet(units_fts, 2, '<mark>', '</mark>', '…', 14) AS snip
                FROM units_fts f JOIN units u ON u.rowid = f.rowid
                {where}
                ORDER BY rank
                LIMIT ? OFFSET ?
                """,
                (*params, limit, offset),
            ).fetchall()
        except sqlite3.Error:
            # MATCH 语法极端 case → 透明降级 LIKE（不设 degraded：结果仍正确）
            return self._like_search(q, level_clause, level_params, limit, offset)
        results = [
            {
                "unit_id": r["unit_id"],
                "level": r["level"],
                "relpath": r["relpath"],
                "anchor_path": r["anchor_path"],
                "heading": r["heading"],
                "snippet": r["snip"] or "",
                "score": round(-r["rank"], 4),  # bm25 越小越相关 → 取负成"越高越好"
            }
            for r in rows
        ]
        return {
            "mode_used": "keyword",
            "degraded": None,
            "results": results,
            "total_estimate": total,
        }

    def _like_search(
        self, q, level_clause, level_params, limit, offset, degraded=None
    ) -> dict:
        conn = self.store.conn
        pattern = f"%{_escape_like(q)}%"
        where = (
            f"WHERE (u.content LIKE ? ESCAPE '\\' OR u.heading LIKE ? ESCAPE '\\'"
            f" OR u.relpath LIKE ? ESCAPE '\\'){level_clause}"
        )
        params: tuple = (pattern, pattern, pattern, *level_params)
        total = conn.execute(
            f"SELECT count(*) FROM units u {where}", params
        ).fetchone()[0]
        rows = conn.execute(
            f"""
            SELECT u.unit_id, u.level, u.relpath, u.anchor_path, u.heading, u.content
            FROM units u {where}
            ORDER BY u.relpath,
                     CASE u.level WHEN 'doc' THEN 0 WHEN 'section' THEN 1 ELSE 2 END,
                     u.ordinal
            LIMIT ? OFFSET ?
            """,
            (*params, limit, offset),
        ).fetchall()
        results = [
            {
                "unit_id": r["unit_id"],
                "level": r["level"],
                "relpath": r["relpath"],
                "anchor_path": r["anchor_path"],
                "heading": r["heading"],
                "snippet": _like_snippet(r["content"] or r["heading"], q),
                "score": 0.0,
            }
            for r in rows
        ]
        # len(q)<3 走 LIKE 是设计内的正常路径（mode_used 区分），不算 degraded
        mode_used = "keyword_like"
        if degraded == "fts_unavailable":
            mode_used = "keyword_like"
        return {
            "mode_used": mode_used,
            "degraded": degraded,
            "results": results,
            "total_estimate": total,
        }

    # ------------------------------------------------------------ 统一门面

    def search(
        self,
        q: str,
        mode: str = "keyword",
        level: str | None = None,
        limit: int = DEFAULT_LIMIT,
        offset: int = 0,
        semantic=None,  # step 7 注入: SemanticIndex | None
    ) -> dict:
        if mode not in ("keyword", "semantic"):
            raise InvalidQuery(f"非法 mode: {mode}")
        if mode == "semantic":
            if semantic is None or not semantic.configured:
                # 语义未配置 → 回退关键词，degraded 明示
                out = self.keyword_search(q, level, limit, offset)
                out["mode_requested"] = "semantic"
                out["degraded"] = "semantic_unconfigured"
                return out
            out = semantic.search(q, level=level, limit=limit, offset=offset,
                                  keyword_fallback=self.keyword_search)
            out["mode_requested"] = "semantic"
            return out
        out = self.keyword_search(q, level, limit, offset)
        out["mode_requested"] = "keyword"
        # FTS5 整体不可用（探测失败）时标记降级
        if out["mode_used"] == "keyword_like" and len((q or "").strip()) >= 3:
            if not self.fts_available():
                out["degraded"] = "fts_unavailable"
        return out
