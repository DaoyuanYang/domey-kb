"""store：schema 幂等、事务、级联、落盘正确性。"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from kb.models import (
    Change,
    ChangeKind,
    ChangeSet,
    FileStat,
    UnitLevel,
)
from kb.store import Store, now_iso


def make_change(
    unit_id: str,
    kind: ChangeKind,
    level: UnitLevel,
    relpath: str,
    anchor: str,
    *,
    parent_anchor: str = "",
    ordinal: int = 0,
    old_hash: str | None = None,
    new_hash: str | None = None,
    reason: str = "content",
    old_relpath: str | None = None,
    old_anchor: str | None = None,
) -> Change:
    return Change(
        unit_id=unit_id,
        kind=kind,
        level=level,
        relpath=relpath,
        anchor_path=anchor,
        parent_anchor=parent_anchor,
        ordinal=ordinal,
        heading=None,
        preview=None,
        old_hash=old_hash,
        new_hash=new_hash,
        reason=reason,
        old_relpath=old_relpath,
        old_anchor=old_anchor,
    )


def apply(store: Store, changes: ChangeSet, files=None, deleted=None, scan_id="s1"):
    store.apply_scan(
        scan_id=scan_id,
        trigger="manual",
        started_at=now_iso(),
        finished_at=now_iso(),
        stats={},
        changes=changes,
        file_rows=files or [],
        deleted_paths=deleted or [],
    )


@pytest.fixture
def store(tmp_path: Path):
    s = Store(tmp_path / "index.db")
    s.ensure_schema()
    yield s
    s.close()


class TestSchema:
    def test_ensure_schema_idempotent(self, store):
        store.ensure_schema()
        store.ensure_schema()
        tables = {
            r[0]
            for r in store.conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        assert {"files", "units", "assignments", "dependencies", "products", "scans", "changes"} <= tables

    def test_six_tables_present(self, store):
        tables = {
            r[0]
            for r in store.conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        assert {"files", "units", "assignments", "dependencies", "products", "scans", "changes"} <= tables


class TestApply:
    def test_insert_doc_section_paragraph(self, store):
        cs = ChangeSet(
            added=[
                make_change("u-doc", ChangeKind.ADDED, UnitLevel.DOC, "a.md", "", new_hash="h0"),
                make_change(
                    "u-sec", ChangeKind.ADDED, UnitLevel.SECTION, "a.md", "head",
                    parent_anchor="", new_hash="h1",
                ),
                make_change(
                    "u-para", ChangeKind.ADDED, UnitLevel.PARAGRAPH, "a.md", "head/p1",
                    parent_anchor="head", new_hash="h2",
                ),
            ]
        )
        apply(store, cs, files=[FileStat("a.md", 1, 10, "h0")])
        units = store.load_units()
        assert len(units) == 3
        assert units[("a.md", "")].unit_id == "u-doc"
        # parent 链正确
        assert units[("a.md", "head")].parent_id == "u-doc"
        assert units[("a.md", "head/p1")].parent_id == "u-sec"
        assert store.counts()["files"] == 1

    def test_removed_deletes_row(self, store):
        cs1 = ChangeSet(
            added=[
                make_change("u-doc", ChangeKind.ADDED, UnitLevel.DOC, "a.md", "", new_hash="h0"),
                make_change("u-sec", ChangeKind.ADDED, UnitLevel.SECTION, "a.md", "s", new_hash="h1"),
            ]
        )
        apply(store, cs1)
        cs2 = ChangeSet(
            removed=[
                make_change("u-doc", ChangeKind.REMOVED, UnitLevel.DOC, "a.md", "", old_hash="h0"),
                make_change("u-sec", ChangeKind.REMOVED, UnitLevel.SECTION, "a.md", "s", old_hash="h1"),
            ]
        )
        apply(store, cs2, deleted=["a.md"], scan_id="s2")
        assert store.load_units() == {}
        assert store.load_files() == {}

    def test_moved_updates_nk_keeps_id(self, store):
        cs1 = ChangeSet(
            added=[
                make_change("u-doc", ChangeKind.ADDED, UnitLevel.DOC, "a.md", "", new_hash="h0"),
            ]
        )
        apply(store, cs1)
        cs2 = ChangeSet(
            moved=[
                make_change(
                    "u-doc", ChangeKind.MOVED, UnitLevel.DOC, "b.md", "",
                    old_hash="h0", new_hash="h0", reason="file-rename",
                    old_relpath="a.md", old_anchor="",
                ),
            ]
        )
        apply(store, cs2, scan_id="s2")
        units = store.load_units()
        assert len(units) == 1
        row = units[("b.md", "")]
        assert row.unit_id == "u-doc"  # id 保留

    def test_transaction_rollback_on_error(self, store):
        # 两个 added 共用同一 unit_id → 第二条 INSERT 抛 IntegrityError → 整体回滚
        bad = ChangeSet(
            added=[
                make_change("dup", ChangeKind.ADDED, UnitLevel.DOC, "a.md", "", new_hash="h0"),
                make_change("dup", ChangeKind.ADDED, UnitLevel.DOC, "b.md", "", new_hash="h1"),
            ]
        )
        with pytest.raises(sqlite3.IntegrityError):
            apply(store, bad, scan_id="s-bad")
        # 回滚后：a.md 未入库、无扫描记录
        assert store.load_units() == {}
        assert store.last_scan() is None

    def test_changes_recorded(self, store):
        cs = ChangeSet(
            added=[make_change("u-doc", ChangeKind.ADDED, UnitLevel.DOC, "a.md", "", new_hash="h0")]
        )
        apply(store, cs, scan_id="scan-xyz")
        rows = store.iter_changes("scan-xyz")
        assert len(rows) == 1
        assert rows[0]["kind"] == "added"
        scan = store.last_scan()
        assert scan["scan_id"] == "scan-xyz"
        assert scan["status"] == "ok"
