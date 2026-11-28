"""M5 成本核算：stats.llm、cost_summary、报告成本行、stages_ms 持久化回归。"""

from __future__ import annotations

import json

from kb.config import load_config
from kb.llm.base import LLMResponse
from kb.pipeline import Pipeline, render
from kb.report import cost_summary
from kb.store import Store
from conftest import write_files

BUCKETS = """
[buckets]
"产品设计" = ["看板"]
"工程运维" = ["告警"]
"""


class JsonLLM:
    name = "fake"
    model = "fake-model"
    configured = True

    def __init__(self):
        self.requests = []

    def generate(self, req):
        self.requests.append(req)
        if req.purpose == "assign":
            hit = "告警" in req.user
            text = json.dumps(
                {"bucket": "工程运维" if hit else "产品设计", "confidence": 0.9},
                ensure_ascii=False,
            )
        else:
            text = json.dumps(
                {"summary": "模型摘要。", "tags": ["模型"]}, ensure_ascii=False
            )
        return LLMResponse(text=text, model="fake-model", tokens_in=50, tokens_out=10)


def setup(root) -> Store:
    (root / ".kb").mkdir(exist_ok=True)
    (root / ".kb" / "config.toml").write_text(BUCKETS.lstrip(), encoding="utf-8")
    store = Store(root / ".kb" / "index.db")
    store.ensure_schema()
    return store


def scan(root, store, llm=None, **kw):
    cfg = load_config(root)
    return Pipeline(root, cfg, store, llm=llm).run(**kw)


def test_llm_stats_keys_complete(tmp_path):
    write_files(tmp_path, {
        "prd.md": "# PRD\n\n看板需求。\n",
        "ops.md": "# 运维\n\n告警分级。\n",
    })
    store = setup(tmp_path)
    r = scan(tmp_path, store, llm=JsonLLM())
    llm = r.stats["llm"]
    assert set(llm) == {
        "calls", "cache_hits", "tokens_in", "tokens_out",
        "ms", "degraded", "budget_hit",
    }
    assert llm["calls"] > 0
    assert llm["tokens_in"] == 50 * llm["calls"]
    assert llm["budget_hit"] is False
    store.close()


def test_stages_ms_persisted_in_db(tmp_path):
    """回归：stages_ms 必须先 finalize 再 persist（旧 bug：DB 存 {}）。"""
    write_files(tmp_path, {"a.md": "# A\n\n看板需求。\n"})
    store = setup(tmp_path)
    r = scan(tmp_path, store)
    row = store.conn.execute(
        "SELECT stats FROM scans ORDER BY started_at DESC LIMIT 1"
    ).fetchone()
    db_stats = json.loads(row["stats"])
    sm = db_stats["stages_ms"]
    for key in ("capture", "cascade", "rebuild", "drift", "persist", "total"):
        assert key in sm, f"stages_ms 缺 {key}: {sm}"
    assert sm["total"] > 0
    # 落盘后补记的 persist/total 与内存结果一致
    assert sm == r.stats["stages_ms"]
    assert sm["persist"] >= 0
    store.close()


def test_cost_summary_and_report(tmp_path, capsys):
    from kb.cli import main

    write_files(tmp_path, {
        "prd.md": "# PRD\n\n看板需求。\n",
        "ops.md": "# 运维\n\n告警分级。\n",
    })
    store = setup(tmp_path)
    r = scan(tmp_path, store, llm=JsonLLM())
    cost = cost_summary(store)
    assert cost["scans"] >= 1
    assert cost["calls"] == r.stats["llm"]["calls"]
    assert cost["tokens_in"] > 0 and cost["tokens_out"] > 0
    assert cost["degraded"] == 0

    # 报告含【成本】段（LLM 路径）
    text = render(r)
    assert "【成本】" in text
    assert f"LLM 调用 {r.stats['llm']['calls']}" in text
    assert "漂移 ratio=" in text

    # status --json 带 cost / rehash 状态
    rc = main(["-r", str(tmp_path), "status", "--json"])
    assert rc == 0
    info = json.loads(capsys.readouterr().out)
    assert info["cost"]["calls"] == cost["calls"]
    assert "rehash_pending" in info
    assert "last_rehash_at" in info

    # rule 路径报告也出成本行（零调用文案）
    text0 = render(scan(tmp_path, store))
    assert "【成本】" in text0
    assert "LLM 调用 0" in text0
    store.close()


def test_rule_scan_zero_cost_accumulates(tmp_path):
    write_files(tmp_path, {"a.md": "# A\n\n看板需求。\n"})
    store = setup(tmp_path)
    scan(tmp_path, store)  # rule
    cost = cost_summary(store)
    assert cost["calls"] == 0
    assert cost["tokens_in"] == 0
    # 有扫描行（llm stats 存在但全 0）→ scans 计数反映真实轮次
    assert cost["scans"] >= 1
    store.close()


def test_rehash_scan_counted_in_cost(tmp_path):
    from kb.rehash import run_rehash

    write_files(tmp_path, {"prd.md": "# PRD\n\n看板需求。\n"})
    store = setup(tmp_path)
    scan(tmp_path, store, llm=JsonLLM())
    before = cost_summary(store)
    result = run_rehash(tmp_path, load_config(tmp_path), store, JsonLLM())
    after = cost_summary(store)
    # rehash 轮次写入 scans 行 → 累计成本可见（审计不漏账）
    assert after["scans"] >= before["scans"] + 1
    assert after["calls"] >= before["calls"]
    assert result["llm"]["calls"] >= 0
    store.close()
