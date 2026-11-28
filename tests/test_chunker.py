"""chunker：层级切分、锚点稳定性、围栏/frontmatter 边界。"""

from __future__ import annotations

from kb.chunker import chunk_document, parse_frontmatter, slugify
from kb.models import UnitLevel


def by_level(drafts, level: UnitLevel):
    return [d for d in drafts if d.level == level]


def anchors(drafts, level: UnitLevel):
    return [d.anchor_path for d in drafts if d.level == level]


class TestStructure:
    def test_nested_atx_tree(self):
        text = "# A\n\nintro\n\n## A1\n\ntext1\n\n### A1a\n\ndeep\n\n## A2\n\ntext2\n"
        drafts = chunk_document("x.md", text)
        secs = anchors(drafts, UnitLevel.SECTION)
        assert secs == ["a", "a/a1", "a/a1/a1a", "a/a2"]
        a1 = next(d for d in drafts if d.anchor_path == "a/a1")
        assert a1.parent_anchor == "a"
        a1a = next(d for d in drafts if d.anchor_path == "a/a1/a1a")
        assert a1a.parent_anchor == "a/a1"

    def test_code_fence_no_heading(self):
        text = "# T\n\n```python\n# 不是标题\nprint(1)\n```\n\nreal\n"
        drafts = chunk_document("x.md", text)
        assert anchors(drafts, UnitLevel.SECTION) == ["t"]
        # 代码块内容属于 T 的段落
        paras = by_level(drafts, UnitLevel.PARAGRAPH)
        assert any("print(1)" in p.text for p in paras)

    def test_fence_blank_line_does_not_split_paragraph(self):
        text = "# T\n\n```python\ndef f():\n\n    return 1\n```\n"
        drafts = chunk_document("x.md", text)
        paras = by_level(drafts, UnitLevel.PARAGRAPH)
        assert len(paras) == 1
        assert "return 1" in paras[0].text

    def test_frontmatter_in_doc_not_in_section(self):
        text = "---\ntitle: hello\ntags:\n  - a\n---\n# Head\n\nbody\n"
        drafts = chunk_document("x.md", text)
        doc = by_level(drafts, UnitLevel.DOC)[0]
        assert "title: hello" in doc.text
        sec = by_level(drafts, UnitLevel.SECTION)[0]
        assert "title" not in sec.text
        # 解析结果
        fm, body = parse_frontmatter(text)
        assert fm == {"title": "hello", "tags": "a"}
        assert body.startswith("# Head")

    def test_setext_heading(self):
        text = "Title\n=====\n\nbody\n\nSub\n---\n\nsub body\n"
        drafts = chunk_document("x.md", text)
        secs = anchors(drafts, UnitLevel.SECTION)
        # "=" 是 h1、"-" 是 h2：Sub 嵌套在 Title 下
        assert secs == ["title", "title/sub"]

    def test_no_heading_implicit_body(self):
        text = "just a paragraph\n\nanother one\n"
        drafts = chunk_document("x.md", text)
        secs = by_level(drafts, UnitLevel.SECTION)
        assert len(secs) == 1
        assert secs[0].anchor_path == "_body"
        paras = by_level(drafts, UnitLevel.PARAGRAPH)
        assert len(paras) == 2
        assert all(p.parent_anchor == "_body" for p in paras)

    def test_pre_heading_content_gets_implicit_body(self):
        text = "intro text\n\n# Head\n\nbody\n"
        drafts = chunk_document("x.md", text)
        secs = anchors(drafts, UnitLevel.SECTION)
        assert secs == ["_body", "head"]

    def test_sibling_slug_dedup(self):
        text = "# Install\n\n# Install\n\n# Other\n"
        drafts = chunk_document("x.md", text)
        secs = anchors(drafts, UnitLevel.SECTION)
        assert secs == ["install", "install~2", "other"]

    def test_paragraph_first_line_anchor(self):
        text = "# T\n\nfirst para line\nsecond line\n\nanother para\n"
        drafts = chunk_document("x.md", text)
        paras = by_level(drafts, UnitLevel.PARAGRAPH)
        assert paras[0].anchor_path == "t/first-para-line"
        assert paras[1].anchor_path == "t/another-para"

    def test_paragraph_same_first_line_dedup(self):
        text = "# T\n\nsame first\ncontent a\n\nsame first\ncontent b\n"
        drafts = chunk_document("x.md", text)
        paras = by_level(drafts, UnitLevel.PARAGRAPH)
        assert paras[0].anchor_path == "t/same-first"
        assert paras[1].anchor_path == "t/same-first~2"

    def test_cjk_slug(self):
        text = "# 安装 依赖\n\n正文一段\n"
        drafts = chunk_document("x.md", text)
        assert anchors(drafts, UnitLevel.SECTION) == ["安装-依赖"]
        paras = by_level(drafts, UnitLevel.PARAGRAPH)
        assert paras[0].anchor_path == "安装-依赖/正文一段"

    def test_doc_unit_present(self):
        drafts = chunk_document("x.md", "# T\n\nbody\n")
        docs = by_level(drafts, UnitLevel.DOC)
        assert len(docs) == 1
        assert docs[0].anchor_path == ""


class TestDeterminism:
    def test_same_input_twice_identical(self):
        text = (
            "---\ntitle: t\n---\n"
            "# A\n\npara1\n\n## B\n\n- item1\n- item2\n\n```\ncode\n```\n"
            "# A\n\ndup\n"
        )
        a = chunk_document("x.md", text)
        b = chunk_document("x.md", text)
        assert a == b

    def test_insert_paragraph_no_cascade(self):
        base = "# T\n\npara one\n\npara two\n\npara three\n"
        grown = "# T\n\npara one\n\nNEW middle\n\npara two\n\npara three\n"
        a = {d.anchor_path: d.text for d in chunk_document("x.md", base)}
        b = {d.anchor_path: d.text for d in chunk_document("x.md", grown)}
        # 中间插入：其余段落锚与内容完全不变
        assert a["t/para-one"] == b["t/para-one"]
        assert a["t/para-two"] == b["t/para-two"]
        assert a["t/para-three"] == b["t/para-three"]
        assert "t/new-middle" in b


class TestSlug:
    def test_basic(self):
        assert slugify("Hello World") == "hello-world"

    def test_link_and_code(self):
        assert slugify("See [docs](http://x) now") == "see-docs-now"
        assert slugify("`code` here") == "code-here"

    def test_empty_fallback(self):
        assert slugify("！！！") == ""

    def test_path_chars_stripped(self):
        assert slugify("a/b\\c") == "abc"
