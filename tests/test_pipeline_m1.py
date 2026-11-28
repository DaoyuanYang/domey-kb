"""M1 流水线集成：幂等、leaf 精度、dry-run、冷重建确定性。"""

from __future__ import annotations

from pathlib import Path

from kb.config import KBConfig, load_config
from kb.models import REASON_ANCESTOR_DIRTY, ChangeKind, UnitLevel
from kb.pipeline import Pipeline
from kb.store import Store
from conftest import write_files


def setup_store(root: Path) -> Store:
    (root / ".kb").mkdir(exist_ok=True)
    store = Store(root / ".kb" / "index.db")
    store.ensure_schema()
    return store


def scan(root: Path, store: Store, **kw):
    cfg = load_config(root) if (root / ".kb" / "config.toml").exists() else KBConfig()
    return Pipeline(root, cfg, store).run(**kw)


def snapshot_pairs(store: Store) -> set[tuple[str, str, str]]:
    """(natural_key, content_hash) 集合 —— 冷重建确定性的比较对象。"""
    return {
        (r.relpath, r.anchor_path, r.content_hash)
        for r in store.load_units().values()
    }


def test_first_scan_all_added(tmp_path):
    write_files(tmp_path, {"a.md": "# A\n\npara\n", "b.md": "# B\n\nx\n"})
    store = setup_store(tmp_path)
    result = scan(tmp_path, store)
    assert not result.changes.is_empty
    assert len(result.changes.added) == len(store.load_units())
    assert result.changes.counts()["leaf"] == 2  # 两个文件各 1 个 doc 根源
    store.close()


def test_idempotent_second_scan(tmp_path):
    write_files(tmp_path, {"a.md": "# A\n\npara one\n\npara two\n"})
    store = setup_store(tmp_path)
    scan(tmp_path, store)
    result = scan(tmp_path, store)
    assert result.changes.is_empty
    assert result.changes.counts()["synced"] == 0
    store.close()


def test_single_paragraph_edit_precision(tmp_path):
    write_files(tmp_path, {
        "a.md": "# A\n\npara one\n\npara two\n",
        "b.md": "# B\n\nkeep me\n",
        "c.md": "# C\n\nalso keep\n",
    })
    store = setup_store(tmp_path)
    scan(tmp_path, store)

    write_files(tmp_path, {"a.md": "# A\n\npara one EDITED\n\npara two\n"})
    result = scan(tmp_path, store)

    all_changes = result.changes.all_changes()
    leaves = [c for c in all_changes if c.leaf]
    assert len(leaves) == 1
    assert leaves[0].level == UnitLevel.PARAGRAPH
    assert leaves[0].kind == ChangeKind.CHANGED
    collateral = [c for c in all_changes if not c.leaf]
    assert {c.level for c in collateral} == {UnitLevel.SECTION, UnitLevel.DOC}
    assert all(c.reason == REASON_ANCESTOR_DIRTY for c in collateral)
    # b/c 文件零变更
    assert all(c.relpath == "a.md" for c in all_changes)
    store.close()


def test_delete_file_all_removed(tmp_path):
    write_files(tmp_path, {"a.md": "# A\n\nx\n", "b.md": "# B\n\ny\n"})
    store = setup_store(tmp_path)
    scan(tmp_path, store)
    (tmp_path / "b.md").unlink()
    result = scan(tmp_path, store)
    assert {c.relpath for c in result.changes.removed} == {"b.md"}
    assert not result.changes.added and not result.changes.changed
    # b 的单元全部出库
    assert all(r.relpath != "a.md" or True for r in store.load_units().values())
    assert {r.relpath for r in store.load_units().values()} == {"a.md"}
    store.close()


def test_rename_keeps_unit_ids(tmp_path):
    write_files(tmp_path, {"old.md": "# T\n\nalpha\n\nbeta\n"})
    store = setup_store(tmp_path)
    scan(tmp_path, store)
    ids_before = {r.unit_id for r in store.load_units().values()}

    (tmp_path / "old.md").rename(tmp_path / "new.md")
    result = scan(tmp_path, store)
    assert len(result.changes.moved) == len(ids_before)
    assert {c.unit_id for c in result.changes.moved} == ids_before
    assert {c.unit_id for c in store.load_units().values()} == ids_before
    assert {r.relpath for r in store.load_units().values()} == {"new.md"}
    store.close()


def test_dry_run_no_persist(tmp_path):
    write_files(tmp_path, {"a.md": "# A\n\nx\n"})
    store = setup_store(tmp_path)
    result = scan(tmp_path, store, dry_run=True)
    assert not result.changes.is_empty  # 算出了变更
    assert store.load_units() == {}  # 但没落盘
    assert store.last_scan() is None
    store.close()


def test_cold_rebuild_deterministic(tmp_path):
    files = {
        "a.md": "---\ntitle: t\n---\n# A\n\npara1\n\n## B\n\n- l1\n- l2\n\n```\ncode\n```\n",
        "b.md": "# B\n\nsecond\n",
    }
    write_files(tmp_path, files)
    store = setup_store(tmp_path)
    scan(tmp_path, store)
    pairs_before = snapshot_pairs(store)
    store.close()

    # 删掉整个 .kb 冷重建
    import shutil
    shutil.rmtree(tmp_path / ".kb")
    store2 = setup_store(tmp_path)
    scan(tmp_path, store2)
    pairs_after = snapshot_pairs(store2)
    assert pairs_before == pairs_after
    store2.close()


def test_touch_mtime_no_change(tmp_path):
    import os
    write_files(tmp_path, {"a.md": "# A\n\nx\n"})
    store = setup_store(tmp_path)
    scan(tmp_path, store)
    # 只改 mtime，不改内容
    os.utime(tmp_path / "a.md", (1_600_000_000, 1_600_000_000))
    result = scan(tmp_path, store)
    assert result.changes.is_empty
    assert result.stats["files_read"] == 1  # 走了读盘但 hash 一致
    store.close()


def test_fast_path_reuses_db(tmp_path):
    write_files(tmp_path, {"a.md": "# A\n\nx\n", "b.md": "# B\n\ny\n"})
    store = setup_store(tmp_path)
    scan(tmp_path, store)
    result = scan(tmp_path, store)
    assert result.stats["files_fast"] == 2
    assert result.stats["files_read"] == 0
    store.close()
