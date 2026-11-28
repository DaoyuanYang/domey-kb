"""问答：混合检索、引用 prompt、降级分支、HTTP 全状态码。"""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from kb.ask import InvalidQuestion, answer_question, build_prompt, hybrid_retrieve, rrf_fuse
from kb.config import KBConfig
from kb.llm.base import LLMRequest, LLMResponse
from kb.llm.errors import LLMUnavailable
from kb.llm.embeddings import SemanticIndex
from kb.pipeline import Pipeline
from kb.server import KBServer
from kb.store import Store
from conftest import write_files


class FakeLLM:
    name = "fake"
    configured = True

    def __init__(self):
        self.requests: list[LLMRequest] = []

    def generate(self, req: LLMRequest) -> LLMResponse:
        self.requests.append(req)
        return LLMResponse(
            text="猫咪很可爱 [1]，文档也提到 [2]。",
            model="fake-model", tokens_in=100, tokens_out=20,
        )


class BrokenLLM:
    name = "broken"
    configured = True

    def generate(self, req):
        raise LLMUnavailable("模拟故障")


class FakeEmbedding:
    name = "fake"
    model = "fake-1"
    configured = True

    def embed(self, texts):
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
        "pet.md": "# 宠物\n\n猫咪很可爱，喜欢晒太阳。\n",
        "dog.md": "# 狗狗\n\n小狗在草地上跑。\n",
        "misc.md": "# 杂项\n\n无关的第三篇文档。\n",
    })
    Pipeline(root, KBConfig(), store).run(trigger="manual")
    return store


def make_server(root: Path, llm=None, embedding=None):
    ks = KBServer(root, port=0, llm=llm, embedding=embedding)
    ks.ensure_ready()
    httpd = ks.build()
    threading.Thread(
        target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    ).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    return httpd, base


def post(base: str, path: str, obj: dict, headers: dict | None = None):
    data = json.dumps(obj).encode("utf-8")
    req = urllib.request.Request(
        base + path, data=data, method="POST",
        headers={"Content-Type": "application/json", **(headers or {})},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8")
        try:
            return e.code, json.loads(body)
        except json.JSONDecodeError:
            return e.code, {"raw": body}


# ---------------------------------------------------------------- 单元层

def test_rrf_fuse_ranks_and_dedupes():
    fused = rrf_fuse([["a", "b", "c"], ["b", "d"]])
    assert fused[0] == "b"  # 两路都命中 → 第一
    assert len(fused) == len(set(fused))


def test_answer_ok_with_citations(tmp_path):
    store = setup_kb(tmp_path)
    fake = FakeLLM()
    out = answer_question(store, "猫咪喜欢什么", llm=fake)
    assert out["status"] == "ok"
    assert "[1]" in out["answer"]
    assert out["sources"] and out["sources"][0]["n"] == 1
    assert out["model"] == "fake-model"
    assert out["tokens_in"] == 100

    # prompt 结构：system 约束引用，user 含 [n] 头与 relpath#anchor
    req = fake.requests[0]
    assert "[n]" in req.system or "[n]" in req.system.replace("［", "[")
    assert "参考资料" in req.user
    assert "pet.md#" in req.user or "misc.md#" in req.user
    assert "问题：" in req.user
    store.close()


def test_not_configured_returns_sources(tmp_path):
    store = setup_kb(tmp_path)
    out = answer_question(store, "猫咪喜欢什么", llm=None)
    assert out["status"] == "llm_not_configured"
    assert out["sources"]  # 降级仍给检索结果
    assert out["answer"] if "answer" in out else True
    store.close()


def test_retrieval_only_when_no_hits(tmp_path):
    store = setup_kb(tmp_path)
    out = answer_question(store, "量子引力子规范化重整xyz123", llm=FakeLLM())
    assert out["status"] == "retrieval_only"
    assert out["sources"] == []
    store.close()


def test_invalid_question(tmp_path):
    store = setup_kb(tmp_path)
    with pytest.raises(InvalidQuestion):
        answer_question(store, "   ")
    with pytest.raises(InvalidQuestion):
        answer_question(store, "长" * 4001)
    store.close()


def test_hybrid_uses_semantic_channel(tmp_path):
    store = setup_kb(tmp_path)
    sem = SemanticIndex(store, FakeEmbedding())
    sem.ensure()
    # 语义通道：查询「猫」在关键词路也能命中，验证两路融合不炸
    sources, stats = hybrid_retrieve(store, "猫", top_k=5, semantic=sem)
    assert stats["keyword_hits"] >= 1
    assert stats["semantic_hits"] >= 1
    assert sources
    store.close()


def test_prompt_source_truncation(tmp_path):
    store = setup_kb(tmp_path)
    # 制造超长单元
    write_files(tmp_path, {"big.md": "# Big\n\n" + "内容" * 3000 + "\n"})
    Pipeline(tmp_path, KBConfig(), store).run(trigger="manual")
    sources, _ = hybrid_retrieve(store, "内容", top_k=8)
    assert all(len(s["snippet"]) <= 1501 for s in sources)
    store.close()


# ---------------------------------------------------------------- HTTP 层

def test_ask_http_ok(tmp_path):
    store = setup_kb(tmp_path)
    store.close()
    httpd, base = make_server(tmp_path, llm=FakeLLM())
    try:
        status, data = post(base, "/api/ask", {"question": "猫咪喜欢什么"})
        assert status == 200
        assert data["status"] == "ok"
        assert data["sources"]
        assert data["timings_ms"]["retrieve"] >= 0
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_ask_http_not_configured(tmp_path):
    store = setup_kb(tmp_path)
    store.close()
    httpd, base = make_server(tmp_path, llm=None)
    try:
        status, data = post(base, "/api/ask", {"question": "猫咪喜欢什么"})
        assert status == 200  # 降级不是错误
        assert data["status"] == "llm_not_configured"
        assert data["sources"]
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_ask_http_llm_failure_502(tmp_path):
    store = setup_kb(tmp_path)
    store.close()
    httpd, base = make_server(tmp_path, llm=BrokenLLM())
    try:
        status, data = post(base, "/api/ask", {"question": "猫咪喜欢什么"})
        assert status == 502
        assert data["error"]["code"] == "llm_unavailable"
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_ask_http_empty_400(tmp_path):
    store = setup_kb(tmp_path)
    store.close()
    httpd, base = make_server(tmp_path, llm=FakeLLM())
    try:
        status, data = post(base, "/api/ask", {"question": ""})
        assert status == 400
        assert data["error"]["code"] == "invalid_question"
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_ask_http_rejects_foreign_origin(tmp_path):
    store = setup_kb(tmp_path)
    store.close()
    httpd, base = make_server(tmp_path, llm=FakeLLM())
    try:
        status, data = post(
            base, "/api/ask", {"question": "猫"},
            headers={"Origin": "http://evil.example"},
        )
        assert status == 403
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_status_reports_llm_capability(tmp_path):
    store = setup_kb(tmp_path)
    store.close()
    httpd, base = make_server(tmp_path, llm=FakeLLM())
    try:
        with urllib.request.urlopen(base + "/api/status", timeout=5) as resp:
            data = json.loads(resp.read().decode())
        assert data["capabilities"]["llm_configured"] is True
        assert data["capabilities"]["llm_provider"] == "fake"
    finally:
        httpd.shutdown()
        httpd.server_close()
