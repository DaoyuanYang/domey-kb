"""watch：变更检测、去抖扫描、通知、锁冲突重试、serve 状态联动。"""

from __future__ import annotations

import time
from pathlib import Path

from kb.config import KBConfig, load_config
from kb.pipeline import Pipeline, ScanLock
from kb.server import KBServer
from kb.store import Store
from kb.watch import Watcher
from conftest import write_files
import threading
import urllib.request
import json


def setup_kb(root: Path) -> None:
    (root / ".kb").mkdir(exist_ok=True)
    with Store(root / ".kb" / "index.db") as store:
        store.ensure_schema()
    write_files(root, {"a.md": "# A\n\n初始内容\n"})
    with Store(root / ".kb" / "index.db") as store:
        Pipeline(root, load_config(root), store).run(trigger="manual")


def make_watcher(root: Path, recorder: list) -> Watcher:
    return Watcher(
        root, interval_s=0.05, debounce_s=0.05,
        notify=True, notify_fn=lambda msg: recorder.append(msg),
    )


def last_trigger(root: Path) -> str | None:
    with Store(root / ".kb" / "index.db") as store:
        row = store.last_scan()
        return row["trigger"] if row else None


def test_baseline_then_change_scans(tmp_path):
    setup_kb(tmp_path)
    recorder: list = []
    w = make_watcher(tmp_path, recorder)

    assert w.poll_once() is False  # 建基线，不扫描
    assert last_trigger(tmp_path) == "manual"

    write_files(tmp_path, {"a.md": "# A\n\n改过的内容\n"})
    assert w.poll_once() is True
    assert last_trigger(tmp_path) == "watch"
    assert len(recorder) == 1
    assert "修改" in recorder[0] and "a.md" in recorder[0]
    state = w.state()
    assert state["scans_run"] == 1
    assert state["notifications_sent"] == 1
    assert state["last_change_at"] is not None


def test_no_change_no_scan(tmp_path):
    setup_kb(tmp_path)
    recorder: list = []
    w = make_watcher(tmp_path, recorder)
    w.poll_once()
    assert w.poll_once() is False
    assert w.poll_once() is False
    assert last_trigger(tmp_path) == "manual"
    assert recorder == []


def test_lock_conflict_skips_then_retries(tmp_path):
    setup_kb(tmp_path)
    recorder: list = []
    w = make_watcher(tmp_path, recorder)
    w.poll_once()

    write_files(tmp_path, {"a.md": "# A\n\n锁冲突中的修改\n"})
    with ScanLock(tmp_path / ".kb"):
        assert w.poll_once() is False  # 持锁 → 跳过
        assert last_trigger(tmp_path) == "manual"
    # 释放后重试成功（基线未更新，变化仍在）
    assert w.poll_once() is True
    assert last_trigger(tmp_path) == "watch"


def test_debounce_merges_bursts(tmp_path):
    """去抖窗口内的连环写入合并成一轮扫描。"""
    setup_kb(tmp_path)
    recorder: list = []
    w = Watcher(
        tmp_path, interval_s=0.05, debounce_s=0.2,
        notify=True, notify_fn=lambda m: recorder.append(m),
    )
    w.poll_once()
    # 快速连写 3 次（均在去抖窗口内）
    for i in range(3):
        write_files(tmp_path, {"a.md": f"# A\n\n第 {i} 次写入\n"})
        time.sleep(0.03)
    assert w.poll_once() is True
    # 只扫了一轮
    assert w.state()["scans_run"] == 1
    assert len(recorder) == 1


def test_background_loop_detects_change(tmp_path):
    setup_kb(tmp_path)
    recorder: list = []
    w = make_watcher(tmp_path, recorder)
    w.start_background()
    try:
        deadline = time.monotonic() + 2
        while not w._initialized and time.monotonic() < deadline:
            time.sleep(0.01)
        assert w._initialized
        write_files(tmp_path, {"b.md": "# B\n\n后台发现的新文件\n"})
        deadline = time.monotonic() + 3
        while w.state()["scans_run"] == 0 and time.monotonic() < deadline:
            time.sleep(0.02)
        assert w.state()["scans_run"] >= 1
        assert last_trigger(tmp_path) == "watch"
        assert recorder and "b.md" in recorder[0]
    finally:
        w.stop()


def test_serve_status_reports_watch(tmp_path):
    setup_kb(tmp_path)
    recorder: list = []
    w = make_watcher(tmp_path, recorder)
    ks = KBServer(tmp_path, port=0, watcher=w)
    ks.ensure_ready()
    httpd = ks.build()
    threading.Thread(
        target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    ).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        with urllib.request.urlopen(base + "/api/status", timeout=5) as resp:
            data = json.loads(resp.read().decode())
        watch = data["capabilities"]["watch"]
        assert watch["enabled"] is True
        assert watch["interval_s"] == 0.05
    finally:
        httpd.shutdown()
        httpd.server_close()
        w.stop()
