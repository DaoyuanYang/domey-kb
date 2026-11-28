"""本地 Web 服务：stdlib ThreadingHTTPServer + JSON API + 静态 SPA。

安全（INTERACTION.md §3.10）：
- 只绑 loopback（构造时强制 host ∈ {127.0.0.1, localhost}）
- 写端点校验 Host（防 DNS rebinding）与 Origin（防跨站），非同源 403
- 不发 CORS 头；静态路径规范化防穿越
"""

from __future__ import annotations

import json
import mimetypes
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from kb import __version__
from kb.config import KBConfig, load_config
from kb.pipeline import Pipeline, to_json
from kb.report import scan_to_json
from kb.llm.embeddings import SemanticIndex
from kb.search import InvalidQuery, SearchEngine
from kb.store import Store, now_iso

WEB_ROOT = Path(__file__).parent / "web"
MAX_BODY = 64 * 1024
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


class KBError(Exception):
    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code = code
        self.status = status


class KBServer:
    """应用上下文：持有配置与注入的 provider，供 handler 使用。"""

    def __init__(
        self,
        root: Path,
        host: str = "127.0.0.1",
        port: int = 8765,
        watcher=None,
        llm=None,
        embedding=None,
    ):
        if host not in LOOPBACK_HOSTS:
            raise ValueError(f"只允许绑定 loopback，拒绝 host={host!r}")
        self.root = Path(root).resolve()
        self.host = host
        self.port = port
        self.watcher = watcher
        self.llm = llm            # LLMProvider | None（step 8 注入）
        self.embedding = embedding  # EmbeddingProvider | None（step 7 注入）
        self.cfg: KBConfig = load_config(self.root)
        self._scan_lock = threading.Lock()  # HTTP 扫描串行化

    # ------------------------------------------------------------ 生命周期

    def open_store(self) -> Store:
        kb_dir = self.root / ".kb"
        if not kb_dir.is_dir():
            raise KBError("not_initialized", "未初始化：先运行 `kb init`", 503)
        return Store(kb_dir / "index.db")

    def ensure_ready(self) -> None:
        with self.open_store() as store:
            store.ensure_schema()

    def build(self) -> ThreadingHTTPServer:
        outer = self

        class Handler(BaseHTTPRequestHandler):
            server_version = f"kb/{__version__}"
            timeout = 60

            def log_message(self, *args):  # 静默访问日志
                pass

            def do_GET(self):
                outer._handle(self, "GET")

            def do_POST(self):
                outer._handle(self, "POST")

        httpd = ThreadingHTTPServer((self.host, self.port), Handler)
        httpd.daemon_threads = True
        httpd.kb = self
        return httpd

    def serve_forever(self):
        httpd = self.build()
        actual = httpd.server_address[1]
        print(f"domey KB 已启动: http://{self.host}:{actual}/  (Ctrl-C 退出)")
        if self.watcher is not None:
            print(f"  watch: 已启用（每 {self.watcher.interval_s}s 轮询）")
        try:
            httpd.serve_forever(poll_interval=0.2)
        except KeyboardInterrupt:
            print("\n正在退出…")
        finally:
            if self.watcher is not None:
                self.watcher.stop()
            httpd.server_close()
        return 0

    # ------------------------------------------------------------ 分发

    def _handle(self, h: BaseHTTPRequestHandler, method: str) -> None:
        try:
            parsed = urlparse(h.path)
            path = parsed.path
            if method == "POST":
                self._check_same_origin(h)
            if path.startswith("/api/"):
                self._route_api(h, method, path, parse_qs(parsed.query))
            else:
                if method != "GET":
                    raise KBError("method_not_allowed", "仅支持 GET", 405)
                self._serve_static(h, path)
        except KBError as e:
            self._send_json(h, {"error": {"code": e.code, "message": str(e)}}, e.status)
        except BrokenPipeError:
            pass
        except Exception as e:  # noqa: BLE001 — 顶层收口
            self._send_json(
                h, {"error": {"code": "internal", "message": str(e)}}, 500
            )

    def _route_api(self, h, method, path: str, query: dict) -> None:
        if method == "GET":
            if path == "/api/status":
                return self._api_status(h)
            if path == "/api/files":
                return self._api_files(h, query)
            if path == "/api/units":
                return self._api_units(h, query)
            if path == "/api/unit":
                return self._api_unit(h, query)
            if path == "/api/search":
                return self._api_search(h, query)
            if path == "/api/report":
                return self._api_report(h, query)
            if path == "/api/scans":
                return self._api_scans(h, query)
            if path == "/api/buckets":
                return self._api_buckets(h)
            if path == "/api/cost":
                return self._api_cost(h)
            raise KBError("not_found", f"未知端点 {path}", 404)
        if method == "POST":
            if path == "/api/scan":
                return self._api_scan(h)
            if path == "/api/rehash":
                return self._api_rehash(h)
            if path == "/api/ask":
                return self._api_ask(h)
            raise KBError("not_found", f"未知端点 {path}", 404)
        raise KBError("method_not_allowed", "方法不支持", 405)

    # ------------------------------------------------------------ 安全

    def _check_same_origin(self, h: BaseHTTPRequestHandler) -> None:
        host = (h.headers.get("Host") or "").strip()
        allowed_hosts = {f"{self.host}:{self.port}", f"localhost:{self.port}"}
        # 端口 0（测试）时回填实际端口
        if self.port == 0 and h.server is not None:
            actual = h.server.server_address[1]
            allowed_hosts |= {f"{self.host}:{actual}", f"localhost:{actual}"}
        if host not in allowed_hosts:
            raise KBError("origin_rejected", "Host 校验失败", 403)
        origin = h.headers.get("Origin")
        if origin:
            allowed_origins = {
                f"http://{self.host}:{self.port}",
                f"http://localhost:{self.port}",
            }
            if self.port == 0 and h.server is not None:
                actual = h.server.server_address[1]
                allowed_origins |= {
                    f"http://{self.host}:{actual}",
                    f"http://localhost:{actual}",
                }
            if origin not in allowed_origins:
                raise KBError("origin_rejected", "跨站请求被拒绝", 403)

    # ------------------------------------------------------------ API

    def _api_status(self, h) -> None:
        with self.open_store() as store:
            version = store.conn.execute("PRAGMA user_version").fetchone()[0]
            counts = store.counts()
            last = store.last_scan()
            backfill = store.get_meta("content_backfill") == "1"
            rehash_pending = store.get_meta("rehash_pending") == "1"
            last_rehash_at = store.get_meta("last_rehash_at")
            db_bytes = store.db_path.stat().st_size if store.db_path.exists() else 0
            engine = SearchEngine(store)
            fts = engine.capabilities()

        last_scan = None
        if last is not None:
            last_scan = dict(last)
            try:
                last_scan["stats"] = json.loads(last_scan.get("stats") or "{}")
            except json.JSONDecodeError:
                last_scan["stats"] = {}

        llm_cfg = bool(getattr(self.llm, "configured", False))
        emb_cfg = bool(
            self.embedding is not None
            and getattr(self.embedding, "configured", True)
        )
        watch_state = (
            self.watcher.state()
            if self.watcher is not None
            else {"enabled": False, "interval_s": None,
                  "last_poll_at": None, "last_change_at": None}
        )
        payload = {
            "root": str(self.root),
            "schema_version": version,
            "backfill_pending": backfill,
            "rehash_pending": rehash_pending,
            "last_rehash_at": last_rehash_at,
            "counts": counts,
            "db_bytes": db_bytes,
            "last_scan": last_scan,
            "capabilities": {
                "fts5": fts["fts5"],
                "fts_tokenizer": fts["fts_tokenizer"],
                "llm_configured": llm_cfg,
                "llm_provider": getattr(self.llm, "name", self.cfg.llm_provider),
                "embedding_configured": emb_cfg,
                "embedding_model": getattr(self.embedding, "model", None),
                "watch": watch_state,
            },
            "pending_changes": False,
            "server_time": now_iso(),
        }
        self._send_json(h, payload)

    def _api_files(self, h, query) -> None:
        limit = _int(query, "limit", 100)
        offset = _int(query, "offset", 0)
        prefix = _str(query, "prefix", "")
        with self.open_store() as store:
            where = ""
            params: tuple = ()
            if prefix:
                where = "WHERE f.relpath LIKE ? ESCAPE '\\'"
                params = (prefix.replace("\\", "\\\\") + "%",)
            total = store.conn.execute(
                f"SELECT COUNT(*) FROM files f {where}", params
            ).fetchone()[0]
            rows = store.conn.execute(
                f"""
                SELECT f.relpath, f.last_scanned_at,
                       (SELECT COUNT(*) FROM units u WHERE u.relpath = f.relpath) AS unit_count
                FROM files f {where}
                ORDER BY f.relpath LIMIT ? OFFSET ?
                """,
                (*params, limit, offset),
            ).fetchall()
        self._send_json(h, {
            "total": total,
            "items": [dict(r) for r in rows],
        })

    def _api_units(self, h, query) -> None:
        relpath = _str(query, "relpath", "")
        if not relpath:
            raise KBError("invalid_query", "缺少 relpath", 400)
        limit = _int(query, "limit", 200)
        offset = _int(query, "offset", 0)
        with self.open_store() as store:
            total = store.conn.execute(
                "SELECT COUNT(*) FROM units WHERE relpath=?", (relpath,)
            ).fetchone()[0]
            rows = store.conn.execute(
                """
                SELECT unit_id, level, anchor_path, parent_id, ordinal, heading,
                       content_hash, preview
                FROM units WHERE relpath=?
                ORDER BY CASE level WHEN 'doc' THEN 0 WHEN 'section' THEN 1 ELSE 2 END,
                         ordinal, anchor_path
                LIMIT ? OFFSET ?
                """,
                (relpath, limit, offset),
            ).fetchall()
        self._send_json(h, {"total": total, "items": [dict(r) for r in rows]})

    def _api_unit(self, h, query) -> None:
        unit_id = _str(query, "id", "")
        relpath = _str(query, "relpath", "")
        anchor = _str(query, "anchor", "")
        with self.open_store() as store:
            if unit_id:
                row = store.conn.execute(
                    "SELECT * FROM units WHERE unit_id=?", (unit_id,)
                ).fetchone()
            elif relpath:
                row = store.conn.execute(
                    "SELECT * FROM units WHERE relpath=? AND anchor_path=?",
                    (relpath, anchor),
                ).fetchone()
            else:
                raise KBError("invalid_query", "需要 id 或 relpath+anchor", 400)
            if row is None:
                raise KBError("unit_not_found", "单元不存在", 404)
            unit = dict(row)
            # 摘要产物 + 桶归属（M2）
            summary = None
            prow = store.conn.execute(
                "SELECT payload, provider, prompt_version, model, degraded,"
                " tokens_in, tokens_out FROM products"
                " WHERE derived_id=? AND kind='summary'",
                (f"summary:unit:{row['unit_id']}",),
            ).fetchone()
            if prow is not None:
                try:
                    payload = json.loads(prow["payload"])
                except json.JSONDecodeError:
                    payload = {}
                summary = {
                    "summary": payload.get("summary", ""),
                    "tags": payload.get("tags", []),
                    "method": prow["provider"],
                    "prompt_version": prow["prompt_version"],
                    "model": prow["model"],
                    "degraded": bool(prow["degraded"]),
                    "tokens_in": prow["tokens_in"],
                    "tokens_out": prow["tokens_out"],
                }
            arow = store.conn.execute(
                "SELECT bucket, method, updated_at FROM assignments WHERE unit_id=?",
                (row["unit_id"],),
            ).fetchone()
            assignment = dict(arow) if arow is not None else None
            # 面包屑：沿 parent_id 上溯
            breadcrumb = []
            cursor = row
            guard = 0
            while cursor is not None and guard < 32:
                breadcrumb.append({
                    "unit_id": cursor["unit_id"],
                    "level": cursor["level"],
                    "heading": cursor["heading"],
                    "anchor_path": cursor["anchor_path"],
                })
                pid = cursor["parent_id"]
                cursor = (
                    store.conn.execute(
                        "SELECT * FROM units WHERE unit_id=?", (pid,)
                    ).fetchone()
                    if pid
                    else None
                )
                guard += 1
            breadcrumb.reverse()
            children = store.conn.execute(
                """
                SELECT unit_id, level, anchor_path, ordinal, heading, preview
                FROM units WHERE parent_id=? ORDER BY level, ordinal
                """,
                (row["unit_id"],),
            ).fetchall()
        self._send_json(h, {
            "unit": unit,
            "summary": summary,
            "assignment": assignment,
            "breadcrumb": breadcrumb,
            "children": [dict(c) for c in children],
        })

    def _api_buckets(self, h) -> None:
        """桶视图（M2 归属 + M3 digest）。digest 未生成时为 null。"""
        with self.open_store() as store:
            rows = store.conn.execute(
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
                members = store.conn.execute(
                    """
                    SELECT u.relpath AS relpath, u.heading AS heading
                    FROM assignments a JOIN units u ON u.unit_id = a.unit_id
                    WHERE a.bucket=? AND u.level='doc'
                    ORDER BY u.relpath
                    """,
                    (r["bucket"],),
                ).fetchall()
                digest = None
                drow = store.conn.execute(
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
        self._send_json(h, {"items": items})

    def _api_search(self, h, query) -> None:
        q = _str(query, "q", "")
        mode = _str(query, "mode", "keyword")
        level = _str(query, "level", "") or None
        limit = _int(query, "limit", 20)
        offset = _int(query, "offset", 0)
        with self.open_store() as store:
            engine = SearchEngine(store)
            semantic = (
                SemanticIndex(store, self.embedding)
                if self.embedding is not None
                else None
            )
            try:
                out = engine.search(
                    q, mode=mode, level=level, limit=limit, offset=offset,
                    semantic=semantic,
                )
            except InvalidQuery as e:
                raise KBError("invalid_query", str(e), 400)
        self._send_json(h, out)

    def _api_report(self, h, query) -> None:
        which = _str(query, "scan", "last")
        with self.open_store() as store:
            if which != "last":
                row = store.conn.execute(
                    "SELECT * FROM scans WHERE scan_id=? OR scan_id LIKE ?",
                    (which, which + "%"),
                ).fetchone()
            else:
                row = store.last_scan()
            if row is None:
                raise KBError("scan_not_found", "无扫描记录", 404)
            scan = dict(row)
            changes = store.iter_changes(scan["scan_id"])
            counts = store.counts()["units"]
        self._send_json(h, scan_to_json(scan, changes, counts))

    def _api_scans(self, h, query) -> None:
        limit = _int(query, "limit", 10)
        with self.open_store() as store:
            rows = store.conn.execute(
                "SELECT * FROM scans ORDER BY started_at DESC LIMIT ?", (limit,)
            ).fetchall()
            items = []
            for r in rows:
                item = dict(r)
                try:
                    item["stats"] = json.loads(item.get("stats") or "{}")
                except json.JSONDecodeError:
                    item["stats"] = {}
                items.append(item)
        self._send_json(h, {"items": items})

    def _api_scan(self, h) -> None:
        body = self._read_json(h)
        deep = bool(body.get("deep", False))
        with self._scan_lock:
            with self.open_store() as store:
                store.ensure_schema()
                cfg = load_config(self.root)
                try:
                    result = Pipeline(self.root, cfg, store, llm=self.llm).run(
                        trigger="manual", deep=deep
                    )
                except RuntimeError as e:
                    raise KBError("scan_in_progress", str(e), 409)
        self._send_json(h, to_json(result))

    def _api_cost(self, h) -> None:
        """累计成本（M5）：聚合 scans.stats.llm。"""
        from kb.report import cost_summary

        with self.open_store() as store:
            self._send_json(h, cost_summary(store))

    def _api_rehash(self, h) -> None:
        """全量重归类（M4）。同源校验在 POST 分发层；ScanLock 防并发。"""
        from kb.rehash import run_rehash

        with self._scan_lock:
            with self.open_store() as store:
                store.ensure_schema()
                cfg = load_config(self.root)
                try:
                    result = run_rehash(self.root, cfg, store, self.llm)
                except RuntimeError as e:
                    raise KBError("scan_in_progress", str(e), 409)
        self._send_json(h, result)

    def _api_ask(self, h) -> None:
        from kb.ask import InvalidQuestion, answer_question
        from kb.llm.errors import LLMUnavailable

        body = self._read_json(h)
        question = body.get("question", "")
        try:
            top_k = int(body.get("top_k", 8))
        except (TypeError, ValueError):
            raise KBError("invalid_question", "top_k 必须是整数", 400)
        with self.open_store() as store:
            semantic = (
                SemanticIndex(store, self.embedding)
                if self.embedding is not None
                else None
            )
            try:
                result = answer_question(
                    store, question, llm=self.llm,
                    semantic=semantic, top_k=max(1, min(top_k, 16)),
                )
            except InvalidQuestion as e:
                raise KBError("invalid_question", str(e), 400)
            except LLMUnavailable as e:
                raise KBError("llm_unavailable", str(e), 502)
        self._send_json(h, result)

    # ------------------------------------------------------------ 静态与工具

    def _serve_static(self, h, path: str) -> None:
        if path in ("/", "/index.html"):
            rel = "index.html"
        elif path.startswith("/assets/"):
            rel = path[len("/assets/"):]
        else:
            raise KBError("not_found", "页面不存在", 404)
        target = (WEB_ROOT / rel).resolve()
        if not str(target).startswith(str(WEB_ROOT.resolve())):
            raise KBError("not_found", "页面不存在", 404)
        if not target.is_file():
            raise KBError("not_found", "页面不存在", 404)
        ctype = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        data = target.read_bytes()
        h.send_response(200)
        h.send_header("Content-Type", f"{ctype}; charset=utf-8")
        h.send_header("Content-Length", str(len(data)))
        h.send_header("X-Content-Type-Options", "nosniff")
        h.end_headers()
        h.wfile.write(data)

    def _read_json(self, h) -> dict:
        length = int(h.headers.get("Content-Length") or 0)
        if length > MAX_BODY:
            raise KBError("payload_too_large", "请求体过大", 413)
        raw = h.rfile.read(length) if length else b"{}"
        try:
            data = json.loads(raw.decode("utf-8") or "{}")
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise KBError("invalid_json", "请求体不是合法 JSON", 400)
        if not isinstance(data, dict):
            raise KBError("invalid_json", "请求体必须是对象", 400)
        return data

    @staticmethod
    def _send_json(h, obj, status: int = 200) -> None:
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        h.send_response(status)
        h.send_header("Content-Type", "application/json; charset=utf-8")
        h.send_header("Content-Length", str(len(data)))
        h.send_header("X-Content-Type-Options", "nosniff")
        h.end_headers()
        h.wfile.write(data)


def _str(query: dict, key: str, default: str) -> str:
    vals = query.get(key)
    return vals[0] if vals else default


def _int(query: dict, key: str, default: int) -> int:
    vals = query.get(key)
    if not vals:
        return default
    try:
        return int(vals[0])
    except ValueError:
        raise KBError("invalid_query", f"{key} 必须是整数", 400)
