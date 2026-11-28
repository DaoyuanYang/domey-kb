"""静态导出（P6）：目录树 / KB_STATIC 注入 / 隐私 / 对账 / 拒绝未初始化 / regen。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from kb.cli import main
from kb.export import ExportError, export_site
from kb.llm.base import LLMRequest, LLMResponse
from conftest import write_files

FILES = {
    "产品/prd.md": (
        "# PRD：数据看板\n\n看板加载时间目标 3 秒，覆盖用户反馈与竞品对比。\n\n"
        "## 背景\n\n上线后客户反馈加载慢，需要优化查询缓存。\n"
    ),
    "工程/runbook.md": (
        "# 运维手册\n\n告警分级与故障排查流程，监控覆盖延迟指标。\n\n"
        "## 告警\n\nP1 告警 5 分钟内响应，先看监控再看日志。\n"
    ),
    "规范/writing.md": (
        "# 写作规范\n\n文档结构与评审制度，入职必读的安全须知。\n\n"
        "## 结构\n\n每篇文档必须有标题与背景两节。\n"
    ),
}


class FakeLLM:
    name = "fake"
    configured = True

    def generate(self, req: LLMRequest) -> LLMResponse:
        return LLMResponse(
            text="加载目标是 3 秒 [1]，监控覆盖延迟 [2]。",
            model="fake-model", tokens_in=120, tokens_out=30,
        )


def make_kb(tmp_path: Path) -> Path:
    root = tmp_path / "kbroot"
    root.mkdir()
    write_files(root, FILES)
    assert main(["-r", str(root), "init"]) == 0
    # 默认配置桶表为空 —— 归桶测试需要真实关键词
    (root / ".kb" / "config.toml").write_text(
        """
[kb]
include = ["*.md"]

[buckets]
"产品设计" = ["PRD", "看板", "反馈", "竞品", "缓存"]
"工程运维" = ["运维", "告警", "监控", "延迟"]
"规范制度" = ["规范", "评审", "入职", "安全"]
""",
        encoding="utf-8",
    )
    assert main(["-r", str(root), "scan", "--offline"]) == 0
    return root


def test_export_tree_and_static_injection(tmp_path: Path) -> None:
    root = make_kb(tmp_path)
    out = tmp_path / "site"
    stats = export_site(root, out)

    assert (out / "index.html").is_file()
    for a in ("ui.js", "views.js", "app.js", "style.css"):
        assert (out / "assets" / a).is_file(), a
    for d in ("status.json", "files.json", "units_by_path.json",
              "units_full.json", "scans.json", "report_last.json",
              "buckets.json", "cost.json"):
        assert (out / "data" / d).is_file(), d

    html = (out / "index.html").read_text(encoding="utf-8")
    assert 'window.KB_STATIC={base:"data/"}' in html
    assert 'src="assets/ui.js"' in html
    assert 'href="assets/style.css"' in html
    assert 'href="/assets' not in html and 'src="/assets' not in html

    status = json.loads((out / "data" / "status.json").read_text(encoding="utf-8"))
    assert "root" not in status
    assert status["static"] is True
    assert status["capabilities"]["watch"]["enabled"] is False
    assert status["capabilities"]["llm_configured"] is False
    assert status["capabilities"]["embedding_configured"] is False
    assert stats["files"] == 3
    assert stats["units"] == status["counts"]["units"]


def test_no_absolute_path_leak(tmp_path: Path) -> None:
    root = make_kb(tmp_path)
    out = tmp_path / "site"
    export_site(root, out)

    needle = str(root.resolve())
    for p in sorted((out / "data").glob("*.json")):
        text = p.read_text(encoding="utf-8")
        assert needle not in text, f"{p.name} 泄漏根路径"
        assert "/Users/" not in text, f"{p.name} 泄漏绝对路径"
    # 静态产物本身也不该带路径
    for a in ("index.html",):
        assert needle not in (out / a).read_text(encoding="utf-8")


def test_units_reconcile(tmp_path: Path) -> None:
    root = make_kb(tmp_path)
    out = tmp_path / "site"
    export_site(root, out)

    status = json.loads((out / "data" / "status.json").read_text(encoding="utf-8"))
    by_path = json.loads((out / "data" / "units_by_path.json").read_text(encoding="utf-8"))
    full = json.loads((out / "data" / "units_full.json").read_text(encoding="utf-8"))

    units = status["counts"]["units"]
    assert sum(b["total"] for b in by_path.values()) == units
    assert len(full) == units
    # /api/unit 同形状：面包屑/子单元/正文齐全
    sample = next(iter(full.values()))
    assert set(sample) == {"unit", "summary", "assignment", "breadcrumb", "children"}
    assert "content" in sample["unit"]
    # 列表项不含全文（与 /api/units 一致）
    first_item = next(iter(by_path.values()))["items"][0]
    assert "content" not in first_item


def test_report_and_buckets_shape(tmp_path: Path) -> None:
    root = make_kb(tmp_path)
    out = tmp_path / "site"
    export_site(root, out)

    report = json.loads((out / "data" / "report_last.json").read_text(encoding="utf-8"))
    assert report["scan_id"]
    assert isinstance(report["changes"], list) and report["changes"]
    assert "stages_ms" in report["stats"]

    buckets = json.loads((out / "data" / "buckets.json").read_text(encoding="utf-8"))
    assert buckets["items"], "三篇文档应至少归入两个桶"
    for b in buckets["items"]:
        assert {"bucket", "doc_count", "method", "digest", "members"} <= set(b)


def test_uninitialized_rejected(tmp_path: Path) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(ExportError):
        export_site(empty, tmp_path / "out")
    rc = main(["-r", str(empty), "export", "--out", str(tmp_path / "out")])
    assert rc == 1


def test_regen_examples_with_fake_llm(tmp_path: Path) -> None:
    root = make_kb(tmp_path)
    (root / "qa_questions.json").write_text(
        json.dumps(["看板加载时间目标是什么？"], ensure_ascii=False),
        encoding="utf-8",
    )
    out = tmp_path / "site"
    stats = export_site(root, out, regen_examples=True, llm=FakeLLM())

    src = json.loads((root / "qa_examples.json").read_text(encoding="utf-8"))
    assert src["items"][0]["question"] == "看板加载时间目标是什么？"
    assert "3 秒" in src["items"][0]["answer"]
    # sources 稳定引用：relpath+anchor，无 unit_id（冷重建 id 漂移防护）
    for s in src["items"][0]["sources"]:
        assert "unit_id" not in s
        assert s["relpath"] and "anchor_path" in s

    data = json.loads((out / "data" / "qa_examples.json").read_text(encoding="utf-8"))
    assert data["items"][0]["model"] == "fake-model"
    assert data["items"][0]["tokens_in"] == 120
    assert stats["examples"] == 1


def test_regen_requires_questions_and_llm(tmp_path: Path) -> None:
    root = make_kb(tmp_path)
    with pytest.raises(ExportError, match="LLM"):
        export_site(root, tmp_path / "s1", regen_examples=True, llm=None)
    with pytest.raises(ExportError, match="qa_questions"):
        export_site(root, tmp_path / "s2", regen_examples=True, llm=FakeLLM())


def test_no_qa_examples_when_absent(tmp_path: Path) -> None:
    root = make_kb(tmp_path)
    out = tmp_path / "site"
    stats = export_site(root, out)
    assert not (out / "data" / "qa_examples.json").exists()
    assert stats["examples"] == 0


def test_welcome_route_present(tmp_path: Path) -> None:
    """P8 欢迎页：导航项、路由、视图函数、演示身份文案随导出落盘。"""
    root = make_kb(tmp_path)
    out = tmp_path / "site"
    export_site(root, out)

    html = (out / "index.html").read_text(encoding="utf-8")
    assert 'data-nav="welcome"' in html
    assert 'href="#/welcome"' in html

    app = (out / "assets" / "app.js").read_text(encoding="utf-8")
    assert "renderWelcome" in app
    assert "defaultRouteName" in app
    assert "演示数据" in app

    views = (out / "assets" / "views.js").read_text(encoding="utf-8")
    assert "function renderWelcome" in views
    assert "试一试" in views
