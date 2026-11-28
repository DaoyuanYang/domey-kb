"""hasher：规范化等价性 + 指纹行为。"""

from __future__ import annotations

import unicodedata

from kb.hasher import content_hash, normalize_text, unit_id_for


class TestNormalize:
    def test_crlf_lf_cr_same_hash(self):
        base = "a\nb\nc"
        assert content_hash(base) == content_hash("a\r\nb\r\nc")
        assert content_hash(base) == content_hash("a\rb\rc")

    def test_trailing_whitespace_and_blank_lines_ignored(self):
        base = "line1\nline2"
        assert content_hash(base) == content_hash("line1  \nline2\n\n\n")
        assert content_hash(base) == content_hash("\n\nline1\nline2")

    def test_internal_whitespace_preserved(self):
        # 内部空白不折叠：代码块/表格缩进受保护
        assert content_hash("a  b") != content_hash("a b")
        assert content_hash("    indented") != content_hash("indented")

    def test_nfc_nfd_same_hash(self):
        nfc = unicodedata.normalize("NFC", "café")  # é 单码点
        nfd = unicodedata.normalize("NFD", "café")  # e + combining acute
        assert nfc != nfd
        assert content_hash(nfc) == content_hash(nfd)

    def test_real_change_changes_hash(self):
        assert content_hash("hello") != content_hash("hello!")

    def test_empty_and_bom(self):
        assert content_hash("") == content_hash("\n\n")
        assert content_hash("\ufeffabc") == content_hash("abc")

    def test_normalize_idempotent(self):
        s = "  a  \n\nb\n"
        once = normalize_text(s)
        assert normalize_text(once) == once


class TestUnitId:
    def test_deterministic(self):
        assert unit_id_for("a.md", "x") == unit_id_for("a.md", "x")

    def test_differs_by_key(self):
        assert unit_id_for("a.md", "x") != unit_id_for("a.md", "y")
        assert unit_id_for("a.md", "x") != unit_id_for("b.md", "x")
