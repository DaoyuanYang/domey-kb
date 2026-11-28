"""search：FTS5 中文双路检索、触发器同步、过滤与降级。"""

from __future__ import annotations

from pathlib import Path

import pytest

from kb.config import KBConfig
from kb.pipeline import Pipeline
from kb.search import InvalidQuery, SearchEngine
from kb.store import Store
from conftest import write_files


def setup_kb(root: Path) -> tuple[Store, SearchEngine]:
    (root / ".kb").mkdir(exist_ok=True)
    store = Store(root / ".kb" / "index.db")
    store.ensure_schema()
    write_files(root, {
        "a.md": "# 快速入门\n\n知识库的快路径让扫描零成本。\n\n## 安装依赖\n\n安装步骤如下。\n",
        "b.md": "# 进阶用法\n\n语义搜索与问答带引用。\n",
    })
    Pipeline(root, KBConfig(), store).run(trigger="manual")
    return store, SearchEngine(store)


def test_fts_cjk_three_chars(tmp_path):
    store, eng = setup_kb(tmp_path)
    out = eng.search("快路径")
    assert out["mode_used"] == "keyword"
    assert out["total_estimate"] >= 1
    hit = out["results"][0]
    assert hit["relpath"] == "a.md"
    assert "<mark>" in hit["snippet"] and "快路径" in hit["snippet"]
    assert hit["score"] > 0  # bm25 排序
    store.close()


def test_two_char_like_fallback(tmp_path):
    store, eng = setup_kb(tmp_path)
    out = eng.search("安装")
    assert out["mode_used"] == "keyword_like"
    assert out["degraded"] is None  # 正常路径，非降级
    assert out["total_estimate"] >= 1
    assert "<mark>安装</mark>" in out["results"][0]["snippet"]
    store.close()


def test_index_sync_on_change(tmp_path):
    store, eng = setup_kb(tmp_path)
    assert eng.search("快路径")["total_estimate"] >= 1
    # 删除 a.md → 旧词消失
    (tmp_path / "a.md").unlink()
    Pipeline(tmp_path, KBConfig(), store).run(trigger="manual")
    assert eng.search("快路径")["total_estimate"] == 0
    # 新增词命中
    write_files(tmp_path, {"c.md": "# 新文档\n\n增量更新测试词。\n"})
    Pipeline(tmp_path, KBConfig(), store).run(trigger="manual")
    assert eng.search("增量更新")["total_estimate"] >= 1
    store.close()


def test_edit_updates_index(tmp_path):
    store, eng = setup_kb(tmp_path)
    assert eng.search("问答带引用")["total_estimate"] >= 1
    write_files(tmp_path, {"b.md": "# 进阶用法\n\n完全换掉的内容。\n"})
    Pipeline(tmp_path, KBConfig(), store).run(trigger="manual")
    assert eng.search("问答带引用")["total_estimate"] == 0
    assert eng.search("完全换掉")["total_estimate"] >= 1
    store.close()


def test_level_filter(tmp_path):
    store, eng = setup_kb(tmp_path)
    out = eng.search("快路径", level="section")
    assert all(r["level"] == "section" for r in out["results"])
    # 段落命中 vs 文档过滤
    out_para = eng.search("快路径", level="paragraph")
    assert all(r["level"] == "paragraph" for r in out_para["results"])
    with pytest.raises(InvalidQuery):
        eng.search("快路径", level="bogus")
    store.close()


def test_limit_offset(tmp_path):
    store, eng = setup_kb(tmp_path)
    out = eng.search("知识库", limit=1)
    assert len(out["results"]) <= 1
    assert out["total_estimate"] >= len(out["results"])
    with pytest.raises(InvalidQuery):
        eng.search("")
    store.close()


def test_query_syntax_injection_safe(tmp_path):
    """用户输入含 FTS 语法字符不得抛错（短语引用包裹）。"""
    store, eng = setup_kb(tmp_path)
    for q in ('快"路径', "AND OR NOT", "路径*", "(冒号)", "NEAR/3 x"):
        out = eng.search(q)  # 不抛异常即可
        assert "results" in out
    store.close()


def test_fts_phrase_never_matches_partial(tmp_path):
    store, eng = setup_kb(tmp_path)
    # 短语语义：必须连续命中
    out = eng.search("快路径让")
    assert out["total_estimate"] >= 1
    out2 = eng.search("路径快")  # 顺序颠倒
    assert out2["total_estimate"] == 0
    store.close()
