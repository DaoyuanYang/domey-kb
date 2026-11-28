"""五阶段流水线编排：capture → cascade → rebuild → drift → persist。

M1: capture + persist + report；M2: rebuild（kb/rebuild.py 规则/LLM 增量重建）；
M3: cascade 快查（kb/cascade.py 候选桶）+ rebuild 尾 digest 确认重建；
drift(M4) 仍为同名桩 —— 骨架与最终架构同形，后续只填空不重构。
"""

from __future__ import annotations

import json
import os
import time
import uuid
from pathlib import Path

from kb.config import KBConfig
from kb.cascade import execute_digests, plan_cascade
from kb.diff import diff_units
from kb.drift import compute_drift, should_auto_rehash
from kb.models import FileStat, ScanResult
from kb.rebuild import execute_rebuild, plan_rebuild
from kb.report import render_scan, scan_to_json
from kb.scanner import snapshot
from kb.store import Store, now_iso

LOCK_NAME = "scan.lock"
LOCK_MAX_AGE_S = 2 * 3600


class ScanLock:
    """`.kb/scan.lock`：pid + 时间戳，防双 scan 并发；陈旧锁自动清理。"""

    def __init__(self, kb_dir: Path):
        self.path = kb_dir / LOCK_NAME

    def __enter__(self) -> "ScanLock":
        if self.path.exists():
            stale = True
            try:
                data = json.loads(self.path.read_text())
                pid = int(data.get("pid", -1))
                age = time.time() - float(data.get("ts", 0))
                if age < LOCK_MAX_AGE_S and _pid_alive(pid):
                    raise RuntimeError(
                        f"另一扫描正在运行 (pid={pid})，拒绝并发；如确认可删 {self.path}"
                    )
            except (ValueError, json.JSONDecodeError, FileNotFoundError, ProcessLookupError):
                pass  # 陈旧/损坏 → 清理
            if stale:
                self.path.unlink(missing_ok=True)
        # O_EXCL 原子创建
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            raise RuntimeError(f"另一扫描正在运行，拒绝并发；锁: {self.path}")
        with os.fdopen(fd, "w") as f:
            json.dump({"pid": os.getpid(), "ts": time.time()}, f)
        return self

    def __exit__(self, *exc) -> None:
        self.path.unlink(missing_ok=True)


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


class Pipeline:
    def __init__(self, root: Path, cfg: KBConfig, store: Store, llm=None):
        self.root = Path(root)
        self.cfg = cfg
        self.store = store
        self.llm = llm  # M2+ 注入；M1 忽略

    def run(self, trigger: str = "manual", dry_run: bool = False, deep: bool = False) -> ScanResult:
        started_at = now_iso()
        t0 = time.monotonic()
        scan_id = uuid.uuid4().hex

        with ScanLock(self.root / ".kb"):
            try:
                result = self._run_locked(scan_id, trigger, started_at, t0, dry_run, deep)
            except BaseException:
                if not dry_run:
                    try:
                        self.store.conn.execute(
                            "INSERT OR REPLACE INTO scans"
                            " (scan_id, trigger, started_at, finished_at, status, stats)"
                            " VALUES (?,?,?,?,?,?)",
                            (scan_id, trigger, started_at, now_iso(), "failed", "{}"),
                        )
                    except Exception:
                        pass
                raise
        return result

    def _run_locked(self, scan_id, trigger, started_at, t0, dry_run, deep) -> ScanResult:
        # ---- [0] v2 回填状态机：flag=1 → 本轮强制 deep（回填不走 diff） ----
        backfill = self.store.get_meta("content_backfill") == "1"
        if backfill:
            deep = True

        # ---- [1] capture ----
        t_capture = time.monotonic()
        old_files = self.store.load_files()
        old_units = self.store.load_units()
        snap = snapshot(self.root, self.cfg, old_files, old_units, deep=deep)
        cs = diff_units(old_units, snap, files_state_keys=set(old_files))
        capture_ms = int((time.monotonic() - t_capture) * 1000)

        # ---- [2] cascade（M3：快查 —— 候选桶保守超集） ----
        t_cascade = time.monotonic()
        cascade_plan = plan_cascade(self.store, cs, self.cfg)
        invalidations = sorted(cascade_plan.candidate_buckets)
        cascade_ms = int((time.monotonic() - t_cascade) * 1000)

        # ---- [3] rebuild（M2：summary/assign 增量重建；M3 尾：digest 确认重建；
        #            M4：auto_rehash opt-in 全量重归类） ----
        t_rebuild = time.monotonic()
        plan = plan_rebuild(store=self.store, changes=cs, cfg=self.cfg, llm=self.llm)
        outcome = execute_rebuild(
            plan, self.store, self.cfg, self.llm, dry_run=dry_run
        )
        auto_rehash = False
        auto_moved = 0
        if not dry_run and should_auto_rehash(self.store, self.cfg, self.llm):
            from kb.rehash import reclassify_docs

            # 排除本轮内容已变/已归类的 doc（它们走增量路径，DB 内容还是旧的）
            exclude = {ar["unit_id"] for ar in outcome.assignment_rows} | {
                c.unit_id for c in cs.added + cs.changed + cs.moved
                if c.level.value == "doc"
            }
            rh = reclassify_docs(
                self.store, self.cfg, self.llm,
                exclude_unit_ids=exclude,
                spent_tokens=(
                    outcome.llm_stats.get("tokens_in", 0)
                    + outcome.llm_stats.get("tokens_out", 0)
                ),
            )
            outcome.product_rows.extend(rh.product_rows)
            outcome.assignment_rows.extend(rh.assignment_rows)
            outcome.rebuilt.extend(rh.rebuilt)
            outcome.pending += rh.pending
            for k in ("calls", "cache_hits", "tokens_in", "tokens_out",
                      "ms", "degraded"):
                outcome.llm_stats[k] = (
                    outcome.llm_stats.get(k, 0) + rh.llm_stats.get(k, 0)
                )
            outcome.llm_stats["budget_hit"] = bool(
                outcome.llm_stats.get("budget_hit")
                or rh.llm_stats.get("budget_hit")
            )
            assignment_deletes = rh.assignment_deletes
            auto_rehash = True
            auto_moved = rh.moved
        else:
            assignment_deletes = []
        digest_outcome = execute_digests(
            self.store, self.cfg, self.llm, cs,
            staged_assignment_rows=outcome.assignment_rows,
            staged_product_rows=outcome.product_rows,
            spent_tokens=(
                outcome.llm_stats.get("tokens_in", 0)
                + outcome.llm_stats.get("tokens_out", 0)
            ),
            dry_run=dry_run,
        )
        rebuilt = outcome.rebuilt + digest_outcome.rebuilt
        llm_stats = {
            k: outcome.llm_stats.get(k, 0) + digest_outcome.llm_stats.get(k, 0)
            for k in ("calls", "cache_hits", "tokens_in", "tokens_out",
                      "ms", "degraded")
        }
        llm_stats["budget_hit"] = bool(
            outcome.llm_stats.get("budget_hit")
            or digest_outcome.llm_stats.get("budget_hit")
        )
        pending = (outcome.pending or 0) + (digest_outcome.pending or 0)
        rebuild_ms = int((time.monotonic() - t_rebuild) * 1000)

        # ---- [4] drift（M4：漂移度量 + rehash 排期） ----
        t_drift = time.monotonic()
        drift_result = compute_drift(self.store, cs, self.cfg, outcome.assignment_rows)
        drift = drift_result.to_dict()
        meta_updates: dict[str, str] = {"assign_churn": str(drift_result.churn)}
        if drift_result.scheduled and not auto_rehash:
            meta_updates["rehash_pending"] = "1"
        if auto_rehash:
            # rehash 已把归类重新落定 → 计数清零、出队
            meta_updates.update({
                "assign_churn": "0",
                "rehash_pending": "0",
                "last_rehash_at": now_iso(),
            })
        drift_ms = int((time.monotonic() - t_drift) * 1000)

        # ---- [5] persist ----
        t_persist = time.monotonic()
        file_rows = [
            FileStat(
                relpath=rel,
                mtime_ns=snap.file_stats[rel][0],
                size=snap.file_stats[rel][1],
                content_hash=snap.doc_hash[rel],
                last_scanned_at=started_at,
            )
            for rel in sorted(snap.on_disk)
            if rel in snap.doc_hash
        ]
        deleted_paths = sorted(
            set(old_files) - snap.on_disk - set(snap.skipped)
        )
        stats = {
            "files_on_disk": len(snap.on_disk),
            "files_read": len(snap.read_files),
            "files_fast": len(snap.fast_files),
            "files_skipped": dict(snap.skipped),
            "files_deleted": len(deleted_paths),
            "units_total": len(snap.units),
            "changes": cs.counts(),
            "invalidations": len(invalidations),
            "rebuilt": len(rebuilt),
            "drift": drift,
            "rehash": {"auto": auto_rehash, "moved": auto_moved}
            if auto_rehash else None,
            "pending": pending or None,
            "llm": llm_stats,
            "backfill": backfill,
            # stages_ms 先 finalize 再 persist（否则 DB 里存的是 {}）；
            # persist/total 两条在落盘后补 UPDATE
            "stages_ms": {
                "capture": capture_ms,
                "cascade": cascade_ms,
                "rebuild": rebuild_ms,
                "drift": drift_ms,
                "persist": 0,
                "total": 0,
            },
        }
        finished_at = now_iso()
        if not dry_run:
            self.store.apply_scan(
                scan_id=scan_id,
                trigger=trigger,
                started_at=started_at,
                finished_at=finished_at,
                stats=stats,
                changes=cs,
                file_rows=file_rows,
                deleted_paths=deleted_paths,
                snapshot_units=snap.units,
                backfill=backfill,
                product_rows=outcome.product_rows + digest_outcome.product_rows,
                product_deletes=outcome.delete_derived + digest_outcome.deleted,
                assignment_rows=outcome.assignment_rows,
                assignment_deletes=assignment_deletes,
                dependency_rows=digest_outcome.dependency_rows,
                dependency_deletes=digest_outcome.dependency_deletes,
                meta_updates=meta_updates,
            )
        persist_ms = int((time.monotonic() - t_persist) * 1000)
        stats["stages_ms"]["persist"] = persist_ms
        stats["stages_ms"]["total"] = int((time.monotonic() - t0) * 1000)
        if not dry_run:
            # 轻量补记：persist_ms / total 在 commit 后才知道
            self.store.conn.execute(
                "UPDATE scans SET stats=? WHERE scan_id=?",
                (json.dumps(stats, ensure_ascii=False), scan_id),
            )

        return ScanResult(
            scan_id=scan_id,
            trigger=trigger,
            status="ok",
            started_at=started_at,
            finished_at=finished_at,
            stats=stats,
            changes=cs,
        )


def render(result: ScanResult) -> str:
    return render_scan(
        {
            "scan_id": result.scan_id,
            "trigger": result.trigger,
            "status": result.status,
            "started_at": result.started_at,
            "finished_at": result.finished_at,
            "stats": result.stats,
        },
        _change_rows(result),
        counts=result.stats.get("units_total"),
    )


def to_json(result: ScanResult) -> dict:
    return scan_to_json(
        {
            "scan_id": result.scan_id,
            "trigger": result.trigger,
            "status": result.status,
            "started_at": result.started_at,
            "finished_at": result.finished_at,
            "stats": result.stats,
        },
        _change_rows(result),
        counts=result.stats.get("units_total"),
    )


def _change_rows(result: ScanResult) -> list[dict]:
    rows = []
    for c in result.changes.all_changes():
        rows.append(
            {
                "unit_id": c.unit_id,
                "kind": c.kind.value,
                "level": c.level.value,
                "relpath": c.relpath,
                "anchor_path": c.anchor_path,
                "old_hash": c.old_hash,
                "new_hash": c.new_hash,
                "reason": c.reason,
                "leaf": c.leaf,
            }
        )
    return rows
