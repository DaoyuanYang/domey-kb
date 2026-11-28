"""SQLite 索引存储：六张表、事务落盘、扫描流水。

索引是缓存不是事实源 —— 只写 `<root>/.kb/index.db`，知识 md 永远只读；
整个 `.kb/` 可删除后由 `kb reindex` 完整重建。
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from kb.models import (
    LEVEL_ORDER,
    Change,
    ChangeSet,
    FileStat,
    UnitLevel,
    UnitRow,
)

SCHEMA_VERSION = 2

DDL_CORE = """
CREATE TABLE IF NOT EXISTS files (
  relpath         TEXT PRIMARY KEY,
  mtime_ns        INTEGER NOT NULL,
  size            INTEGER NOT NULL,
  content_hash    TEXT NOT NULL,
  last_scanned_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS units (
  unit_id       TEXT PRIMARY KEY,
  level         TEXT NOT NULL CHECK (level IN ('doc','section','paragraph')),
  relpath       TEXT NOT NULL,
  anchor_path   TEXT NOT NULL,
  parent_id     TEXT REFERENCES units(unit_id) ON DELETE CASCADE,
  ordinal       INTEGER NOT NULL,
  heading       TEXT,
  content_hash  TEXT NOT NULL,
  preview       TEXT,
  first_seen_at TEXT NOT NULL,
  last_seen_at  TEXT NOT NULL,
  content       TEXT,
  UNIQUE (relpath, anchor_path)
);
CREATE INDEX IF NOT EXISTS idx_units_hash ON units(content_hash);
CREATE INDEX IF NOT EXISTS idx_units_parent ON units(parent_id);

CREATE TABLE IF NOT EXISTS assignments (
  unit_id     TEXT PRIMARY KEY REFERENCES units(unit_id) ON DELETE CASCADE,
  bucket      TEXT NOT NULL,
  method      TEXT NOT NULL CHECK (method IN ('rule','llm','manual')),
  source_hash TEXT NOT NULL,
  updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS dependencies (
  derived_id    TEXT NOT NULL,
  upstream_id   TEXT NOT NULL,
  upstream_hash TEXT NOT NULL,
  PRIMARY KEY (derived_id, upstream_id)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS products (
  derived_id     TEXT PRIMARY KEY,
  kind           TEXT NOT NULL,
  target         TEXT NOT NULL,
  derived_hash   TEXT NOT NULL,
  payload        TEXT NOT NULL,
  provider       TEXT,
  prompt_version TEXT,
  model          TEXT,
  tokens_in      INTEGER,
  tokens_out     INTEGER,
  degraded       INTEGER NOT NULL DEFAULT 0,
  created_at     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_products_derived_hash ON products(derived_hash);

CREATE TABLE IF NOT EXISTS scans (
  scan_id     TEXT PRIMARY KEY,
  trigger     TEXT NOT NULL,
  started_at  TEXT NOT NULL,
  finished_at TEXT,
  status      TEXT NOT NULL,
  stats       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS changes (
  scan_id     TEXT NOT NULL REFERENCES scans(scan_id) ON DELETE CASCADE,
  unit_id     TEXT NOT NULL,
  kind        TEXT NOT NULL CHECK (kind IN ('added','changed','removed','moved')),
  level       TEXT NOT NULL,
  relpath     TEXT NOT NULL,
  anchor_path TEXT NOT NULL,
  old_hash    TEXT,
  new_hash    TEXT,
  reason      TEXT NOT NULL,
  PRIMARY KEY (scan_id, unit_id)
);
"""

# schema v2 增量：meta 元数据 + 外部内容 FTS5（trigram 中文可用；
# <3 字查询由 search 层走 LIKE 兜底）+ 三触发器随 persist 同步
DDL_V2 = """
CREATE TABLE IF NOT EXISTS meta (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

CREATE VIRTUAL TABLE IF NOT EXISTS units_fts USING fts5(
  relpath, heading, content,
  content='units', content_rowid='rowid',
  tokenize="trigram remove_diacritics 2"
);

CREATE TRIGGER IF NOT EXISTS units_ai AFTER INSERT ON units BEGIN
  INSERT INTO units_fts(rowid, relpath, heading, content)
  VALUES (new.rowid, new.relpath, new.heading, new.content);
END;
CREATE TRIGGER IF NOT EXISTS units_ad AFTER DELETE ON units BEGIN
  INSERT INTO units_fts(units_fts, rowid, relpath, heading, content)
  VALUES ('delete', old.rowid, old.relpath, old.heading, old.content);
END;
CREATE TRIGGER IF NOT EXISTS units_au AFTER UPDATE ON units BEGIN
  INSERT INTO units_fts(units_fts, rowid, relpath, heading, content)
  VALUES ('delete', old.rowid, old.relpath, old.heading, old.content);
  INSERT INTO units_fts(rowid, relpath, heading, content)
  VALUES (new.rowid, new.relpath, new.heading, new.content);
END;
"""

DDL = DDL_CORE + DDL_V2


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


class Store:
    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.conn = sqlite3.connect(str(self.db_path), isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # ------------------------------------------------------------ schema

    def ensure_schema(self) -> None:
        version = self.conn.execute("PRAGMA user_version").fetchone()[0]
        if version == 0:
            # 新库：直接落 v2 全量（无需回填）
            self.conn.executescript(DDL)
            self.conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            return
        if version == 1:
            self._migrate_v1_to_v2()
            return
        # version >= 2：幂等兜底（列/表/触发器缺失时补齐）
        self.conn.executescript(DDL)
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(units)")}
        if "content" not in cols:
            self.conn.execute("ALTER TABLE units ADD COLUMN content TEXT")
        self.conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")

    def _migrate_v1_to_v2(self) -> None:
        """v1 → v2：加 content 列 + meta + FTS + 触发器，置回填 flag。

        各步幂等（IF NOT EXISTS / 条件 ALTER），且 flag 先于 user_version 写入：
        中断后 version 仍为 1 → 下次 ensure_schema 安全重跑。
        """
        conn = self.conn
        cols = {r[1] for r in conn.execute("PRAGMA table_info(units)")}
        if "content" not in cols:
            conn.execute("ALTER TABLE units ADD COLUMN content TEXT")
        # 含触发器（内部有分号），必须走 executescript；各句均 IF NOT EXISTS
        conn.executescript(DDL_V2)
        # 关键：外部内容 FTS 必须先 rebuild 填入存量行 —— 否则首行 UPDATE 的
        # 触发器对「未索引过的 rowid」执行 delete 命令会报 database malformed
        conn.execute("INSERT INTO units_fts(units_fts) VALUES('rebuild')")
        conn.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES ('content_backfill','1')"
        )
        conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")

    # ------------------------------------------------------------ meta

    def get_meta(self, key: str) -> str | None:
        row = self.conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    def set_meta(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES (?,?)", (key, value)
        )

    # ------------------------------------------------------------ 读

    def load_units(self) -> dict[tuple[str, str], UnitRow]:
        rows = self.conn.execute(
            "SELECT unit_id, level, relpath, anchor_path, parent_id, ordinal,"
            " heading, content_hash, preview, first_seen_at, last_seen_at, content FROM units"
        ).fetchall()
        result: dict[tuple[str, str], UnitRow] = {}
        for r in rows:
            row = UnitRow(
                unit_id=r["unit_id"],
                level=UnitLevel(r["level"]),
                relpath=r["relpath"],
                anchor_path=r["anchor_path"],
                parent_id=r["parent_id"],
                ordinal=r["ordinal"],
                heading=r["heading"],
                content_hash=r["content_hash"],
                preview=r["preview"],
                first_seen_at=r["first_seen_at"],
                last_seen_at=r["last_seen_at"],
                content=r["content"],
            )
            result[row.natural_key] = row
        return result

    def load_files(self) -> dict[str, FileStat]:
        rows = self.conn.execute(
            "SELECT relpath, mtime_ns, size, content_hash, last_scanned_at FROM files"
        ).fetchall()
        return {
            r["relpath"]: FileStat(
                relpath=r["relpath"],
                mtime_ns=r["mtime_ns"],
                size=r["size"],
                content_hash=r["content_hash"],
                last_scanned_at=r["last_scanned_at"],
            )
            for r in rows
        }

    def counts(self) -> dict:
        c = {}
        c["files"] = self.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]
        for level in ("doc", "section", "paragraph"):
            c[f"units_{level}"] = self.conn.execute(
                "SELECT COUNT(*) FROM units WHERE level=?", (level,)
            ).fetchone()[0]
        c["units"] = sum(c[f"units_{l}"] for l in ("doc", "section", "paragraph"))
        c["products"] = self.conn.execute("SELECT COUNT(*) FROM products").fetchone()[0]
        c["assignments"] = self.conn.execute(
            "SELECT COUNT(*) FROM assignments"
        ).fetchone()[0]
        c["scans"] = self.conn.execute("SELECT COUNT(*) FROM scans").fetchone()[0]
        return c

    def last_scan(self) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM scans ORDER BY started_at DESC LIMIT 1"
        ).fetchone()

    def iter_changes(self, scan_id: str) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM changes WHERE scan_id=? ORDER BY relpath, level, anchor_path",
            (scan_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def bucket_view(self) -> list[dict]:
        """桶视图（M2 归属 + M3 digest）：/api/buckets 与 kb export 共用，防两处漂移。"""
        rows = self.conn.execute(
            """
            SELECT a.bucket AS bucket,
                   COUNT(*) AS doc_count,
                   SUM(CASE WHEN a.method='llm' THEN 1 ELSE 0 END) AS n_llm
            FROM assignments a
            JOIN units u ON u.unit_id = a.unit_id
            WHERE u.level='doc'
            GROUP BY a.bucket
            ORDER BY doc_count DESC, a.bucket
            """
        ).fetchall()
        items = []
        for r in rows:
            members = self.conn.execute(
                """
                SELECT u.relpath AS relpath, u.heading AS heading
                FROM assignments a JOIN units u ON u.unit_id = a.unit_id
                WHERE a.bucket=? AND u.level='doc'
                ORDER BY u.relpath
                """,
                (r["bucket"],),
            ).fetchall()
            digest = None
            drow = self.conn.execute(
                "SELECT payload FROM products WHERE kind='digest' AND target=?",
                (r["bucket"],),
            ).fetchone()
            if drow is not None:
                try:
                    digest = json.loads(drow["payload"])
                except json.JSONDecodeError:
                    digest = None
            items.append({
                "bucket": r["bucket"],
                "doc_count": r["doc_count"],
                "method": "llm" if r["n_llm"] == r["doc_count"] else
                          ("rule" if r["n_llm"] == 0 else "mixed"),
                "digest": digest,
                "members": [dict(m) for m in members],
            })
        return items

    # ------------------------------------------------------------ 写

    def apply_scan(
        self,
        scan_id: str,
        trigger: str,
        started_at: str,
        finished_at: str,
        stats: dict,
        changes: ChangeSet,
        file_rows: list[FileStat],
        deleted_paths: list[str],
        snapshot_units: dict | None = None,
        backfill: bool = False,
        product_rows: list[dict] | None = None,
        product_deletes: list[str] | None = None,
        assignment_rows: list[dict] | None = None,
        assignment_deletes: list[str] | None = None,
        meta_updates: dict[str, str] | None = None,
        dependency_rows: list[tuple[str, str, str]] | None = None,
        dependency_deletes: list[str] | None = None,
    ) -> None:
        """单事务落盘：units + files + scans + changes + 派生产物 staged writes。

        staged writes（M2+）：products/assignments/dependencies/meta 与本轮
        units 变更同事务提交 —— 要么整轮生效，要么整轮无痕。
        """
        conn = self.conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            ts = finished_at
            # 1) 删除的单元（先删子后删父也安全：逐条按 id 删）
            for ch in changes.removed:
                conn.execute("DELETE FROM units WHERE unit_id=?", (ch.unit_id,))

            # 2) 更新类（moved/changed），按 doc→section→paragraph、锚深度升序，
            #    保证父先于子，parent_id 能解析到已更新的 nk
            updates = sorted(
                changes.moved + changes.changed,
                key=lambda c: (LEVEL_ORDER[c.level], c.anchor_path.count("/")),
            )
            # 注意：此时 removed 已删，load_units 只含存活行
            nk_to_id = {k: r.unit_id for k, r in self.load_units().items()}
            for ch in updates:
                if ch.kind.value == "moved" and ch.old_relpath is not None:
                    nk_to_id.pop((ch.old_relpath, ch.old_anchor or ""), None)
                parent_id = self._resolve_parent_id(
                    nk_to_id, ch.relpath, ch.parent_anchor, ch.level
                )
                conn.execute(
                    "UPDATE units SET relpath=?, anchor_path=?, parent_id=?,"
                    " ordinal=?, heading=?, content_hash=?, preview=?, last_seen_at=?,"
                    " content=COALESCE(?, content)"
                    " WHERE unit_id=?",
                    (
                        ch.relpath,
                        ch.anchor_path,
                        parent_id,
                        ch.ordinal,
                        ch.heading,
                        ch.new_hash,
                        ch.preview,
                        ts,
                        ch.new_content,
                        ch.unit_id,
                    ),
                )
                nk_to_id[(ch.relpath, ch.anchor_path)] = ch.unit_id

            # 3) 序号静默校正
            for sy in changes.syncs:
                conn.execute(
                    "UPDATE units SET ordinal=?, last_seen_at=? WHERE unit_id=?",
                    (sy.ordinal, ts, sy.unit_id),
                )

            # 4) 新增单元（同样按层级+深度排序）
            adds = sorted(
                changes.added,
                key=lambda c: (LEVEL_ORDER[c.level], c.anchor_path.count("/")),
            )
            for ch in adds:
                parent_id = self._resolve_parent_id(
                    nk_to_id, ch.relpath, ch.parent_anchor, ch.level
                )
                first_seen = ts
                conn.execute(
                    "INSERT INTO units (unit_id, level, relpath, anchor_path, parent_id,"
                    " ordinal, heading, content_hash, preview, first_seen_at, last_seen_at,"
                    " content)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        ch.unit_id,
                        ch.level.value,
                        ch.relpath,
                        ch.anchor_path,
                        parent_id,
                        ch.ordinal,
                        ch.heading,
                        ch.new_hash,
                        ch.preview,
                        first_seen,
                        ts,
                        ch.new_content,
                    ),
                )
                nk_to_id[(ch.relpath, ch.anchor_path)] = ch.unit_id

            # 4b) v2 回填：content 仍为 NULL 的行用本轮快照全文补齐
            #     （回填不走 diff：deep 扫描下未变单元不产生 ChangeSet）
            if backfill and snapshot_units:
                for nk, cu in snapshot_units.items():
                    if not cu.content:
                        continue
                    uid = nk_to_id.get(nk)
                    if uid is None:
                        continue
                    conn.execute(
                        "UPDATE units SET content=? WHERE unit_id=? AND content IS NULL",
                        (cu.content, uid),
                    )
                # 回填完成：清 flag + FTS 全量重建兜底（触发器已同步大部分）
                conn.execute("DELETE FROM meta WHERE key='content_backfill'")
                conn.execute("INSERT INTO units_fts(units_fts) VALUES('rebuild')")

            # 5) 派生产物 staged writes（M2/M3：与 units 变更同事务）
            for did in product_deletes or []:
                conn.execute("DELETE FROM products WHERE derived_id=?", (did,))
            for pr in product_rows or []:
                conn.execute(
                    "INSERT OR REPLACE INTO products (derived_id, kind, target,"
                    " derived_hash, payload, provider, prompt_version, model,"
                    " tokens_in, tokens_out, degraded, created_at)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        pr["derived_id"], pr["kind"], pr["target"],
                        pr["derived_hash"], pr["payload"], pr.get("provider"),
                        pr.get("prompt_version"), pr.get("model"),
                        pr.get("tokens_in"), pr.get("tokens_out"),
                        pr.get("degraded", 0), pr["created_at"],
                    ),
                )
            for uid in assignment_deletes or []:
                conn.execute("DELETE FROM assignments WHERE unit_id=?", (uid,))
            for ar in assignment_rows or []:
                conn.execute(
                    "INSERT OR REPLACE INTO assignments (unit_id, bucket, method,"
                    " source_hash, updated_at) VALUES (?,?,?,?,?)",
                    (
                        ar["unit_id"], ar["bucket"], ar["method"],
                        ar["source_hash"], ar["updated_at"],
                    ),
                )
            for did in dependency_deletes or []:
                conn.execute("DELETE FROM dependencies WHERE derived_id=?", (did,))
            for derived_id, upstream_id, upstream_hash in dependency_rows or []:
                conn.execute(
                    "INSERT OR REPLACE INTO dependencies"
                    " (derived_id, upstream_id, upstream_hash) VALUES (?,?,?)",
                    (derived_id, upstream_id, upstream_hash),
                )
            for k, v in (meta_updates or {}).items():
                conn.execute(
                    "INSERT OR REPLACE INTO meta (key, value) VALUES (?,?)", (k, v)
                )

            # 6) 文件快照
            for fp in deleted_paths:
                conn.execute("DELETE FROM files WHERE relpath=?", (fp,))
            for fr in file_rows:
                conn.execute(
                    "INSERT INTO files (relpath, mtime_ns, size, content_hash, last_scanned_at)"
                    " VALUES (?,?,?,?,?)"
                    " ON CONFLICT(relpath) DO UPDATE SET mtime_ns=excluded.mtime_ns,"
                    " size=excluded.size, content_hash=excluded.content_hash,"
                    " last_scanned_at=excluded.last_scanned_at",
                    (fr.relpath, fr.mtime_ns, fr.size, fr.content_hash, ts),
                )

            # 7) 扫描流水 + 变更明细
            conn.execute(
                "INSERT INTO scans (scan_id, trigger, started_at, finished_at, status, stats)"
                " VALUES (?,?,?,?,?,?)",
                (scan_id, trigger, started_at, finished_at, "ok", json.dumps(stats, ensure_ascii=False)),
            )
            for ch in changes.all_changes():
                conn.execute(
                    "INSERT OR REPLACE INTO changes (scan_id, unit_id, kind, level, relpath,"
                    " anchor_path, old_hash, new_hash, reason) VALUES (?,?,?,?,?,?,?,?,?)",
                    (
                        scan_id,
                        ch.unit_id,
                        ch.kind.value,
                        ch.level.value,
                        ch.relpath,
                        ch.anchor_path,
                        ch.old_hash,
                        ch.new_hash,
                        ch.reason,
                    ),
                )
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise

    @staticmethod
    def _resolve_parent_id(
        nk_to_id: dict[tuple[str, str], str],
        relpath: str,
        parent_anchor: str,
        level: UnitLevel,
    ) -> str | None:
        if level == UnitLevel.DOC:
            return None
        return nk_to_id.get((relpath, parent_anchor))

    # ------------------------------------------------------------ doctor

    def doctor(self, root: Path) -> list[str]:
        problems: list[str] = []
        integrity = self.conn.execute("PRAGMA integrity_check").fetchone()[0]
        if integrity != "ok":
            problems.append(f"integrity_check: {integrity}")
        # 孤儿 parent
        orphans = self.conn.execute(
            "SELECT u.unit_id FROM units u LEFT JOIN units p ON u.parent_id = p.unit_id"
            " WHERE u.parent_id IS NOT NULL AND p.unit_id IS NULL"
        ).fetchall()
        for r in orphans:
            problems.append(f"orphan parent: {r['unit_id']}")
        # 孤儿派生行（M3：assignments / 单元产物 / 依赖上游）
        for r in self.conn.execute(
            "SELECT a.unit_id FROM assignments a"
            " LEFT JOIN units u ON u.unit_id = a.unit_id WHERE u.unit_id IS NULL"
        ).fetchall():
            problems.append(f"orphan assignment: {r['unit_id']}")
        for r in self.conn.execute(
            "SELECT derived_id FROM products WHERE kind IN ('summary','assign')"
            " AND target NOT IN (SELECT unit_id FROM units)"
        ).fetchall():
            problems.append(f"orphan product: {r['derived_id']}")
        for r in self.conn.execute(
            "SELECT DISTINCT upstream_id FROM dependencies"
            " WHERE upstream_id NOT IN (SELECT unit_id FROM units)"
        ).fetchall():
            problems.append(f"orphan dependency: {r['upstream_id']}")
        # db 中文件已不存在
        for relpath in self.load_files():
            if not (root / relpath).is_file():
                problems.append(f"stale file row: {relpath}")
        # v2：content 回填完整性（跳过文件的 NULL 属正常，这里只报回填 flag 残留）
        row = self.conn.execute(
            "SELECT value FROM meta WHERE key='content_backfill'"
        ).fetchone()
        if row and row[0] == "1":
            problems.append("content_backfill 未完成（下次扫描自动补齐）")
        # FTS 行数 vs units 行数（触发器同步的兜底检查）
        try:
            n_units = self.conn.execute("SELECT COUNT(*) FROM units").fetchone()[0]
            n_fts = self.conn.execute("SELECT COUNT(*) FROM units_fts").fetchone()[0]
            if n_fts != n_units:
                problems.append(
                    f"fts 不一致: units={n_units} fts={n_fts}（跑 kb scan 或 reindex 修复）"
                )
        except sqlite3.Error as e:
            problems.append(f"fts 检查失败: {e}")
        return problems
