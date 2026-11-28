"""静态快照导出：`kb export` → 只读站点（GitHub Pages / 任意静态托管）。

产出（out/）：
  index.html        复制 kb/web/index.html + 注入 `window.KB_STATIC={base:"data/"}`
  assets/*          ui.js / views.js / app.js / style.css（相对路径，子路径部署安全）
  data/*.json       status / files / units_by_path / units_full / scans /
                    report_last / buckets / cost [/ qa_examples]

隐私铁律：
  - status 不带 root（也不带任何绝对路径）
  - 导出自检：data/*.json 出现根路径字符串即抛 ExportError（测试双保险）

静态站语义（INTERACTION.md §3.14）：
  - 只读：写端点由前端 staticApi 拒绝；watch / 语义 / LLM 能力位一律关闭
  - 搜索走客户端打分（mode_used="keyword_local"），问答走预生成示例
  - `--regen-examples` 读根目录 qa_questions.json，用注入的 LLM 重新生成
    qa_examples.json（真实 LLM 产物，禁止手写伪造）
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

from kb.report import cost_summary, scan_to_json
from kb.search import SearchEngine
from kb.store import Store, now_iso

WEB_ROOT = Path(__file__).parent / "web"
ASSETS = ("ui.js", "views.js", "app.js", "style.css")
STATIC_INJECT = '<script>window.KB_STATIC={base:"data/"};</script>\n'
QA_QUESTIONS = "qa_questions.json"
QA_EXAMPLES = "qa_examples.json"
UNIT_SUMMARY_PREFIX = "summary:unit:"


class ExportError(Exception):
    """导出失败（未初始化 / regen 缺配置 / 隐私自检失败）。"""


# ------------------------------------------------------------ payload 构建

def _build_status(store: Store) -> dict:
    """与 GET /api/status 同形状，但剥除 root、关闭服务端能力位。"""
    from kb.config import load_config

    version = store.conn.execute("PRAGMA user_version").fetchone()[0]
    counts = store.counts()
    last = store.last_scan()
    backfill = store.get_meta("content_backfill") == "1"
    rehash_pending = store.get_meta("rehash_pending") == "1"
    last_rehash_at = store.get_meta("last_rehash_at")
    db_bytes = store.db_path.stat().st_size if store.db_path.exists() else 0
    fts = SearchEngine(store).capabilities()

    last_scan = None
    if last is not None:
        last_scan = dict(last)
        try:
            last_scan["stats"] = json.loads(last_scan.get("stats") or "{}")
        except json.JSONDecodeError:
            last_scan["stats"] = {}

    # provider 名从配置读（事实），configured 恒 False（静态站无服务端可调）
    try:
        provider = load_config(store.db_path.parent.parent).llm_provider
    except Exception:  # noqa: BLE001 — 配置读不出不影响导出
        provider = None

    return {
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
            "llm_configured": False,
            "llm_provider": provider,
            "embedding_configured": False,
            "embedding_model": None,
            "watch": {"enabled": False, "interval_s": None,
                      "last_poll_at": None, "last_change_at": None},
        },
        "pending_changes": False,
        "static": True,
        "server_time": now_iso(),
    }


def _build_files(store: Store) -> dict:
    rows = store.conn.execute(
        """
        SELECT f.relpath, f.last_scanned_at,
               (SELECT COUNT(*) FROM units u WHERE u.relpath = f.relpath) AS unit_count
        FROM files f ORDER BY f.relpath
        """
    ).fetchall()
    return {"total": len(rows), "items": [dict(r) for r in rows]}


def _build_units(store: Store) -> tuple[dict, dict]:
    """(units_by_path, units_full)。

    units_by_path：按 relpath 分组的列表项（/api/units 同形状）。
    units_full：unit_id → /api/unit 同形状（unit/summary/assignment/breadcrumb/children）。
    """
    rows = store.conn.execute(
        """
        SELECT unit_id, level, relpath, anchor_path, parent_id, ordinal,
               heading, content_hash, preview
        FROM units
        ORDER BY relpath,
                 CASE level WHEN 'doc' THEN 0 WHEN 'section' THEN 1 ELSE 2 END,
                 ordinal, anchor_path
        """
    ).fetchall()
    by_path: dict[str, dict] = {}
    for r in rows:
        d = dict(r)
        rel = d.pop("relpath")
        block = by_path.setdefault(rel, {"total": 0, "items": []})
        block["total"] += 1
        block["items"].append(d)

    full_rows = store.conn.execute("SELECT * FROM units").fetchall()
    by_id = {r["unit_id"]: dict(r) for r in full_rows}

    children_map: dict[str | None, list[dict]] = {}
    for u in by_id.values():
        children_map.setdefault(u["parent_id"], []).append(u)
    level_order = {"doc": 0, "section": 1, "paragraph": 2}
    for lst in children_map.values():
        lst.sort(key=lambda c: (level_order.get(c["level"], 9), c["ordinal"] or 0))

    # 摘要产物批量取（避免逐 unit 查询）
    summaries: dict[str, dict] = {}
    for p in store.conn.execute(
        "SELECT derived_id, payload, provider, prompt_version, model, degraded,"
        " tokens_in, tokens_out FROM products WHERE kind='summary'"
    ).fetchall():
        uid = p["derived_id"][len(UNIT_SUMMARY_PREFIX):]
        try:
            payload = json.loads(p["payload"])
        except json.JSONDecodeError:
            payload = {}
        summaries[uid] = {
            "summary": payload.get("summary", ""),
            "tags": payload.get("tags", []),
            "method": p["provider"],
            "prompt_version": p["prompt_version"],
            "model": p["model"],
            "degraded": bool(p["degraded"]),
            "tokens_in": p["tokens_in"],
            "tokens_out": p["tokens_out"],
        }
    assignments = {
        a["unit_id"]: dict(a)
        for a in store.conn.execute(
            "SELECT unit_id, bucket, method, updated_at FROM assignments"
        ).fetchall()
    }

    def breadcrumb_of(u: dict) -> list[dict]:
        crumbs = []
        cursor = u
        guard = 0
        while cursor is not None and guard < 32:
            crumbs.append({
                "unit_id": cursor["unit_id"],
                "level": cursor["level"],
                "heading": cursor["heading"],
                "anchor_path": cursor["anchor_path"],
            })
            pid = cursor["parent_id"]
            cursor = by_id.get(pid) if pid else None
            guard += 1
        crumbs.reverse()
        return crumbs

    def child_brief(c: dict) -> dict:
        return {k: c[k] for k in
                ("unit_id", "level", "anchor_path", "ordinal", "heading", "preview")}

    units_full = {}
    for uid, u in by_id.items():
        units_full[uid] = {
            "unit": u,
            "summary": summaries.get(uid),
            "assignment": assignments.get(uid),
            "breadcrumb": breadcrumb_of(u),
            "children": [child_brief(c) for c in children_map.get(uid, [])],
        }
    return by_path, units_full


def _build_scans(store: Store, limit: int = 10) -> dict:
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
    return {"items": items}


def _build_report_last(store: Store) -> dict | None:
    last = store.last_scan()
    if last is None:
        return None
    scan = dict(last)
    changes = store.iter_changes(scan["scan_id"])
    counts = store.counts()["units"]
    return scan_to_json(scan, changes, counts)


# ------------------------------------------------------------ regen（真实 LLM）

def _regen_qa_examples(root: Path, llm) -> dict:
    """读 qa_questions.json → answer_question（真实 LLM）→ 写 qa_examples.json。"""
    from kb.ask import answer_question

    if llm is None or not getattr(llm, "configured", False):
        raise ExportError("--regen-examples 需要可用的 LLM（ANTHROPIC_API_KEY）")
    qs_path = root / QA_QUESTIONS
    if not qs_path.is_file():
        raise ExportError(f"缺少 {QA_QUESTIONS}（问题清单，JSON 字符串数组）")
    questions = json.loads(qs_path.read_text(encoding="utf-8"))
    if not isinstance(questions, list) or not questions:
        raise ExportError(f"{QA_QUESTIONS} 必须是非空 JSON 数组")

    store = Store(root / ".kb" / "index.db")
    store.ensure_schema()
    try:
        items = []
        for q in questions:
            res = answer_question(store, str(q), llm=llm, top_k=8)
            if res.get("status") != "ok":
                raise ExportError(f"生成失败（{res.get('status')}）: {q}")
            # sources 去 unit_id：冷重建后 id 会漂，relpath+anchor 才是稳定引用
            sources = [
                {k: s.get(k) for k in
                 ("n", "level", "relpath", "anchor_path", "heading", "snippet")}
                for s in res.get("sources", [])
            ]
            items.append({
                "question": str(q),
                "answer": res["answer"],
                "sources": sources,
                "model": res.get("model"),
                "tokens_in": res.get("tokens_in"),
                "tokens_out": res.get("tokens_out"),
            })
    finally:
        store.close()

    doc = {
        "generated_at": now_iso(),
        "model": items[0]["model"] if items else None,
        "items": items,
    }
    (root / QA_EXAMPLES).write_text(
        json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return doc


# ------------------------------------------------------------ 主入口

def export_site(root: Path, out: Path, regen_examples: bool = False,
                llm=None) -> dict:
    """导出静态快照站。返回统计 {files, units, buckets, scans, examples}。"""
    root = Path(root).resolve()
    out = Path(out)
    kb_dir = root / ".kb"
    if not kb_dir.is_dir():
        raise ExportError("未初始化：先运行 `kb init`")

    if regen_examples:
        _regen_qa_examples(root, llm)

    store = Store(kb_dir / "index.db")
    store.ensure_schema()
    try:
        status = _build_status(store)
        files = _build_files(store)
        units_by_path, units_full = _build_units(store)
        scans = _build_scans(store)
        report_last = _build_report_last(store)
        buckets = {"items": store.bucket_view()}
        cost = cost_summary(store)
    finally:
        store.close()

    # 写盘
    data_dir = out / "data"
    assets_dir = out / "assets"
    data_dir.mkdir(parents=True, exist_ok=True)
    assets_dir.mkdir(parents=True, exist_ok=True)

    payloads = {
        "status.json": status,
        "files.json": files,
        "units_by_path.json": units_by_path,
        "units_full.json": units_full,
        "scans.json": scans,
        "report_last.json": report_last,   # 可为 null（未扫描过）
        "buckets.json": buckets,
        "cost.json": cost,
    }
    for name, obj in payloads.items():
        (data_dir / name).write_text(
            json.dumps(obj, ensure_ascii=False), encoding="utf-8"
        )

    # 预生成问答（存在才拷贝；缺失时静态问答走本地检索降级）
    qa_src = root / QA_EXAMPLES
    examples = 0
    if qa_src.is_file():
        shutil.copyfile(qa_src, data_dir / QA_EXAMPLES)
        try:
            examples = len(json.loads(qa_src.read_text(encoding="utf-8")).get("items", []))
        except (json.JSONDecodeError, AttributeError):
            examples = 0

    # index.html + 注入静态开关；assets 原样复制
    html = (WEB_ROOT / "index.html").read_text(encoding="utf-8")
    if "window.KB_STATIC" not in html:
        marker = '<script src="assets/ui.js">'
        if marker not in html:
            raise ExportError("index.html 缺少 assets/ui.js 引用，无法注入 KB_STATIC")
        html = html.replace(marker, STATIC_INJECT + marker, 1)
    (out / "index.html").write_text(html, encoding="utf-8")
    for a in ASSETS:
        src = WEB_ROOT / a
        if not src.is_file():
            raise ExportError(f"web/{a} 缺失")
        shutil.copyfile(src, assets_dir / a)

    # 隐私自检：任何 data 文件不得出现根路径
    _assert_no_root_leak(data_dir, root)

    return {
        "files": status["counts"]["files"],
        "units": status["counts"]["units"],
        "buckets": len(buckets["items"]),
        "scans": len(scans["items"]),
        "examples": examples,
        "out": str(out),
    }


def _assert_no_root_leak(data_dir: Path, root: Path) -> None:
    needles = {str(root)}
    try:
        needles.add(str(root.resolve()))
    except OSError:  # noqa: BLE001 — resolve 失败用原样字符串
        pass
    for p in sorted(data_dir.glob("*.json")):
        text = p.read_text(encoding="utf-8")
        for n in needles:
            if n and n in text:
                raise ExportError(f"隐私自检失败：{p.name} 含根路径 {n}")
