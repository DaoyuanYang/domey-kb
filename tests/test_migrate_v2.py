"""schema v2 迁移：v1 → v2、content 回填状态机、幂等。"""

from __future__ import annotations

from pathlib import Path

from kb.config import KBConfig
from kb.pipeline import Pipeline
from kb.store import Store
from conftest import write_files

# M1 时期的 v1 DDL（无 content / meta / units_fts）
V1_DDL = """
CREATE TABLE files (
  relpath TEXT PRIMARY KEY, mtime_ns INTEGER NOT NULL, size INTEGER NOT NULL,
  content_hash TEXT NOT NULL, last_scanned_at TEXT NOT NULL
);
CREATE TABLE units (
  unit_id TEXT PRIMARY KEY,
  level TEXT NOT NULL CHECK (level IN ('doc','section','paragraph')),
  relpath TEXT NOT NULL, anchor_path TEXT NOT NULL,
  parent_id TEXT REFERENCES units(unit_id) ON DELETE CASCADE,
  ordinal INTEGER NOT NULL, heading TEXT,
  content_hash TEXT NOT NULL, preview TEXT,
  first_seen_at TEXT NOT NULL, last_seen_at TEXT NOT NULL,
  UNIQUE (relpath, anchor_path)
);
CREATE TABLE assignments (
  unit_id TEXT PRIMARY KEY REFERENCES units(unit_id) ON DELETE CASCADE,
  bucket TEXT NOT NULL,
  method TEXT NOT NULL CHECK (method IN ('rule','llm','manual')),
  source_hash TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE dependencies (
  derived_id TEXT NOT NULL, upstream_id TEXT NOT NULL, upstream_hash TEXT NOT NULL,
  PRIMARY KEY (derived_id, upstream_id)
) WITHOUT ROWID;
CREATE TABLE products (
  derived_id TEXT PRIMARY KEY, kind TEXT NOT NULL, target TEXT NOT NULL,
  derived_hash TEXT NOT NULL, payload TEXT NOT NULL,
  provider TEXT, prompt_version TEXT, model TEXT,
  tokens_in INTEGER, tokens_out INTEGER,
  degraded INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL
);
CREATE TABLE scans (
  scan_id TEXT PRIMARY KEY, trigger TEXT NOT NULL, started_at TEXT NOT NULL,
  finished_at TEXT, status TEXT NOT NULL, stats TEXT NOT NULL
);
CREATE TABLE changes (
  scan_id TEXT NOT NULL REFERENCES scans(scan_id) ON DELETE CASCADE,
  unit_id TEXT NOT NULL,
  kind TEXT NOT NULL CHECK (kind IN ('added','changed','removed','moved')),
  level TEXT NOT NULL, relpath TEXT NOT NULL, anchor_path TEXT NOT NULL,
  old_hash TEXT, new_hash TEXT, reason TEXT NOT NULL,
  PRIMARY KEY (scan_id, unit_id)
);
"""


def make_v1_db(path: Path) -> None:
    import sqlite3

    conn = sqlite3.connect(str(path))
    conn.executescript(V1_DDL)
    # 造两行旧数据（content 列不存在 → 迁移后应为 NULL 待回填）
    conn.execute(
        "INSERT INTO units (unit_id, level, relpath, anchor_path, parent_id, ordinal,"
        " heading, content_hash, preview, first_seen_at, last_seen_at)"
        " VALUES ('u-old','doc','old.md','',NULL,0,NULL,'hash-old','prev','t0','t0')"
    )
    conn.execute(
        "INSERT INTO files (relpath, mtime_ns, size, content_hash, last_scanned_at)"
        " VALUES ('old.md', 1, 10, 'hash-old', 't0')"
    )
    conn.execute("PRAGMA user_version=1")
    conn.commit()
    conn.close()


def columns(path: Path, table: str) -> set[str]:
    import sqlite3

    conn = sqlite3.connect(str(path))
    cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
    conn.close()
    return cols


def user_version(path: Path) -> int:
    import sqlite3

    conn = sqlite3.connect(str(path))
    v = conn.execute("PRAGMA user_version").fetchone()[0]
    conn.close()
    return v


def test_v1_to_v2_migration(tmp_path):
    db = tmp_path / "index.db"
    make_v1_db(db)

    store = Store(db)
    store.ensure_schema()

    assert user_version(db) == 2
    assert "content" in columns(db, "units")
    # 回填 flag 已置
    assert store.get_meta("content_backfill") == "1"
    # FTS 表存在
    n = store.conn.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE name='units_fts'"
    ).fetchone()[0]
    assert n == 1
    # 幂等：再 ensure 一次不报错、不重置已完成的回填
    store.conn.execute("DELETE FROM meta WHERE key='content_backfill'")
    store.ensure_schema()  # version=2 → 幂等路径
    assert store.get_meta("content_backfill") is None
    store.close()


def test_backfill_on_next_scan(tmp_path):
    root = tmp_path
    db = root / ".kb" / "index.db"
    (root / ".kb").mkdir()
    make_v1_db(db)
    # 磁盘上放真实文件（old.md 内容变化也没关系——回填走 deep 快照）
    write_files(root, {"old.md": "# Old\n\n回填测试正文\n", "new.md": "# New\n\n新文件\n"})

    store = Store(db)
    store.ensure_schema()
    assert store.get_meta("content_backfill") == "1"

    cfg = KBConfig()
    result = Pipeline(root, cfg, store).run(trigger="manual")

    # flag 已清
    assert store.get_meta("content_backfill") is None
    assert result.stats["backfill"] is True

    units = store.load_units()
    assert len(units) > 0
    # 所有存活单元 content 已回填（旧 old.md 行若被 diff 移除则不在；新行必须有）
    for row in units.values():
        if row.relpath in ("old.md", "new.md"):
            assert row.content, f"{row.natural_key} content 未回填"

    # FTS 可检索（trigram ≥3 字）
    hit = store.conn.execute(
        "SELECT COUNT(*) FROM units_fts WHERE units_fts MATCH '回填测试'"
    ).fetchone()[0]
    assert hit >= 1

    # 二扫：backfill 不再触发（flag 已清）
    result2 = Pipeline(root, cfg, store).run(trigger="manual")
    assert result2.stats["backfill"] is False
    assert result2.changes.is_empty
    store.close()


def test_interrupted_backfill_resumes(tmp_path):
    """flag 残留（模拟回填中断）→ 下次 scan 自动补完并清 flag。"""
    root = tmp_path
    (root / ".kb").mkdir()
    db = root / ".kb" / "index.db"
    write_files(root, {"a.md": "# A\n\n正文内容\n"})

    store = Store(db)
    store.ensure_schema()  # 新库 v2，先扫一遍
    Pipeline(root, KBConfig(), store).run(trigger="manual")

    # 人为把 content 清空 + flag 置回（模拟中断态）
    store.conn.execute("UPDATE units SET content=NULL")
    store.set_meta("content_backfill", "1")

    result = Pipeline(root, KBConfig(), store).run(trigger="manual")
    assert store.get_meta("content_backfill") is None
    assert result.stats["backfill"] is True
    for row in store.load_units().values():
        assert row.content
    store.close()
