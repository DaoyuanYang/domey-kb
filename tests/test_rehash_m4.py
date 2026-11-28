"""M4 结构自愈：漂移度量、排期、rehash（CLI/API/auto）。"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from pathlib import Path

from kb.config import load_config
from kb.llm.base import LLMResponse
from kb.pipeline import Pipeline
from kb.store import Store
from conftest import write_files

BUCKETS_AB = """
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
                {"summary": "模型摘要。", "tags": []}, ensure_ascii=False
            )
        return LLMResponse(text=text, model="fake-model", tokens_in=50, tokens_out=10)


def setup(root: Path, buckets_toml: str = BUCKETS_AB) -> Store:
    (root / ".kb").mkdir(exist_ok=True)
    (root / ".kb" / "config.toml").write_text(buckets_toml.lstrip(), encoding="utf-8")
    store = Store(root / ".kb" / "index.db")
    store.ensure_schema()
    return store


def scan(root: Path, store: Store, llm=None, **kw):
    cfg = load_config(root)
    return Pipeline(root, cfg, store, llm=llm).run(**kw)


def assignments(store: Store) -> dict[str, str]:
    """relpath → bucket。"""
    rows = store.conn.execute(
        """
        SELECT u.relpath AS relpath, a.bucket AS bucket
        FROM assignments a JOIN units u ON u.unit_id = a.unit_id
        WHERE u.level='doc'
        """
    ).fetchall()
    return {r["relpath"]: r["bucket"] for r in rows}


def get(base: str, path: str, headers: dict | None = None):
    req = urllib.request.Request(base + path, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8")
        try:
            return e.code, json.loads(body)
        except json.JSONDecodeError:
            return e.code, {"raw": body}


def post(base: str, path: str, obj: dict, headers: dict | None = None):
    data = json.dumps(obj).encode("utf-8")
    req = urllib.request.Request(
        base + path, data=data, method="POST",
        headers={"Content-Type": "application/json", **(headers or {})},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8")
        try:
            return e.code, json.loads(body)
        except json.JSONDecodeError:
            return e.code, {"raw": body}


# ---------------------------------------------------------------- drift 度量

def test_first_scan_not_scheduled(tmp_path):
    write_files(tmp_path, {
        "prd.md": "# PRD\n\n看板需求。\n",
        "ops.md": "# 运维\n\n告警分级。\n",
    })
    store = setup(tmp_path)
    r = scan(tmp_path, store)
    drift = r.stats["drift"]
    assert drift["docs_total"] == 2
    assert drift["unassigned"] == 0
    assert drift["churn"] == 0
    assert drift["scheduled"] is False
    assert store.get_meta("rehash_pending") != "1"
    assert store.get_meta("assign_churn") in (None, "0")
    store.close()


def test_unassigned_docs_schedule_rehash(tmp_path):
    write_files(tmp_path, {
        "prd.md": "# PRD\n\n看板需求。\n",
        "chitchat.md": "# 随笔\n\n今天天气不错，随便写写。\n",
    })
    store = setup(tmp_path)
    r = scan(tmp_path, store)
    drift = r.stats["drift"]
    assert drift["unassigned"] == 1
    assert drift["ratio"] >= drift["threshold"]
    assert drift["scheduled"] is True
    assert store.get_meta("rehash_pending") == "1"
    store.close()


def test_content_bucket_move_accumulates_churn(tmp_path):
    write_files(tmp_path, {"a.md": "# A\n\n看板需求。\n"})
    store = setup(tmp_path)
    scan(tmp_path, store)
    assert assignments(store) == {"a.md": "产品设计"}

    # 内容改到另一个桶的关键词 → 换桶计 churn
    write_files(tmp_path, {"a.md": "# A\n\n告警分级。\n"})
    r = scan(tmp_path, store)
    assert assignments(store) == {"a.md": "工程运维"}
    assert r.stats["drift"]["churn_delta"] == 1
    assert store.get_meta("assign_churn") == "1"
    store.close()


def test_new_doc_assignment_not_churn(tmp_path):
    write_files(tmp_path, {"a.md": "# A\n\n看板需求。\n"})
    store = setup(tmp_path)
    scan(tmp_path, store)
    write_files(tmp_path, {"b.md": "# B\n\n告警分级。\n"})
    r = scan(tmp_path, store)
    assert r.stats["drift"]["churn_delta"] == 0  # 新增分配不计 churn
    assert store.get_meta("assign_churn") in (None, "0")
    store.close()


# ---------------------------------------------------------------- rehash

def test_plain_scan_invisible_to_config_change(tmp_path):
    """配置关键词变更对普通 scan 完全不可见（正是 rehash 要解决的）。"""
    write_files(tmp_path, {
        "prd.md": "# PRD\n\n看板需求。\n",
        "ops.md": "# 运维\n\n告警分级。\n",
    })
    store = setup(tmp_path)
    scan(tmp_path, store)
    assert assignments(store) == {"prd.md": "产品设计", "ops.md": "工程运维"}

    # 互换两桶关键词（内容零变更 → 快路径 + 缓存全部命中）
    (tmp_path / ".kb" / "config.toml").write_text(
        BUCKETS_AB.replace('"产品设计" = ["看板"]', '"产品设计" = ["告警"]')
        .replace('"工程运维" = ["告警"]', '"工程运维" = ["看板"]')
        .lstrip(),
        encoding="utf-8",
    )
    r = scan(tmp_path, store)
    assert r.changes.is_empty
    assert assignments(store) == {"prd.md": "产品设计", "ops.md": "工程运维"}  # 没动
    store.close()


def test_kb_rehash_cli_fixes_config_drift(tmp_path):
    from kb.cli import main

    write_files(tmp_path, {
        "prd.md": "# PRD\n\n看板需求。\n",
        "ops.md": "# 运维\n\n告警分级。\n",
    })
    store = setup(tmp_path)
    scan(tmp_path, store)
    store.close()

    (tmp_path / ".kb" / "config.toml").write_text(
        BUCKETS_AB.replace('"产品设计" = ["看板"]', '"产品设计" = ["告警"]')
        .replace('"工程运维" = ["告警"]', '"工程运维" = ["看板"]')
        .lstrip(),
        encoding="utf-8",
    )
    rc = main(["-r", str(tmp_path), "rehash", "--offline", "--json"])
    assert rc == 0

    store = Store(tmp_path / ".kb" / "index.db")
    assert assignments(store) == {"prd.md": "工程运维", "ops.md": "产品设计"}
    # 计数清零 + 审计行
    assert store.get_meta("assign_churn") in (None, "0")
    assert store.get_meta("rehash_pending") in (None, "0")
    assert store.get_meta("last_rehash_at")
    row = store.conn.execute(
        "SELECT trigger, stats FROM scans ORDER BY started_at DESC LIMIT 1"
    ).fetchone()
    assert row["trigger"] == "rehash"
    assert store.doctor(tmp_path) == []
    store.close()


def test_rehash_dry_run_zero_writes(tmp_path):
    from kb.rehash import run_rehash

    write_files(tmp_path, {"prd.md": "# PRD\n\n看板需求。\n"})
    store = setup(tmp_path)
    scan(tmp_path, store)
    before = assignments(store)
    cfg = load_config(tmp_path)
    result = run_rehash(tmp_path, cfg, store, None, dry_run=True)
    assert result["dry_run"] is True
    assert assignments(store) == before
    assert store.get_meta("last_rehash_at") is None
    store.close()


def test_auto_rehash_on_next_scan(tmp_path):
    """auto_rehash=true + 排期 → 下次 llm scan 自动重归类并出队。"""
    (tmp_path / ".kb").mkdir(exist_ok=True)
    (tmp_path / ".kb" / "config.toml").write_text(
        BUCKETS_AB.replace(
            "[buckets]", "[drift]\nrehash_threshold = 0.2\nauto_rehash = true\n\n[buckets]"
        ).lstrip(),
        encoding="utf-8",
    )
    write_files(tmp_path, {
        "prd.md": "# PRD\n\n看板需求。\n",
        "chitchat.md": "# 随笔\n\n今天天气不错。\n",
    })
    store = Store(tmp_path / ".kb" / "index.db")
    store.ensure_schema()

    # rule 扫描：unassigned=1/2 → 排期
    r1 = scan(tmp_path, store)
    assert r1.stats["drift"]["scheduled"] is True
    assert store.get_meta("rehash_pending") == "1"

    # 带 LLM 的下一次扫描 → 自动 rehash
    llm = JsonLLM()
    r2 = scan(tmp_path, store, llm=llm)
    assert r2.stats["rehash"] is not None
    assert r2.stats["rehash"]["auto"] is True
    assert llm.requests  # 自动 rehash 允许花 LLM（opt-in 已开）
    assert store.get_meta("rehash_pending") == "0"
    assert store.get_meta("assign_churn") == "0"
    assert store.get_meta("last_rehash_at")
    # chitchat 现在被 LLM 归了类 → 未分配清零
    assert assignments(store).get("chitchat.md") == "产品设计"
    store.close()


def test_auto_rehash_never_runs_in_rule_mode(tmp_path):
    """watch / --offline（llm 缺席）永不自动花钱。"""
    (tmp_path / ".kb").mkdir(exist_ok=True)
    (tmp_path / ".kb" / "config.toml").write_text(
        BUCKETS_AB.replace(
            "[buckets]", "[drift]\nrehash_threshold = 0.2\nauto_rehash = true\n\n[buckets]"
        ).lstrip(),
        encoding="utf-8",
    )
    write_files(tmp_path, {
        "prd.md": "# PRD\n\n看板需求。\n",
        "chitchat.md": "# 随笔\n\n今天天气不错。\n",
    })
    store = Store(tmp_path / ".kb" / "index.db")
    store.ensure_schema()
    scan(tmp_path, store)  # 排期
    assert store.get_meta("rehash_pending") == "1"
    r = scan(tmp_path, store, llm=None)  # rule 模式
    assert r.stats["rehash"] is None
    assert store.get_meta("rehash_pending") == "1"  # 仍在队列里
    store.close()


# ---------------------------------------------------------------- API

def test_api_rehash_and_cost(tmp_path):
    import threading

    from kb.server import KBServer

    write_files(tmp_path, {
        "prd.md": "# PRD\n\n看板需求。\n",
        "ops.md": "# 运维\n\n告警分级。\n",
    })
    store = setup(tmp_path)
    scan(tmp_path, store)
    store.close()

    ks = KBServer(tmp_path, port=0)
    ks.ensure_ready()
    httpd = ks.build()
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    port = httpd.server_address[1]
    base = f"http://127.0.0.1:{port}"
    try:
        # 同源 POST → 200
        code, body = post(
            base, "/api/rehash", {},
            headers={"Origin": f"http://127.0.0.1:{port}"},
        )
        assert code == 200, body
        assert "moved" in body and "duration_ms" in body
        # 跨源 → 403
        code, body = post(
            base, "/api/rehash", {}, headers={"Origin": "http://evil.example"}
        )
        assert code == 403
        # 累计成本
        code, cost = get(base, "/api/cost")
        assert code == 200
        for key in ("scans", "calls", "tokens_in", "tokens_out", "ms"):
            assert key in cost
    finally:
        httpd.shutdown()
        httpd.server_close()
