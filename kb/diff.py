"""新旧对账 + reconciler：决定 unit_id 稳定性成败的 5 步配对。

五步（README §2 思想的落地）：
  1. natural_key 精确命中 → hash 同=未变(序号漂移静默同步) / 异=changed(content)
  2. 文件级重命名（全文 hash 同）→ 整文件 moved(file-rename)，id 全保留
  3. 同文件、锚变、内容 hash 同 → moved(anchor-rename)
  4. 同文件、同父/同序号兜底 → changed(ordinal-reconcile)（改标题等）
  5. 剩余 → added / removed
之后两轮标记：先通用 leaf/连带（祖先记 ancestor-dirty），再整文件语义覆盖
（file-add / file-delete / file-rename：doc 是根源，其余单元连带）。
"""

from __future__ import annotations

from kb.hasher import unit_id_for
from kb.models import (
    REASON_ANCHOR_RENAME,
    REASON_ANCESTOR_DIRTY,
    REASON_CONTENT,
    REASON_FILE_ADD,
    REASON_FILE_DELETE,
    REASON_FILE_RENAME,
    REASON_ORDINAL_RECONCILE,
    Change,
    ChangeKind,
    ChangeSet,
    UnitLevel,
    UnitRow,
)
from kb.scanner import ScanSnapshot


def diff_units(
    old: dict[tuple[str, str], UnitRow],
    snap: ScanSnapshot,
    files_state_keys: set[str] | None = None,
) -> ChangeSet:
    cs = ChangeSet(skipped=dict(snap.skipped))
    files_state_keys = files_state_keys if files_state_keys is not None else set()

    # 被跳过的文件：旧行原样保留，完全不参与对账
    old_active = {nk: r for nk, r in old.items() if r.relpath not in snap.skipped}
    new = snap.units

    # 旧侧 parent_id → 行（步骤 4 需要旧 parent 的 anchor）
    old_by_id = {r.unit_id: r for r in old_active.values()}

    def old_parent_anchor(row: UnitRow) -> str:
        if row.parent_id is None:
            return ""
        parent = old_by_id.get(row.parent_id)
        return parent.anchor_path if parent else ""

    matched_old: set[tuple[str, str]] = set()
    matched_new: set[tuple[str, str]] = set()

    # ---- 步骤 1：natural_key 精确命中 ----
    for nk, orow in old_active.items():
        nrow = new.get(nk)
        if nrow is None:
            continue
        matched_old.add(nk)
        matched_new.add(nk)
        if orow.content_hash == nrow.content_hash:
            if orow.ordinal != nrow.ordinal:
                cs.syncs.append(
                    Change(
                        unit_id=orow.unit_id,
                        kind=ChangeKind.CHANGED,
                        level=orow.level,
                        relpath=orow.relpath,
                        anchor_path=orow.anchor_path,
                        parent_anchor=nrow.parent_anchor,
                        ordinal=nrow.ordinal,
                        heading=nrow.heading,
                        preview=nrow.preview,
                        old_hash=orow.content_hash,
                        new_hash=nrow.content_hash,
                    new_content=nrow.content,
                        reason="ordinal-sync",
                    )
                )
        else:
            cs.changed.append(
                Change(
                    unit_id=orow.unit_id,
                    kind=ChangeKind.CHANGED,
                    level=nrow.level,
                    relpath=nrow.relpath,
                    anchor_path=nrow.anchor_path,
                    parent_anchor=nrow.parent_anchor,
                    ordinal=nrow.ordinal,
                    heading=nrow.heading,
                    preview=nrow.preview,
                    old_hash=orow.content_hash,
                    new_hash=nrow.content_hash,
                    new_content=nrow.content,
                    reason=REASON_CONTENT,
                )
            )

    old_only = {nk: r for nk, r in old_active.items() if nk not in matched_old}
    new_only = {nk: r for nk, r in new.items() if nk not in matched_new}

    # ---- 步骤 2：文件级重命名（全文 hash 相同） ----
    old_paths = {nk[0] for nk in old_only}
    new_paths = {nk[0] for nk in new_only}
    old_doc_hash = {
        r.relpath: r.content_hash for r in old_active.values() if r.level == UnitLevel.DOC
    }
    rename_pairs: dict[str, str] = {}  # old_path -> new_path
    for op in sorted(old_paths - new_paths):
        oh = old_doc_hash.get(op)
        if oh is None:
            continue
        for np in sorted(new_paths - old_paths):
            if np == op or np in rename_pairs.values():
                continue
            if snap.doc_hash.get(np) == oh:
                rename_pairs[op] = np
                break

    if rename_pairs:
        for op, np in rename_pairs.items():
            olds = {nk: r for nk, r in old_only.items() if nk[0] == op}
            news = {nk: r for nk, r in new_only.items() if nk[0] == np}
            for (opath, oanchor), orow in olds.items():
                nrow = news.get((np, oanchor))
                if nrow is None:
                    continue
                cs.moved.append(
                    Change(
                        unit_id=orow.unit_id,
                        kind=ChangeKind.MOVED,
                        level=nrow.level,
                        relpath=nrow.relpath,
                        anchor_path=nrow.anchor_path,
                        parent_anchor=nrow.parent_anchor,
                        ordinal=nrow.ordinal,
                        heading=nrow.heading,
                        preview=nrow.preview,
                        old_hash=orow.content_hash,
                        new_hash=nrow.content_hash,
                    new_content=nrow.content,
                        reason=REASON_FILE_RENAME,
                        old_relpath=opath,
                        old_anchor=oanchor,
                    )
                )
                matched_old.add((opath, oanchor))
                matched_new.add((np, oanchor))
        old_only = {nk: r for nk, r in old_only.items() if nk not in matched_old}
        new_only = {nk: r for nk, r in new_only.items() if nk not in matched_new}

    # ---- 步骤 3：同文件 + 内容 hash 同 + 锚变 → moved(anchor-rename) ----
    def _group(pairs: dict, keyfn) -> dict:
        g: dict = {}
        for k, v in pairs.items():
            g.setdefault(keyfn(k, v), []).append((k, v))
        return g

    old_by_content = _group(old_only, lambda k, v: (k[0], v.content_hash))
    new_by_content = _group(new_only, lambda k, v: (k[0], v.content_hash))
    for key, olds in old_by_content.items():
        news = new_by_content.get(key, [])
        if len(olds) == 1 and len(news) == 1:
            (opath, oanchor), orow = olds[0]
            (npath, nanchor), nrow = news[0]
            cs.moved.append(
                Change(
                    unit_id=orow.unit_id,
                    kind=ChangeKind.MOVED,
                    level=nrow.level,
                    relpath=nrow.relpath,
                    anchor_path=nrow.anchor_path,
                    parent_anchor=nrow.parent_anchor,
                    ordinal=nrow.ordinal,
                    heading=nrow.heading,
                    preview=nrow.preview,
                    old_hash=orow.content_hash,
                    new_hash=nrow.content_hash,
                    new_content=nrow.content,
                    reason=REASON_ANCHOR_RENAME,
                    old_relpath=opath,
                    old_anchor=oanchor,
                )
            )
            matched_old.add((opath, oanchor))
            matched_new.add((npath, nanchor))
    old_only = {nk: r for nk, r in old_only.items() if nk not in matched_old}
    new_only = {nk: r for nk, r in new_only.items() if nk not in matched_new}

    # ---- 步骤 4：同文件 + 同父/同序号兜底 → changed(ordinal-reconcile) ----
    def _ordinal_pass(with_parent: bool) -> None:
        nonlocal old_only, new_only

        def okey(k, v):
            base = (k[0], v.level, v.ordinal)
            return base + (old_parent_anchor(v),) if with_parent else base

        def nkey(k, v):
            base = (k[0], v.level, v.ordinal)
            return base + (v.parent_anchor,) if with_parent else base

        og = _group(old_only, okey)
        ng = _group(new_only, nkey)
        for key, olds in og.items():
            news = ng.get(key, [])
            if len(olds) == 1 and len(news) == 1:
                (opath, oanchor), orow = olds[0]
                (npath, nanchor), nrow = news[0]
                cs.changed.append(
                    Change(
                        unit_id=orow.unit_id,
                        kind=ChangeKind.CHANGED,
                        level=nrow.level,
                        relpath=nrow.relpath,
                        anchor_path=nrow.anchor_path,
                        parent_anchor=nrow.parent_anchor,
                        ordinal=nrow.ordinal,
                        heading=nrow.heading,
                        preview=nrow.preview,
                        old_hash=orow.content_hash,
                        new_hash=nrow.content_hash,
                    new_content=nrow.content,
                        reason=REASON_ORDINAL_RECONCILE,
                        old_relpath=opath,
                        old_anchor=oanchor,
                    )
                )
                matched_old.add((opath, oanchor))
                matched_new.add((npath, nanchor))
        old_only = {nk: r for nk, r in old_only.items() if nk not in matched_old}
        new_only = {nk: r for nk, r in new_only.items() if nk not in matched_new}

    _ordinal_pass(with_parent=True)
    _ordinal_pass(with_parent=False)

    # ---- 步骤 5：剩余 → removed / added ----
    for (rel, anchor), orow in old_only.items():
        cs.removed.append(
            Change(
                unit_id=orow.unit_id,
                kind=ChangeKind.REMOVED,
                level=orow.level,
                relpath=orow.relpath,
                anchor_path=orow.anchor_path,
                parent_anchor="",
                ordinal=orow.ordinal,
                heading=orow.heading,
                preview=orow.preview,
                old_hash=orow.content_hash,
                new_hash=None,
                reason=REASON_CONTENT,
            )
        )
    for (rel, anchor), nrow in new_only.items():
        cs.added.append(
            Change(
                unit_id=unit_id_for(nrow.relpath, nrow.anchor_path),
                kind=ChangeKind.ADDED,
                level=nrow.level,
                relpath=nrow.relpath,
                anchor_path=nrow.anchor_path,
                parent_anchor=nrow.parent_anchor,
                ordinal=nrow.ordinal,
                heading=nrow.heading,
                preview=nrow.preview,
                old_hash=None,
                new_hash=nrow.content_hash,
                    new_content=nrow.content,
                reason=REASON_CONTENT,
            )
        )

    # ---- 标记：先通用 leaf，再整文件语义覆盖 ----
    _mark_leaf(cs)
    _mark_file_level(
        cs,
        old_paths_all={r.relpath for r in old_active.values()},
        on_disk=snap.on_disk,
        rename_pairs=rename_pairs,
        files_state_keys=files_state_keys,
    )
    return cs


def _mark_leaf(cs: ChangeSet) -> None:
    """通用规则：有连带变更后代的单元 → leaf=False, reason=ancestor-dirty。"""
    entries = cs.all_changes()
    by_path: dict[str, list[Change]] = {}
    for c in entries:
        by_path.setdefault(c.relpath, []).append(c)

    def has_descendant(c: Change) -> bool:
        for other in by_path.get(c.relpath, []):
            if other is c:
                continue
            if c.level == UnitLevel.DOC:
                return True
            if c.level == UnitLevel.SECTION and other.anchor_path.startswith(
                c.anchor_path + "/"
            ):
                return True
        return False

    for c in entries:
        if has_descendant(c):
            c.leaf = False
            c.reason = REASON_ANCESTOR_DIRTY
        else:
            c.leaf = True


def _mark_file_level(
    cs: ChangeSet,
    old_paths_all: set[str],
    on_disk: set[str],
    rename_pairs: dict[str, str],
    files_state_keys: set[str],
) -> None:
    """整文件新增/删除/重命名：doc 是根源(leaf)，其余单元一律连带。"""
    deleted_files = old_paths_all - on_disk
    added_files = {c.relpath for c in cs.added if c.relpath not in files_state_keys}
    renamed_new = set(rename_pairs.values())

    def _apply(entries: list[Change], relpath: str, doc_reason: str) -> None:
        for c in entries:
            if c.relpath != relpath:
                continue
            if c.level == UnitLevel.DOC:
                c.leaf = True
                c.reason = doc_reason
            else:
                c.leaf = False
                c.reason = REASON_ANCESTOR_DIRTY

    for rel in deleted_files:
        _apply(cs.removed, rel, REASON_FILE_DELETE)
    for rel in added_files:
        _apply(cs.added, rel, REASON_FILE_ADD)
    for rel in renamed_new:
        # 重命名文件内全部是 moved(file-rename)（内容零变化）
        _apply(cs.moved, rel, REASON_FILE_RENAME)
