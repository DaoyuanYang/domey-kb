"""文件遍历 + stat 快路径：当前事实快照。

快路径：(mtime_ns, size) 与 files 表一致 → 直接复用 DB 中该文件的单元指纹，
不读盘不重 hash —— 这是「编辑成本只与改动量有关」的第一道杠杆。
`--deep` 强制全量重读（mtime 不可靠的兜底）。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from kb.chunker import chunk_document
from kb.config import KBConfig
from kb.hasher import content_hash, normalize_text
from kb.models import CurrentUnit, FileStat, UnitRow

INCLUDE_SUFFIXES = (".md", ".markdown")


@dataclass
class ScanSnapshot:
    """一轮扫描得到的当前事实。"""

    units: dict[tuple[str, str], CurrentUnit] = field(default_factory=dict)
    on_disk: set[str] = field(default_factory=set)   # 参与对账的文件（read + fast）
    read_files: set[str] = field(default_factory=set)
    fast_files: set[str] = field(default_factory=set)
    skipped: dict[str, str] = field(default_factory=dict)  # relpath -> reason
    doc_hash: dict[str, str] = field(default_factory=dict)  # relpath -> doc 单元 hash
    file_stats: dict[str, tuple[int, int]] = field(default_factory=dict)  # relpath -> (mtime_ns, size)


def _is_excluded(relpath: str, cfg: KBConfig) -> bool:
    parts = relpath.split("/")
    for part in parts:
        if part.startswith("."):
            return True
        if part in cfg.exclude_segments:
            return True
    return False


def iter_md_files(root: Path, cfg: KBConfig) -> list[str]:
    """返回应纳入扫描的相对路径列表（排序、确定性）。"""
    found: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames.sort()
        filenames.sort()
        rel_dir = os.path.relpath(dirpath, root)
        rel_dir = "" if rel_dir == "." else rel_dir.replace(os.sep, "/")
        # 剪枝
        keep = []
        for d in dirnames:
            rel = f"{rel_dir}/{d}" if rel_dir else d
            if not _is_excluded(rel, cfg):
                keep.append(d)
        dirnames[:] = keep
        for name in filenames:
            rel = f"{rel_dir}/{name}" if rel_dir else name
            if _is_excluded(rel, cfg):
                continue
            if not name.lower().endswith(INCLUDE_SUFFIXES):
                continue
            found.append(rel)
    found.sort()
    return found


def _row_to_current(row: UnitRow) -> CurrentUnit:
    return CurrentUnit(
        level=row.level,
        relpath=row.relpath,
        anchor_path=row.anchor_path,
        parent_anchor="",  # 快路径不需要（无变更、不入库）
        ordinal=row.ordinal,
        heading=row.heading,
        content_hash=row.content_hash,
        preview=row.preview or "",
        content=row.content,
    )


def snapshot(
    root: Path,
    cfg: KBConfig,
    files_state: dict[str, FileStat],
    units: dict[tuple[str, str], UnitRow],
    deep: bool = False,
) -> ScanSnapshot:
    snap = ScanSnapshot()
    units_by_path: dict[str, list[UnitRow]] = {}
    for row in units.values():
        units_by_path.setdefault(row.relpath, []).append(row)

    for rel in iter_md_files(root, cfg):
        path = root / rel
        if path.is_symlink():
            snap.skipped[rel] = "symlink"
            continue
        try:
            st = path.stat()
        except OSError:
            snap.skipped[rel] = "stat-failed"
            continue

        snap.file_stats[rel] = (st.st_mtime_ns, st.st_size)
        known = files_state.get(rel)
        fast_ok = (
            not deep
            and known is not None
            and known.mtime_ns == st.st_mtime_ns
            and known.size == st.st_size
            and rel in units_by_path
        )
        if fast_ok:
            # stat 未变 → 复用 DB 指纹
            for row in units_by_path[rel]:
                snap.units[row.natural_key] = _row_to_current(row)
            snap.on_disk.add(rel)
            snap.fast_files.add(rel)
            doc = units_by_path[rel]
            doc_row = next((r for r in doc if r.level.value == "doc"), None)
            if doc_row:
                snap.doc_hash[rel] = doc_row.content_hash
            continue

        # 需要读盘
        if st.st_size > cfg.max_file_bytes:
            snap.skipped[rel] = "too-large"
            continue
        try:
            raw = path.read_bytes()
        except OSError:
            snap.skipped[rel] = "read-failed"
            continue
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            snap.skipped[rel] = "encoding"
            continue

        norm = normalize_text(text)
        doc_units = 0
        for draft in chunk_document(rel, norm):
            h = content_hash(draft.text)
            snap.units[draft.natural_key] = CurrentUnit(
                level=draft.level,
                relpath=draft.relpath,
                anchor_path=draft.anchor_path,
                parent_anchor=draft.parent_anchor,
                ordinal=draft.ordinal,
                heading=draft.heading,
                content_hash=h,
                preview=norm[:160] if draft.level.value == "doc" else draft.text[:160],
                content=draft.text,
            )
            if draft.level.value == "doc":
                snap.doc_hash[rel] = h
                doc_units += 1
        snap.on_disk.add(rel)
        snap.read_files.add(rel)

    return snap
