"""M3 级联失效：依赖表 + 桶 digest（README §2.3 招牌断言）。"""

from __future__ import annotations

import json
import urllib.request
from pathlib import Path

from kb.config import load_config
from kb.llm.base import LLMResponse
from kb.pipeline import Pipeline
from kb.store import Store
from conftest import write_files

BUCKETS_TOML = """
[buckets]
"产品设计" = ["需求", "看板", "定价"]
"工程运维" = ["部署", "故障", "告警", "API"]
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
            # 按内容给桶（避免固定桶导致成员集漂移干扰断言）
            hit = any(k in req.user for k in ("部署", "故障", "告警", "API"))
            text = json.dumps(
                {"bucket": "工程运维" if hit else "产品设计", "confidence": 0.9},
                ensure_ascii=False,
            )
        else:
            text = json.dumps(
                {"summary": f"模型摘要[{req.purpose}]", "tags": ["模型"]},
                ensure_ascii=False,
            )
        return LLMResponse(text=text, model="fake-model", tokens_in=50, tokens_out=10)


def setup(root: Path) -> Store:
    (root / ".kb").mkdir(exist_ok=True)
    (root / ".kb" / "config.toml").write_text(BUCKETS_TOML.lstrip(), encoding="utf-8")
    store = Store(root / ".kb" / "index.db")
    store.ensure_schema()
    return store


def scan(root: Path, store: Store, llm=None, **kw):
    cfg = load_config(root)
    return Pipeline(root, cfg, store, llm=llm).run(**kw)


def products(store: Store) -> dict[str, dict]:
    return {
        r["derived_id"]: dict(r)
        for r in store.conn.execute("SELECT * FROM products").fetchall()
    }


def digests(store: Store) -> dict[str, dict]:
    return {
        r["target"]: dict(r)
        for r in store.conn.execute(
            "SELECT * FROM products WHERE kind='digest'"
        ).fetchall()
    }


def deps(store: Store, derived_id: str) -> list[tuple[str, str]]:
    rows = store.conn.execute(
        "SELECT upstream_id, upstream_hash FROM dependencies WHERE derived_id=?",
        (derived_id,),
    ).fetchall()
    return sorted((r["upstream_id"], r["upstream_hash"]) for r in rows)


def write_corpus(root: Path) -> None:
    write_files(root, {
        "prd.md": "# 数据看板 PRD\n\n看板需求优先级最高的三条。\n",
        "pool.md": "# 需求池\n\n下季度需求池与定价调研入口。\n",
        "ops.md": "# 故障处理\n\n告警分级与部署回滚步骤。\n",
    })


# ---------------------------------------------------------------- 招牌断言

def test_edit_rebuilds_only_own_bucket_digest(tmp_path):
    """README §2.3：改 A 一段 → A 的产物 + A 所属桶 digest 失效，
    其他桶 digest 零成本（payload 与 derived_hash 均不变）。"""
    write_corpus(tmp_path)
    store = setup(tmp_path)
    scan(tmp_path, store)
    before = digests(store)
    assert set(before) == {"产品设计", "工程运维"}
    for d in before.values():
        assert d["degraded"] == 1 and d["provider"] == "rule"

    # 改 prd.md 一段（产品设计成员）
    write_files(tmp_path, {
        "prd.md": "# 数据看板 PRD\n\n看板需求优先级最高的三条（已修订）。\n",
    })
    result = scan(tmp_path, store)
    after = digests(store)

    # 产品设计 digest 重建；工程运维 digest 字节级不变
    assert after["产品设计"]["payload"] != before["产品设计"]["payload"]
    assert after["产品设计"]["derived_hash"] != before["产品设计"]["derived_hash"]
    assert after["工程运维"]["payload"] == before["工程运维"]["payload"]
    assert after["工程运维"]["derived_hash"] == before["工程运维"]["derived_hash"]
    assert after["工程运维"]["created_at"] == before["工程运维"]["created_at"]

    # 快查候选桶 stats
    assert result.stats["invalidations"] >= 1
    assert result.stats["rebuilt"] >= 1
    store.close()


def test_other_units_products_untouched_on_single_edit(tmp_path):
    write_corpus(tmp_path)
    store = setup(tmp_path)
    scan(tmp_path, store)
    before = {
        k: (v["derived_hash"], v["payload"])
        for k, v in products(store).items()
        if ":unit:" in k
    }
    write_files(tmp_path, {
        "prd.md": "# 数据看板 PRD\n\n看板需求优先级最高的三条（已修订）。\n",
    })
    scan(tmp_path, store)
    after = {
        k: (v["derived_hash"], v["payload"])
        for k, v in products(store).items()
        if ":unit:" in k
    }
    # prd.md 的单元 id 未知 → 逐个查 relpath
    for did, val in after.items():
        uid = did.split(":unit:")[1]
        row = store.conn.execute(
            "SELECT relpath FROM units WHERE unit_id=?", (uid,)
        ).fetchone()
        rel = row["relpath"] if row else ""
        if rel == "prd.md":
            continue
        assert before.get(did) == val, f"{did} ({rel}) 不应被重建"
    store.close()


# ---------------------------------------------------------------- 依赖表

def test_dependency_rows_follow_membership(tmp_path):
    write_corpus(tmp_path)
    store = setup(tmp_path)
    scan(tmp_path, store)

    # 产品设计 成员 = prd.md + pool.md（doc 单元）
    pd_members = deps(store, "digest:bucket:产品设计")
    assert len(pd_members) == 2
    # 上游 hash 必须等于对应 doc 的 content_hash
    for uid, h in pd_members:
        row = store.conn.execute(
            "SELECT content_hash, level FROM units WHERE unit_id=?", (uid,)
        ).fetchone()
        assert row["level"] == "doc"
        assert row["content_hash"] == h

    # 改 prd → 依赖行同事务重写（prd 的 hash 更新，pool 不变）
    write_files(tmp_path, {
        "prd.md": "# 数据看板 PRD\n\n看板需求优先级最高的三条（v2）。\n",
    })
    scan(tmp_path, store)
    after = deps(store, "digest:bucket:产品设计")
    assert len(after) == 2
    old = dict(pd_members)
    changed = [(uid, h) for uid, h in after if old.get(uid) != h]
    assert len(changed) == 1  # 只有 prd 的快照 hash 变了
    # doctor 干净（无孤儿依赖/产物/归属）
    assert store.doctor(tmp_path) == []
    store.close()


# ---------------------------------------------------------------- 缓存与模式

def test_second_scan_zero_digest_rebuild(tmp_path):
    write_corpus(tmp_path)
    store = setup(tmp_path)
    scan(tmp_path, store)
    result = scan(tmp_path, store)
    assert result.changes.is_empty
    assert result.stats["rebuilt"] == 0
    assert result.stats["invalidations"] == 0
    store.close()


def test_rule_mode_never_downgrades_llm_digest(tmp_path):
    """rule 模式（成员未变）：已有 LLM digest 不动。"""
    write_corpus(tmp_path)
    store = setup(tmp_path)
    llm = JsonLLM()
    r1 = scan(tmp_path, store, llm=llm)
    assert r1.stats["llm"]["calls"] > 0
    before = digests(store)
    for d in before.values():
        assert d["provider"] == "llm" and d["degraded"] == 0

    # 无变更的 rule 扫描：digest 全部缓存命中（依赖快照比对）
    r2 = scan(tmp_path, store, llm=None)
    assert r2.stats["rebuilt"] == 0
    after = digests(store)
    for name, d in after.items():
        assert d["provider"] == "llm", f"{name} 不应被 rule 降级"
        assert d["derived_hash"] == before[name]["derived_hash"]
    store.close()


def test_llm_mode_upgrades_rule_digest(tmp_path):
    write_corpus(tmp_path)
    store = setup(tmp_path)
    scan(tmp_path, store, llm=None)
    before = digests(store)
    assert all(d["provider"] == "rule" for d in before.values())

    llm = JsonLLM()
    # 无文件变更：维护对账 —— rule digest 在 llm 模式下按新身份重建升级
    result = scan(tmp_path, store, llm=llm)
    after = digests(store)
    for d in after.values():
        assert d["provider"] == "llm" and d["degraded"] == 0
    # 升级来自 digest 调用（每桶一次）
    assert any("digest" == req.purpose for req in llm.requests)
    assert result.stats["rebuilt"] >= 2
    store.close()


def test_llm_digest_failure_degrades_but_scan_ok(tmp_path):
    write_corpus(tmp_path)
    store = setup(tmp_path)

    from kb.llm.errors import LLMUnavailable

    class UnavailLLM(JsonLLM):
        def generate(self, req):
            raise LLMUnavailable("模拟故障")

    result = scan(tmp_path, store, llm=UnavailLLM())
    assert result.status == "ok"
    assert result.stats["llm"]["degraded"] >= 1
    ds = digests(store)
    assert ds and all(d["degraded"] == 1 for d in ds.values())
    store.close()


# ---------------------------------------------------------------- 删除级联

def test_delete_file_cascades(tmp_path):
    write_corpus(tmp_path)
    store = setup(tmp_path)
    scan(tmp_path, store)
    assert len(deps(store, "digest:bucket:产品设计")) == 2

    (tmp_path / "pool.md").unlink()
    result = scan(tmp_path, store)
    assert result.changes.counts()["removed"] >= 1
    # pool 的单元产物没了
    orphans = store.conn.execute(
        "SELECT derived_id FROM products WHERE kind IN ('summary','assign')"
        " AND target NOT IN (SELECT unit_id FROM units)"
    ).fetchall()
    assert orphans == []
    # digest 成员收缩为 1，依赖行同步
    pd = deps(store, "digest:bucket:产品设计")
    assert len(pd) == 1
    assert store.doctor(tmp_path) == []
    store.close()


def test_cold_reindex_doctor_clean(tmp_path):
    write_corpus(tmp_path)
    store = setup(tmp_path)
    scan(tmp_path, store)
    write_files(tmp_path, {
        "prd.md": "# 数据看板 PRD\n\n看板需求优先级最高的三条（v2）。\n",
    })
    scan(tmp_path, store)
    # 全量重建：清空再扫
    store.conn.executescript(
        "DELETE FROM dependencies; DELETE FROM products; DELETE FROM assignments;"
        " DELETE FROM units; DELETE FROM files; DELETE FROM changes; DELETE FROM scans;"
    )
    store.conn.commit()
    scan(tmp_path, store)
    assert store.doctor(tmp_path) == []
    assert len(digests(store)) == 2
    store.close()


# ---------------------------------------------------------------- API

def test_api_buckets_carries_digest(tmp_path):
    import threading

    from kb.server import KBServer

    write_corpus(tmp_path)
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
        with urllib.request.urlopen(base + "/api/buckets", timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        items = {i["bucket"]: i for i in data["items"]}
        assert set(items) == {"产品设计", "工程运维"}
        for item in items.values():
            assert item["digest"] is not None
            assert item["digest"]["summary"]
            assert item["digest"]["member_count"] == item["doc_count"]
    finally:
        httpd.shutdown()
        httpd.server_close()
