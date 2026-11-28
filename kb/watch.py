"""文件监听：轮询 stat 快照 → 去抖 → 触发增量扫描 → 通知。

轮询而非 watchdog 第三方：stat 快路径让每次轮询成本接近零，
且跨平台、无额外依赖（INTERACTION.md §4）。
"""

from __future__ import annotations

import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from kb.config import KBConfig, load_config
from kb.pipeline import Pipeline
from kb.scanner import iter_md_files
from kb.store import Store

NOTIFY_TITLE = "domey KB"


def default_notify(message: str) -> None:
    """macOS 系统通知；非 macOS 或失败一律静默（第二通道是 SPA toast）。"""
    if sys.platform != "darwin":
        return
    try:
        esc = message.replace("\\", "\\\\").replace('"', '\\"')
        subprocess.run(
            ["osascript", "-e", f'display notification "{esc}" with title "{NOTIFY_TITLE}"'],
            timeout=5,
            capture_output=True,
            check=False,
        )
    except Exception:  # noqa: BLE001 — 通知失败绝不影响扫描
        pass


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


class Watcher:
    """轮询型监听器。两个宿主：`kb watch`（阻塞）与 `kb serve`（后台线程）。"""

    def __init__(
        self,
        root: Path,
        interval_s: float = 2.0,
        debounce_s: float = 0.5,
        notify: bool = True,
        notify_fn=None,
    ):
        self.root = Path(root)
        self.interval_s = interval_s
        self.debounce_s = debounce_s
        self.notify_enabled = notify
        self._notify_fn = notify_fn or default_notify
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._baseline: dict[str, tuple[int, int]] = {}
        self._last_poll_at: str | None = None
        self._last_change_at: str | None = None
        self._scans_run = 0
        self._notifications_sent = 0
        self._initialized = False

    # ------------------------------------------------------------ 快照

    def _snapshot(self) -> dict[str, tuple[int, int]]:
        """只 stat 不读内容：{relpath: (mtime_ns, size)}。"""
        cfg = load_config(self.root)
        snap: dict[str, tuple[int, int]] = {}
        for rel in iter_md_files(self.root, cfg):
            try:
                st = (self.root / rel).stat()
            except OSError:
                continue
            snap[rel] = (st.st_mtime_ns, st.st_size)
        return snap

    def _delta(self, cur: dict) -> dict:
        """相对基线的 added/changed/removed。"""
        added = {k for k in cur if k not in self._baseline}
        removed = {k for k in self._baseline if k not in cur}
        changed = {
            k for k in cur
            if k in self._baseline and cur[k] != self._baseline[k]
        }
        return {"added": added, "removed": removed, "changed": changed}

    @staticmethod
    def _delta_nonempty(delta: dict) -> bool:
        return bool(delta["added"] or delta["removed"] or delta["changed"])

    # ------------------------------------------------------------ 扫描与通知

    def _run_scan(self):
        kb_dir = self.root / ".kb"
        if not kb_dir.is_dir():
            return None  # 未初始化：静默跳过（serve 启动时已提示）
        try:
            with Store(kb_dir / "index.db") as store:
                store.ensure_schema()
                cfg = load_config(self.root)
                return Pipeline(self.root, cfg, store).run(trigger="watch")
        except RuntimeError as e:
            # ScanLock 冲突（手动 scan 进行中）→ 静默下轮重试，不更新基线
            print(f"[watch] 本轮跳过: {e}", file=sys.stderr)
            return None

    @staticmethod
    def _summarize(result) -> str:
        counts = result.changes.counts()
        leaf_paths = sorted({c.relpath for c in result.changes.all_changes() if c.leaf})
        parts = []
        if counts["added"]:
            parts.append(f"{counts['added']} 新增")
        if counts["changed"]:
            parts.append(f"{counts['changed']} 修改")
        if counts["removed"]:
            parts.append(f"{counts['removed']} 删除")
        if counts["moved"]:
            parts.append(f"{counts['moved']} 移动")
        summary = "、".join(parts) or "有变更"
        tail = ""
        if leaf_paths:
            shown = "、".join(leaf_paths[:2])
            more = " 等" if len(leaf_paths) > 2 else ""
            tail = f" · {shown}{more}"
        return f"{summary}{tail}"

    def _after_scan(self, result) -> None:
        self._scans_run += 1
        if result.changes.is_empty:
            return
        self._last_change_at = _now_iso()
        message = self._summarize(result)
        print(f"[watch] {message}", flush=True)
        if self.notify_enabled:
            self._notify_fn(message)
            self._notifications_sent += 1

    # ------------------------------------------------------------ 主循环

    def poll_once(self) -> bool:
        """单轮：发现变化（含去抖合并）→ 扫描。返回是否执行了扫描。"""
        self._last_poll_at = _now_iso()
        if not self._initialized:
            # 启动基线：不触发扫描
            self._baseline = self._snapshot()
            self._initialized = True
            return False
        cur = self._snapshot()
        delta = self._delta(cur)
        if not self._delta_nonempty(delta):
            return False
        # 去抖：安静 debounce_s 后再扫（把编辑器连环写合并成一轮）。
        # 注意：窗口内判断的是「快照自身是否还在变」，不是与基线的 diff ——
        # 基线在扫描前不更新，用 diff 会永远非空导致死循环。
        if self.debounce_s > 0:
            deadline = time.monotonic() + self.debounce_s
            last_seen = cur
            while time.monotonic() < deadline:
                if self._stop.is_set():
                    return False
                time.sleep(min(0.05, self.debounce_s))
                now_snap = self._snapshot()
                if now_snap != last_seen:
                    last_seen = now_snap
                    deadline = time.monotonic() + self.debounce_s
                cur = now_snap
        result = self._run_scan()
        if result is None:
            return False  # 锁冲突/未初始化：基线不动，下轮重试
        # 扫描成功 → 用磁盘现状重建基线（本轮扫过的内容即现状）
        self._baseline = self._snapshot()
        self._after_scan(result)
        return True

    def run_forever(self) -> None:
        while not self._stop.is_set():
            try:
                self.poll_once()
            except Exception as e:  # noqa: BLE001 — 监听永不崩溃
                print(f"[watch] 异常: {e}", file=sys.stderr)
            self._stop.wait(self.interval_s)

    def start_background(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(
            target=self.run_forever, name="kb-watch", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2)
            self._thread = None

    def state(self) -> dict:
        return {
            "enabled": True,
            "interval_s": self.interval_s,
            "last_poll_at": self._last_poll_at,
            "last_change_at": self._last_change_at,
            "scans_run": self._scans_run,
            "notifications_sent": self._notifications_sent,
        }
