"""server：API 契约、安全校验、静态服务（无网络，port 0 + 线程）。"""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import pytest

from kb.config import KBConfig
from kb.pipeline import Pipeline
from kb.server import KBServer
from kb.store import Store
from conftest import write_files


@pytest.fixture
def env(tmp_path: Path):
    root = tmp_path
    (root / ".kb").mkdir()
    store = Store(root / ".kb" / "index.db")
    store.ensure_schema()
    write_files(root, {
        "notes/a.md": "# 快速入门\n\n知识库的快路径让扫描零成本。\n\n## 安装依赖\n\n安装步骤如下。\n",
        "notes/b.md": "# 进阶\n\n问答与语义搜索。\n",
    })
    Pipeline(root, KBConfig(), store).run(trigger="manual")
    store.close()

    ks = KBServer(root, port=0)
    ks.ensure_ready()
    httpd = ks.build()
    thread = threading.Thread(
        target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    )
    thread.start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    yield {"root": root, "base": base, "httpd": httpd, "server": ks}
    httpd.shutdown()
    httpd.server_close()


def get(base: str, path: str, headers: dict | None = None):
    req = urllib.request.Request(base + path, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8")
        try:
            return e.code, json.loads(body)
        except json.JSONDecodeError:
            return e.code, {"raw": body}


def post(base: str, path: str, obj: dict, headers: dict | None = None):
    data = json.dumps(obj).encode("utf-8")
    req = urllib.request.Request(
        base + path, data=data, method="POST",
        headers={"Content-Type": "application/json", **(headers or {})},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8")
        try:
            return e.code, json.loads(body)
        except json.JSONDecodeError:
            return e.code, {"raw": body}


class TestReadOnlyAPI:
    def test_status(self, env):
        status, data = get(env["base"], "/api/status")
        assert status == 200
        assert data["schema_version"] == 2
        assert data["counts"]["files"] == 2
        assert data["capabilities"]["fts5"] is True
        assert data["capabilities"]["fts_tokenizer"] == "trigram"
        assert data["backfill_pending"] is False
        assert data["last_scan"]["status"] == "ok"

    def test_files_and_units(self, env):
        status, files = get(env["base"], "/api/files")
        assert status == 200
        assert files["total"] == 2
        rel = files["items"][0]["relpath"]
        status, units = get(env["base"], f"/api/units?relpath={rel}")
        assert status == 200
        assert units["total"] >= 2
        # 列表不含全文
        assert "content" not in units["items"][0]

    def test_unit_detail_and_breadcrumb(self, env):
        status, units = get(env["base"], "/api/units?relpath=notes/a.md")
        sec = next(u for u in units["items"] if u["level"] == "section")
        status, data = get(env["base"], f"/api/unit?id={sec['unit_id']}")
        assert status == 200
        assert "content" in data["unit"]
        levels = [b["level"] for b in data["breadcrumb"]]
        assert levels[0] == "doc" and "section" in levels
        assert isinstance(data["children"], list)

    def test_unit_not_found(self, env):
        status, data = get(env["base"], "/api/unit?id=nope")
        assert status == 404
        assert data["error"]["code"] == "unit_not_found"

    def test_search_keyword(self, env):
        status, data = get(env["base"], "/api/search?q=" + urllib.parse.quote("快路径"))
        assert status == 200
        assert data["mode_used"] == "keyword"
        assert data["total_estimate"] >= 1
        assert "<mark>" in data["results"][0]["snippet"]

    def test_search_empty_q_400(self, env):
        status, data = get(env["base"], "/api/search?q=")
        assert status == 400
        assert data["error"]["code"] == "invalid_query"

    def test_report_and_scans(self, env):
        status, report = get(env["base"], "/api/report?scan=last")
        assert status == 200
        assert "changes" in report and "stats" in report
        status, scans = get(env["base"], "/api/scans?limit=5")
        assert status == 200
        assert len(scans["items"]) >= 1
        assert isinstance(scans["items"][0]["stats"], dict)


class TestScanWriteEndpoint:
    def test_scan_ok(self, env):
        write_files(env["root"], {"notes/c.md": "# C\n\n新文件内容\n"})
        status, data = post(env["base"], "/api/scan", {"deep": False})
        assert status == 200
        assert any(c["kind"] == "added" for c in data["changes"])

    def test_scan_rejects_foreign_origin(self, env):
        status, data = post(
            env["base"], "/api/scan", {},
            headers={"Origin": "http://evil.example"},
        )
        assert status == 403
        assert data["error"]["code"] == "origin_rejected"

    def test_scan_rejects_bad_host(self, env):
        status, data = post(
            env["base"], "/api/scan", {},
            headers={"Host": "evil.example:80"},
        )
        assert status == 403

    def test_scan_accepts_local_origin(self, env):
        port = env["httpd"].server_address[1]
        status, data = post(
            env["base"], "/api/scan", {},
            headers={"Origin": f"http://127.0.0.1:{port}"},
        )
        assert status == 200


class TestStatic:
    def test_index_served(self, env):
        req = urllib.request.Request(env["base"] + "/")
        with urllib.request.urlopen(req, timeout=5) as resp:
            assert resp.status == 200
            assert b"html" in resp.read().lower()

    def test_path_traversal_blocked(self, env):
        status, _ = get(env["base"], "/assets/../server.py")
        assert status in (404, 400)

    def test_unknown_api_404(self, env):
        status, data = get(env["base"], "/api/nope")
        assert status == 404


class TestNotInitialized:
    def test_status_503(self, tmp_path):
        ks = KBServer(tmp_path, port=0)  # 无 .kb
        httpd = ks.build()
        thread = threading.Thread(
            target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        thread.start()
        base = f"http://127.0.0.1:{httpd.server_address[1]}"
        try:
            status, data = get(base, "/api/status")
            assert status == 503
            assert data["error"]["code"] == "not_initialized"
        finally:
            httpd.shutdown()
            httpd.server_close()
