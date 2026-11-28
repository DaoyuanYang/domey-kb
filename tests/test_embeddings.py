"""embeddings：编解码、ensure 增量/失效、语义检索、OpenAI 兼容 HTTP、降级。"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from kb.config import KBConfig, load_config
from kb.llm.embeddings import (
    EmbeddingError,
    OpenAICompatEmbedding,
    SemanticIndex,
    cosine,
    decode_vec,
    encode_vec,
    make_embedding_provider,
)
from kb.pipeline import Pipeline
from kb.search import SearchEngine
from kb.store import Store
from conftest import write_files


class FakeEmbedding:
    """确定性假向量：含「猫」→[1,0]，含「狗」→[0,1]，其余 [0.7,0.7]。"""

    name = "fake"
    model = "fake-1"
    configured = True

    def __init__(self):
        self.batches: list[list[str]] = []

    def embed(self, texts: list[str]) -> list[list[float]]:
        self.batches.append(list(texts))
        out = []
        for t in texts:
            if "猫" in t:
                out.append([1.0, 0.0])
            elif "狗" in t:
                out.append([0.0, 1.0])
            else:
                out.append([0.7, 0.7])
        return out


def setup_kb(root: Path) -> Store:
    (root / ".kb").mkdir(exist_ok=True)
    store = Store(root / ".kb" / "index.db")
    store.ensure_schema()
    write_files(root, {
        "pet.md": "# 宠物\n\n猫咪很可爱。\n",
        "dog.md": "# 狗狗\n\n小狗在跑。\n",
        "other.md": "# 其他\n\n无关内容。\n",
    })
    Pipeline(root, KBConfig(), store).run(trigger="manual")
    return store


class TestCodec:
    def test_roundtrip(self):
        vec = [0.5, -1.25, 3.75, 0.0]
        assert decode_vec(encode_vec(vec)) == pytest.approx(vec)

    def test_cosine_self_is_one(self):
        assert cosine([1.0, 2.0, 3.0], [1.0, 2.0, 3.0]) == pytest.approx(1.0)
        assert cosine([1.0, 0.0], [0.0, 1.0]) == pytest.approx(0.0)
        assert cosine([], [1.0]) == 0.0


class TestEnsure:
    def test_full_then_incremental(self, tmp_path):
        store = setup_kb(tmp_path)
        fake = FakeEmbedding()
        idx = SemanticIndex(store, fake)

        stats = idx.ensure()
        total = store.counts()["units"]
        assert stats["embedded"] == total
        assert idx.vector_count() == total

        # 再跑：全部已最新，零调用
        fake.batches.clear()
        stats2 = idx.ensure()
        assert stats2["embedded"] == 0
        assert fake.batches == []

        # 改 pet.md → 只有它的单元需要重嵌
        write_files(tmp_path, {"pet.md": "# 宠物\n\n猫咪很可爱，喵喵喵。\n"})
        Pipeline(tmp_path, KBConfig(), store).run(trigger="manual")
        stats3 = idx.ensure()
        changed_units = store.counts()["units"]  # 上界
        assert stats3["embedded"] >= 1
        assert stats3["embedded"] < changed_units  # 只嵌变更子集
        store.close()

    def test_batching(self, tmp_path):
        store = setup_kb(tmp_path)
        fake = FakeEmbedding()
        idx = SemanticIndex(store, fake)
        idx.ensure(batch_size=2)
        assert all(len(b) <= 2 for b in fake.batches)
        assert sum(len(b) for b in fake.batches) == store.counts()["units"]
        store.close()


class TestSemanticSearch:
    def test_ranks_by_vector(self, tmp_path):
        store = setup_kb(tmp_path)
        idx = SemanticIndex(store, FakeEmbedding())
        idx.ensure()
        out = idx.search("猫")
        assert out["mode_used"] == "semantic"
        assert out["degraded"] is None
        assert out["results"][0]["relpath"] == "pet.md"
        assert out["results"][0]["score"] == pytest.approx(1.0, abs=1e-3)
        store.close()

    def test_level_filter(self, tmp_path):
        store = setup_kb(tmp_path)
        idx = SemanticIndex(store, FakeEmbedding())
        idx.ensure()
        out = idx.search("猫", level="paragraph")
        assert all(r["level"] == "paragraph" for r in out["results"])
        store.close()

    def test_empty_index_degraded(self, tmp_path):
        store = setup_kb(tmp_path)
        idx = SemanticIndex(store, FakeEmbedding())  # configured 但没 ensure
        out = idx.search("猫")
        assert out["degraded"] == "semantic_empty"
        assert out["results"] == []
        store.close()

    def test_provider_failure_falls_back_keyword(self, tmp_path):
        store = setup_kb(tmp_path)
        # 先用可用 provider 完成回填
        SemanticIndex(store, FakeEmbedding()).ensure()

        class QueryFail(FakeEmbedding):
            """只在查询（单条且为「猫」）时失败，回填阶段不受影响。"""

            def embed(self, texts):
                if len(texts) == 1 and texts[0] == "猫":
                    raise EmbeddingError("boom")
                return super().embed(texts)

        out = SemanticIndex(store, QueryFail()).search(
            "猫", keyword_fallback=SearchEngine(store).keyword_search
        )
        assert out["degraded"] == "semantic_unavailable"
        assert out["results"]  # 关键词兜底仍有结果
        store.close()

    def test_facade_unconfigured(self, tmp_path):
        store = setup_kb(tmp_path)
        eng = SearchEngine(store)
        out = eng.search("猫", mode="semantic", semantic=None)
        assert out["mode_requested"] == "semantic"
        assert out["degraded"] == "semantic_unconfigured"
        assert out["results"]  # 回退关键词结果
        store.close()


class TestOpenAICompat:
    def test_http_roundtrip(self):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(length))
                assert body["model"] == "test-model"
                assert body["input"] == ["你好世界"]
                data = json.dumps({
                    "data": [{"index": 0, "embedding": [0.1, 0.2, 0.3]}]
                }).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        httpd = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        port = httpd.server_address[1]
        try:
            p = OpenAICompatEmbedding(
                base_url=f"http://127.0.0.1:{port}/v1", model="test-model"
            )
            vecs = p.embed(["你好世界"])
            assert vecs == [[0.1, 0.2, 0.3]]
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_http_error_raises(self):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                self.send_response(500)
                self.end_headers()

        httpd = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        port = httpd.server_address[1]
        try:
            p = OpenAICompatEmbedding(
                base_url=f"http://127.0.0.1:{port}/v1", model="m", timeout_s=2
            )
            with pytest.raises(EmbeddingError):
                p.embed(["x"])
        finally:
            httpd.shutdown()
            httpd.server_close()


class TestMakeProvider:
    def test_none_when_unconfigured(self):
        assert make_embedding_provider(KBConfig()) is None

    def test_from_config(self, monkeypatch):
        cfg = KBConfig(
            embedding_provider="openai_compat",
            embedding_base_url="http://localhost:11434/v1",
            embedding_model="nomic-embed-text",
        )
        monkeypatch.setenv("EMBEDDING_API_KEY", "sk-test")
        p = make_embedding_provider(cfg)
        assert p is not None
        assert p.model == "nomic-embed-text"
        assert p.api_key == "sk-test"
