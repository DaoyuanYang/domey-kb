"""diff reconciler：五步配对、id 稳定性、leaf/连带标记。"""

from __future__ import annotations

from pathlib import Path

from kb.config import KBConfig
from kb.diff import diff_units
from kb.hasher import unit_id_for
from kb.models import (
    REASON_ANCESTOR_DIRTY,
    REASON_FILE_ADD,
    REASON_FILE_DELETE,
    REASON_FILE_RENAME,
    ChangeKind,
    CurrentUnit,
    UnitLevel,
    UnitRow,
)
from kb.scanner import ScanSnapshot, snapshot
from conftest import write_files

CFG = KBConfig()


def snap_of(root: Path, files: dict[str, str]) -> ScanSnapshot:
    # 清空上一轮文件，模拟「磁盘当前状态」
    for p in sorted(root.rglob("*"), reverse=True):
        if p.is_file():
            p.unlink()
    write_files(root, files)
    return snapshot(root, CFG, files_state={}, units={})


def rows_of(snap: ScanSnapshot) -> dict[tuple[str, str], UnitRow]:
    """把快照转成「DB 行」模拟（unit_id_for = 首扫入库的 id）。"""
    result: dict[tuple[str, str], UnitRow] = {}
    for nk, u in snap.units.items():
        if u.level == UnitLevel.DOC:
            parent_id = None
        else:
            parent_id = unit_id_for(u.relpath, u.parent_anchor)
        result[nk] = UnitRow(
            unit_id=unit_id_for(*nk),
            level=u.level,
            relpath=u.relpath,
            anchor_path=u.anchor_path,
            parent_id=parent_id,
            ordinal=u.ordinal,
            heading=u.heading,
            content_hash=u.content_hash,
            preview=u.preview,
            first_seen_at="t0",
            last_seen_at="t0",
        )
    return result


def kind_entries(cs, kind: ChangeKind):
    return [c for c in cs.all_changes() if c.kind == kind]


def test_pure_add_and_remove(tmp_path):
    root = tmp_path
    s1 = snap_of(root, {"a.md": "# A\n\npara\n", "b.md": "# B\n\nx\n"})
    old: dict = {}
    cs1 = diff_units(old, s1, files_state_keys=set())
    assert len(cs1.added) == len(s1.units)
    assert not cs1.changed and not cs1.removed and not cs1.moved
    # 整文件新增：doc 是根源
    docs = [c for c in cs1.added if c.level == UnitLevel.DOC]
    assert all(c.reason == REASON_FILE_ADD and c.leaf for c in docs)

    # 第二轮：删除 b.md
    old2 = rows_of(s1)
    s2 = snap_of(root, {"a.md": "# A\n\npara\n"})
    cs2 = diff_units(old2, s2, files_state_keys={"a.md", "b.md"})
    assert not cs2.added and not cs2.changed and not cs2.moved
    removed_paths = {c.relpath for c in cs2.removed}
    assert removed_paths == {"b.md"}
    doc_b = next(c for c in cs2.removed if c.relpath == "b.md" and c.level == UnitLevel.DOC)
    assert doc_b.reason == REASON_FILE_DELETE and doc_b.leaf


def test_content_change_changed_leaf(tmp_path):
    root = tmp_path
    s1 = snap_of(root, {"a.md": "# A\n\npara one\n\npara two\n"})
    old = rows_of(s1)
    s2 = snap_of(root, {"a.md": "# A\n\npara one CHANGED\n\npara two\n"})
    cs = diff_units(old, s2, files_state_keys={"a.md"})

    # 段落内容变 → 恰 1 个 leaf changed(content)；section/doc 连带
    leaves = [c for c in cs.all_changes() if c.leaf]
    assert len(leaves) == 1
    leaf = leaves[0]
    assert leaf.kind == ChangeKind.CHANGED
    assert leaf.level == UnitLevel.PARAGRAPH
    assert leaf.old_hash != leaf.new_hash
    collateral = [c for c in cs.all_changes() if not c.leaf]
    assert {c.level for c in collateral} == {UnitLevel.SECTION, UnitLevel.DOC}
    assert all(c.reason == REASON_ANCESTOR_DIRTY for c in collateral)
    # id 全部保留
    assert {c.unit_id for c in cs.all_changes()} <= {r.unit_id for r in old.values()}


def test_file_rename_keeps_ids(tmp_path):
    root = tmp_path
    s1 = snap_of(root, {"old.md": "# T\n\nalpha\n\nbeta\n"})
    old = rows_of(s1)
    s2 = snap_of(root, {"new.md": "# T\n\nalpha\n\nbeta\n"})
    cs = diff_units(old, s2, files_state_keys={"old.md"})

    assert not cs.added and not cs.removed and not cs.changed
    assert len(cs.moved) == len(s1.units)
    # unit_id 全保留
    assert {c.unit_id for c in cs.moved} == {r.unit_id for r in old.values()}
    # doc 是根源，其余连带
    doc = next(c for c in cs.moved if c.level == UnitLevel.DOC)
    assert doc.reason == REASON_FILE_RENAME and doc.leaf
    others = [c for c in cs.moved if c.level != UnitLevel.DOC]
    assert all(not c.leaf and c.reason == REASON_ANCESTOR_DIRTY for c in others)


def test_heading_rename_not_add_remove(tmp_path):
    root = tmp_path
    s1 = snap_of(root, {"a.md": "# Old Title\n\npara one\n\npara two\n"})
    old = rows_of(s1)
    s2 = snap_of(root, {"a.md": "# New Title\n\npara one\n\npara two\n"})
    cs = diff_units(old, s2, files_state_keys={"a.md"})

    # 不得出现 add+remove
    assert not cs.added and not cs.removed
    # 章节：id 保留的 changed(ordinal-reconcile)
    sec_old = next(r for r in old.values() if r.level == UnitLevel.SECTION)
    sec_change = next(c for c in cs.changed if c.level == UnitLevel.SECTION)
    assert sec_change.unit_id == sec_old.unit_id
    # 段落：锚随父链变化 → moved(anchor-rename)，id 保留
    para_moves = [c for c in cs.moved if c.level == UnitLevel.PARAGRAPH]
    assert len(para_moves) == 2
    old_para_ids = {r.unit_id for r in old.values() if r.level == UnitLevel.PARAGRAPH}
    assert {c.unit_id for c in para_moves} == old_para_ids
    assert all(c.reason == "anchor-rename" for c in para_moves)


def test_paragraph_insert_zero_false_positive(tmp_path):
    root = tmp_path
    base = "# T\n\npara one\n\npara two\n\npara three\n"
    grown = "# T\n\npara one\n\nNEW middle\n\npara two\n\npara three\n"
    s1 = snap_of(root, {"a.md": base})
    old = rows_of(s1)
    s2 = snap_of(root, {"a.md": grown})
    cs = diff_units(old, s2, files_state_keys={"a.md"})

    # 上下文段落零伪变更
    changed_para = [c for c in cs.all_changes() if c.level == UnitLevel.PARAGRAPH]
    assert len(changed_para) == 1
    assert changed_para[0].kind == ChangeKind.ADDED
    assert changed_para[0].leaf
    # section/doc 连带
    collateral = [c for c in cs.all_changes() if c.level != UnitLevel.PARAGRAPH]
    assert len(collateral) == 2
    assert all(not c.leaf for c in collateral)


def test_paragraph_first_line_change_same_id(tmp_path):
    root = tmp_path
    s1 = snap_of(root, {"a.md": "# T\n\nold first line\nrest of it\n"})
    old = rows_of(s1)
    s2 = snap_of(root, {"a.md": "# T\n\nbrand new first line\nrest of it\n"})
    cs = diff_units(old, s2, files_state_keys={"a.md"})

    para_old = next(r for r in old.values() if r.level == UnitLevel.PARAGRAPH)
    para_entries = [c for c in cs.all_changes() if c.level == UnitLevel.PARAGRAPH]
    assert len(para_entries) == 1
    pe = para_entries[0]
    assert pe.unit_id == para_old.unit_id  # id 保留
    assert pe.kind == ChangeKind.CHANGED
    assert pe.reason == "ordinal-reconcile"


def test_twin_same_first_line_no_mispair(tmp_path):
    root = tmp_path
    s1 = snap_of(
        root,
        {"a.md": "# T\n\nsame first\ncontent A\n\nsame first\ncontent B\n"},
    )
    old = rows_of(s1)
    paras_old = sorted(
        (r.anchor_path, r.unit_id) for r in old.values() if r.level == UnitLevel.PARAGRAPH
    )
    assert len(paras_old) == 2
    # 只改第二个段落的非首行内容
    s2 = snap_of(
        root,
        {"a.md": "# T\n\nsame first\ncontent A\n\nsame first\ncontent B CHANGED\n"},
    )
    cs = diff_units(old, s2, files_state_keys={"a.md"})
    para_changes = [c for c in cs.all_changes() if c.level == UnitLevel.PARAGRAPH]
    assert len(para_changes) == 1
    # 必须命中第二个（anchor ~2）
    expect_id = dict(paras_old)["t/same-first~2"]
    assert para_changes[0].unit_id == expect_id
