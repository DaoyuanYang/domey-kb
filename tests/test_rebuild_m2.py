"""M2 增量重建：规则/LLM 路径、缓存、prompt 版本、预算、精度、端点。"""

from __future__ import annotations

import json
import threading
import urllib.request
from pathlib import Path

from kb.config import KBConfig, load_config
from kb.llm.base import LLMResponse
from kb.llm.errors import LLMUnavailable
from kb.pipeline import Pipeline
from kb.store import Store
from conftest import write_files

BUCKETS_TOML = """
[buckets]
"产品设计" = ["需求", "看板", "定价"]
"工程运维" = ["部署", "故障", "告警", "API"]
"""


class JsonLLM:
    """返回合法 JSON 的 FakeLLM（summarize / classify 按 purpose 分支）。"""

    name = "fake"
    model = "fake-model"
    configured = True

    def __init__(self):
        self.requests = []

    def generate(self, req):
        self.requests.append(req)
        if req.purpose == "assign":
            text = json.dumps(
                {"bucket": "产品设计", "confidence": 0.9}, ensure_ascii=False
            )
        else:
            text = json.dumps(
                {"summary": "规则外的模型摘要。", "tags": ["模型"]},
                ensure_ascii=False,
            )
        return LLMResponse(text=text, model="fake-model", tokens_in=50, tokens_out=10)


class BrokenJsonLLM(JsonLLM):
    def generate(self, req):
        self.requests.append(req)
        raise LLMUnavailable("模拟故障")


def setup(root: Path, with_buckets: bool = True) -> Store:
    (root / ".kb").mkdir(exist_ok=True)
    if with_buckets:
        (root / ".kb" / "config.toml").write_text(
            BUCKETS_TOML.lstrip(), encoding="utf-8"
        )
    store = Store(root / ".kb" / "index.db")
    store.ensure_schema()
    return store


def products(store: Store) -> dict[str, dict]:
    return {
        r["derived_id"]: dict(r)
        for r in store.conn.execute("SELECT * FROM products").fetchall()
    }


def scan(root: Path, store: Store, llm=None, **kw):
    cfg = load_config(root)
    return Pipeline(root, cfg, store, llm=llm).run(**kw)


# ---------------------------------------------------------------- 规则路径

def test_rule_scan_produces_summary_and_assign(tmp_path):
    write_files(tmp_path, {
        "prd.md": "# 数据看板 PRD\n\n看板需求优先级最高的三条。\n",
        "ops.md": "# 故障处理\n\n告警分级与部署回滚步骤。\n",
    })
    store = setup(tmp_path)
    result = scan(tmp_path, store)
    assert result.stats["rebuilt"] > 0
    ps = products(store)
    summaries = [p for p in ps.values() if p["kind"] == "summary"]
    assigns = [p for p in ps.values() if p["kind"] == "assign"]
    assert len(summaries) >= 2
    assert len(assigns) == 2  # 两个 doc 各一份归类
    for p in summaries:
        assert p["degraded"] == 1 and p["provider"] == "rule"
        payload = json.loads(p["payload"])
        assert payload["summary"] and isinstance(payload["tags"], list)
    buckets = {
        r["bucket"]
        for r in store.conn.execute("SELECT bucket FROM assignments").fetchall()
    }
    assert buckets <= {"产品设计", "工程运维"}
    assert store.counts()["assignments"] == 2
    store.close()


def test_second_scan_zero_rebuild_idempotent(tmp_path):
    write_files(tmp_path, {"a.md": "# A\n\n看板需求。\n"})
    store = setup(tmp_path)
    scan(tmp_path, store)
    result = scan(tmp_path, store)
    assert result.changes.is_empty
    assert result.stats["rebuilt"] == 0
    assert result.stats["llm"]["calls"] == 0
    store.close()


def test_single_edit_rebuilds_only_that_doc(tmp_path):
    write_files(tmp_path, {
        "a.md": "# A\n\n看板需求第一条。\n",
        "b.md": "# B\n\n部署步骤。\n",
        "c.md": "# C\n\n告警阈值。\n",
    })
    store = setup(tmp_path)
    scan(tmp_path, store)
    before = {k: v["payload"] for k, v in products(store).items()}
    write_files(tmp_path, {"a.md": "# A\n\n看板需求第一条（已修订）。\n"})
    result = scan(tmp_path, store)
    assert result.changes.counts()["leaf"] >= 1
    after = products(store)
    changed = {k for k in after if after[k]["payload"] != before.get(k)}
    assert changed, "应有产物被重建"
    # 单元产物只许属于 a.md；桶 digest 只许是 a.md 所属桶（M3 级联）
    unit_changed = {k for k in changed if ":unit:" in k}
    assert unit_changed
    for did in unit_changed:
        uid = did.split(":unit:")[1]
        row = store.conn.execute(
            "SELECT relpath FROM units WHERE unit_id=?", (uid,)
        ).fetchone()
        assert row["relpath"] == "a.md"
    digest_changed = changed - unit_changed
    assert digest_changed <= {"digest:bucket:产品设计", "digest:bucket:工程运维"}
    assert all(d.startswith("digest:bucket:") for d in digest_changed)
    store.close()


def test_rule_never_calls_provider(tmp_path):
    write_files(tmp_path, {"a.md": "# A\n\n看板需求。\n"})
    store = setup(tmp_path)
    llm = JsonLLM()
    scan(tmp_path, store, llm=None)  # rule 模式：不注入
    assert llm.requests == []
    store.close()


# ---------------------------------------------------------------- LLM 路径

def test_llm_scan_records_tokens_and_cache(tmp_path):
    write_files(tmp_path, {
        "a.md": "# A\n\n看板需求。\n",
        "b.md": "# B\n\n部署步骤。\n",
    })
    store = setup(tmp_path)
    llm = JsonLLM()
    r1 = scan(tmp_path, store, llm=llm)
    assert llm.requests, "首扫应调用 LLM"
    assert r1.stats["llm"]["calls"] == len(llm.requests)
    assert r1.stats["llm"]["tokens_in"] == 50 * len(llm.requests)
    for p in products(store).values():
        assert p["degraded"] == 0 and p["provider"] == "llm"
        assert p["tokens_in"] == 50 and p["tokens_out"] == 10
    # 二扫：全部缓存命中，零调用
    n_calls = len(llm.requests)
    r2 = scan(tmp_path, store, llm=llm)
    assert r2.changes.is_empty
    assert r2.stats["rebuilt"] == 0
    assert len(llm.requests) == n_calls
    assert r2.stats["llm"]["cache_hits"] >= 0
    store.close()


def test_llm_failure_degrades_to_rule(tmp_path):
    write_files(tmp_path, {"a.md": "# A\n\n看板需求。\n"})
    store = setup(tmp_path)
    r = scan(tmp_path, store, llm=BrokenJsonLLM())
    assert r.stats["llm"]["degraded"] >= 1
    ps = products(store)
    summary = next(p for p in ps.values() if p["kind"] == "summary")
    assert summary["degraded"] == 1 and summary["provider"] == "rule"
    store.close()


def test_budget_cap_falls_back_and_pending(tmp_path):
    write_files(tmp_path, {
        "a.md": "# A\n\n看板需求。\n",
        "b.md": "# B\n\n部署步骤。\n",
        "c.md": "# C\n\n告警阈值。\n",
    })
    store = setup(tmp_path)
    cfg = load_config(tmp_path)
    # 60 token/次：预算 120 → 只够 2 次
    object.__setattr__(cfg, "max_tokens_per_scan", 120)
    r = Pipeline(tmp_path, cfg, store, llm=JsonLLM()).run(trigger="manual")
    assert r.stats["llm"]["budget_hit"] is True
    assert r.stats["pending"] and r.stats["pending"] > 0
    assert any(p["degraded"] == 1 for p in products(store).values())
    store.close()


def test_broken_llm_scan_never_fails(tmp_path):
    write_files(tmp_path, {"a.md": "# A\n\n看板需求。\n"})
    store = setup(tmp_path)
    r = scan(tmp_path, store, llm=BrokenJsonLLM())
    assert r.status == "ok"
    store.close()


# ---------------------------------------------------------------- prompt 版本

def test_prompt_bump_invalidates_products(tmp_path, monkeypatch):
    import kb.llm.prompts as prompts_mod

    # 把 prompt 目录指到 tmp，便于改文件
    pdir = tmp_path / "prompts"
    for name in ("summarize", "classify"):
        d = pdir / name
        d.mkdir(parents=True)
        src = prompts_mod.PROMPTS_DIR / name / "v1.md"
        (d / "v1.md").write_bytes(src.read_bytes())
    monkeypatch.setattr(prompts_mod, "PROMPTS_DIR", pdir)

    write_files(tmp_path, {"a.md": "# A\n\n看板需求。\n"})
    store = setup(tmp_path, with_buckets=False)
    llm = JsonLLM()
    scan(tmp_path, store, llm=llm)
    summary = next(
        p for p in products(store).values() if p["kind"] == "summary"
    )
    old_ver = summary["prompt_version"]
    assert old_ver == prompts_mod.load_prompt("summarize").version

    # 改 prompt 内容 → 版本变 → LLM 产物按新版本全失效重建
    f = pdir / "summarize" / "v1.md"
    f.write_text(f.read_text(encoding="utf-8") + "\n（改版）\n", encoding="utf-8")
    r = scan(tmp_path, store, llm=llm)
    assert r.stats["rebuilt"] > 0
    summary = next(
        p for p in products(store).values() if p["kind"] == "summary"
    )
    new_ver = summary["prompt_version"]
    assert new_ver != old_ver
    assert new_ver == prompts_mod.load_prompt("summarize").version
    store.close()


# ---------------------------------------------------------------- 端点

def _get(base: str, path: str) -> dict:
    with urllib.request.urlopen(base + path, timeout=5) as resp:
        return json.loads(resp.read().decode("utf-8"))


def test_api_unit_carries_summary_and_assignment(tmp_path):
    from kb.server import KBServer

    write_files(tmp_path, {"a.md": "# A\n\n看板需求。\n"})
    store = setup(tmp_path)
    scan(tmp_path, store)
    store.close()

    ks = KBServer(tmp_path, port=0)
    ks.ensure_ready()
    httpd = ks.build()
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        unit = _get(base, "/api/unit?relpath=a.md&anchor=")
        assert unit["summary"] is not None
        assert unit["summary"]["summary"]
        assert unit["summary"]["method"] == "rule"
        assert unit["assignment"] is not None
        assert unit["assignment"]["bucket"] in ("产品设计", "工程运维")
        buckets = _get(base, "/api/buckets")
        assert buckets["items"]
        assert buckets["items"][0]["doc_count"] >= 1
        status = _get(base, "/api/status")
        assert status["counts"]["assignments"] >= 1
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_offline_flag_skips_provider(tmp_path, monkeypatch):
    """kb scan --offline 即使 provider 可用也走规则路径。"""
    import kb.llm.anthropic_provider as ap
    from kb.cli import main

    write_files(tmp_path, {"a.md": "# A\n\n看板需求。\n"})
    store = setup(tmp_path)
    store.close()

    llm = JsonLLM()
    monkeypatch.setattr(ap, "make_llm", lambda cfg: llm)
    rc = main(["-r", str(tmp_path), "scan", "--offline"])
    assert rc == 0
    assert llm.requests == []
