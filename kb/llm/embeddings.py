"""语义搜索：EmbeddingProvider 协议 + OpenAI 兼容实现 + 向量索引。

- 向量存 products 表 kind='embed'（payload = base64(float32)，struct+base64 均 stdlib）
- derived_hash 按 DESIGN §7 口径：上游 = 单元 content_hash → 内容变即失效
- 纯 Python 余弦相似度（个人库规模足够；>5 万单元再考虑向量化加速）
"""

from __future__ import annotations

import base64
import json
import math
import os
import struct
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from kb.llm.base import derived_hash
from kb.store import Store, now_iso

EMBED_PROMPT_VERSION = "embed-v1"  # 语义口径版本：改切分/截断策略时 bump → 全量重嵌
MAX_EMBED_CHARS = 4000


class EmbeddingError(RuntimeError):
    """embedding 服务不可用（网络/HTTP 错误）。"""


# ------------------------------------------------------------ 协议与实现

@runtime_checkable
class EmbeddingProvider(Protocol):
    name: str
    model: str

    def embed(self, texts: list[str]) -> list[list[float]]: ...


@dataclass
class OpenAICompatEmbedding:
    """POST {base_url}/embeddings —— 兼容 Ollama / LM Studio / Voyage / OpenAI。"""

    base_url: str
    model: str
    api_key: str | None = None
    name: str = "openai_compat"
    timeout_s: float = 30.0

    @property
    def configured(self) -> bool:
        return bool(self.base_url and self.model)

    def embed(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        url = self.base_url.rstrip("/") + "/embeddings"
        body = json.dumps(
            {"input": [t[:MAX_EMBED_CHARS] for t in texts], "model": self.model}
        ).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, OSError, json.JSONDecodeError, TimeoutError) as e:
            raise EmbeddingError(f"embedding 请求失败: {e}") from e
        items = data.get("data")
        if not isinstance(items, list):
            raise EmbeddingError("embedding 响应缺少 data 字段")
        # 按 index 排序保险
        items = sorted(items, key=lambda x: x.get("index", 0))
        vectors = [item.get("embedding") for item in items]
        if any(not isinstance(v, list) for v in vectors):
            raise EmbeddingError("embedding 响应格式异常")
        return vectors


def make_embedding_provider(cfg) -> OpenAICompatEmbedding | None:
    """从 KBConfig 构造 provider；未配置返回 None。key 只从环境变量读。"""
    if cfg.embedding_provider != "openai_compat":
        return None
    if not cfg.embedding_base_url or not cfg.embedding_model:
        return None
    return OpenAICompatEmbedding(
        base_url=cfg.embedding_base_url,
        model=cfg.embedding_model,
        api_key=os.environ.get("EMBEDDING_API_KEY") or None,
    )


# ------------------------------------------------------------ 向量编解码

def encode_vec(vec: list[float]) -> str:
    return base64.b64encode(struct.pack(f"<{len(vec)}f", *vec)).decode("ascii")


def decode_vec(payload: str) -> list[float]:
    raw = base64.b64decode(payload.encode("ascii"))
    n = len(raw) // 4
    return list(struct.unpack(f"<{n}f", raw))


def cosine(a: list[float], b: list[float]) -> float:
    if len(a) != len(b) or not a:
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


# ------------------------------------------------------------ 语义索引

class SemanticIndex:
    """products 表 kind='embed' 的读写门面。每请求构造（持有 store 引用）。"""

    def __init__(self, store: Store, provider: EmbeddingProvider):
        self.store = store
        self.provider = provider

    @property
    def configured(self) -> bool:
        return bool(getattr(self.provider, "configured", True))

    def _expected_hash(self, content_hash: str) -> str:
        return derived_hash(
            kind="embed",
            prompt_version=EMBED_PROMPT_VERSION,
            model=self.provider.model,
            params={},
            upstream_hashes=[content_hash],
        )

    # ---- 回填/增量补齐 ----

    def ensure(self, batch_size: int = 64) -> dict:
        """把缺失或内容已变的单元向量化写入 products。返回统计。"""
        rows = self.store.conn.execute(
            """
            SELECT u.unit_id, u.content, u.content_hash
            FROM units u
            WHERE u.content IS NOT NULL AND u.content != ''
            """
        ).fetchall()
        existing = {
            r["target"]: r["derived_hash"]
            for r in self.store.conn.execute(
                "SELECT target, derived_hash FROM products WHERE kind='embed'"
            ).fetchall()
        }
        missing = [
            r for r in rows
            if existing.get(r["unit_id"]) != self._expected_hash(r["content_hash"])
        ]
        embedded = 0
        for i in range(0, len(missing), batch_size):
            batch = missing[i : i + batch_size]
            vectors = self.provider.embed([r["content"] for r in batch])
            if len(vectors) != len(batch):
                raise EmbeddingError("embedding 返回数量与输入不符")
            ts = now_iso()
            self.store.conn.execute("BEGIN IMMEDIATE")
            try:
                for r, vec in zip(batch, vectors):
                    self.store.conn.execute(
                        """
                        INSERT INTO products (derived_id, kind, target, derived_hash,
                            payload, provider, model, prompt_version, created_at)
                        VALUES (?,?,?,?,?,?,?,?,?)
                        ON CONFLICT(derived_id) DO UPDATE SET
                            derived_hash=excluded.derived_hash,
                            payload=excluded.payload,
                            model=excluded.model,
                            created_at=excluded.created_at
                        """,
                        (
                            f"embed:unit:{r['unit_id']}",
                            "embed",
                            r["unit_id"],
                            self._expected_hash(r["content_hash"]),
                            encode_vec(vec),
                            self.provider.name,
                            self.provider.model,
                            EMBED_PROMPT_VERSION,
                            ts,
                        ),
                    )
                self.store.conn.execute("COMMIT")
            except BaseException:
                self.store.conn.execute("ROLLBACK")
                raise
            embedded += len(batch)
        return {
            "embedded": embedded,
            "total_units": len(rows),
            "up_to_date": len(rows) - embedded,
        }

    def vector_count(self) -> int:
        return self.store.conn.execute(
            "SELECT COUNT(*) FROM products WHERE kind='embed'"
        ).fetchone()[0]

    # ---- 检索 ----

    def search(
        self,
        q: str,
        level: str | None = None,
        limit: int = 20,
        offset: int = 0,
        keyword_fallback=None,
    ) -> dict:
        if not self.configured:
            raise EmbeddingError("embedding 未配置")
        count = self.vector_count()
        if count == 0:
            return {
                "mode_used": "semantic",
                "degraded": "semantic_empty",
                "results": [],
                "total_estimate": 0,
            }
        try:
            qv = self.provider.embed([q])[0]
        except EmbeddingError:
            # 服务不可用 → 透明回退关键词
            if keyword_fallback is not None:
                out = keyword_fallback(q, level=level, limit=limit, offset=offset)
                out["degraded"] = "semantic_unavailable"
                return out
            raise

        rows = self.store.conn.execute(
            """
            SELECT p.payload, u.unit_id, u.level, u.relpath, u.anchor_path,
                   u.heading, u.content
            FROM products p JOIN units u ON u.unit_id = p.target
            WHERE p.kind = 'embed'
            """
        ).fetchall()
        scored = []
        for r in rows:
            if level and r["level"] != level:
                continue
            try:
                vec = decode_vec(r["payload"])
            except (ValueError, struct.error):
                continue
            scored.append((cosine(qv, vec), r))
        scored.sort(key=lambda x: -x[0])
        total = len(scored)
        page = scored[offset : offset + limit]
        results = []
        for score, r in page:
            content = r["content"] or ""
            idx = content.lower().find(q.lower())
            if idx >= 0:
                start = max(0, idx - 40)
                snippet = (
                    ("…" if start > 0 else "")
                    + content[start : idx + len(q) + 60]
                    + ("…" if idx + len(q) + 60 < len(content) else "")
                )
            else:
                snippet = content[:120] + ("…" if len(content) > 120 else "")
            results.append({
                "unit_id": r["unit_id"],
                "level": r["level"],
                "relpath": r["relpath"],
                "anchor_path": r["anchor_path"],
                "heading": r["heading"],
                "snippet": snippet,
                "score": round(score, 4),
            })
        return {
            "mode_used": "semantic",
            "degraded": None,
            "results": results,
            "total_estimate": total,
        }
