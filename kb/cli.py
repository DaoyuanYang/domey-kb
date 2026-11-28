"""kb 命令行入口：init / scan / status / report / rehash / doctor / watch / embed / serve / export。"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from kb import __version__
from kb.config import default_config_toml, load_config
from kb.pipeline import Pipeline, render, to_json
from kb.report import render_scan, scan_to_json
from kb.store import Store


class KBError(Exception):
    """用户可见的业务错误：打印后退出码 1。"""


def _open_store(root: Path) -> Store:
    kb_dir = root / ".kb"
    if not kb_dir.is_dir():
        raise KBError("未初始化：先运行 `kb init`")
    store = Store(kb_dir / "index.db")
    store.ensure_schema()
    return store


def cmd_init(args) -> int:
    root = Path(args.root)
    kb_dir = root / ".kb"
    kb_dir.mkdir(exist_ok=True)
    cfg_path = kb_dir / "config.toml"
    created_cfg = False
    if not cfg_path.exists():
        cfg_path.write_text(default_config_toml(), encoding="utf-8")
        created_cfg = True
    store = Store(kb_dir / "index.db")
    store.ensure_schema()
    store.close()
    print(f"初始化完成: {kb_dir}")
    print(f"  config.toml: {'已生成' if created_cfg else '已存在（保留）'}")
    print("  排除目录: .kb / .remember / .git / 一切隐藏路径")
    return 0


def cmd_scan(args) -> int:
    from kb.llm.anthropic_provider import make_llm

    root = Path(args.root)
    cfg = load_config(root)
    # --offline = 强制规则路径；否则注入 provider（未配置时 make_llm 返回 None）
    llm = None if args.offline else make_llm(cfg)
    with _open_store(root) as store:
        pipeline = Pipeline(root, cfg, store, llm=llm)
        result = pipeline.run(
            trigger="manual", dry_run=args.dry_run, deep=args.deep
        )
    if args.json:
        print(json.dumps(to_json(result), ensure_ascii=False, indent=2))
    else:
        print(render(result))
        if args.dry_run:
            print("（dry-run：未落盘）")
    return 0


def cmd_status(args) -> int:
    root = Path(args.root)
    from kb.report import cost_summary

    with _open_store(root) as store:
        counts = store.counts()
        last = store.last_scan()
        db_size = store.db_path.stat().st_size if store.db_path.exists() else 0
        cost = cost_summary(store)
        rehash_pending = store.get_meta("rehash_pending") == "1"
        last_rehash = store.get_meta("last_rehash_at")
    info = {
        "counts": counts,
        "db_bytes": db_size,
        "last_scan": dict(last) if last else None,
        "cost": cost,
        "rehash_pending": rehash_pending,
        "last_rehash_at": last_rehash,
    }
    if args.json:
        print(json.dumps(info, ensure_ascii=False, indent=2))
        return 0
    print(f"文件 {counts['files']} | 单元 {counts['units']}"
          f" (doc {counts['units_doc']} / section {counts['units_section']}"
          f" / paragraph {counts['units_paragraph']})")
    print(f"产物 {counts['products']}（M2+ 启用） | 扫描次数 {counts['scans']}")
    print(f"索引体积 {db_size // 1024} KiB")
    if last:
        print(f"上次扫描: {last['scan_id'][:12]} trigger={last['trigger']}"
              f" status={last['status']} at {last['finished_at'] or last['started_at']}")
    else:
        print("上次扫描: 无（先跑 `kb scan`）")
    # 能力摘要
    import os as _os

    from kb.search import SearchEngine

    cfg = load_config(root)
    with _open_store(root) as store:
        fts_ok = SearchEngine(store).capabilities()["fts5"]
    llm_ok = cfg.llm_provider != "none" and bool(_os.environ.get("ANTHROPIC_API_KEY"))
    emb_ok = cfg.embedding_provider != "none" and bool(cfg.embedding_model)
    mark = lambda ok: "✓" if ok else "✗"
    print(f"能力: FTS5 {mark(fts_ok)} | LLM {mark(llm_ok)} ({cfg.llm_provider})"
          f" | 语义 {mark(emb_ok)} ({cfg.embedding_provider})")
    if cost["calls"]:
        print(
            f"累计成本: LLM 调用 {cost['calls']}（缓存命中 {cost['cache_hits']}）"
            f" | tokens in {cost['tokens_in']} / out {cost['tokens_out']}"
            f" | 耗时 {cost['ms']}ms | 降级 {cost['degraded']}"
        )
    else:
        print("累计成本: 零 LLM 调用（规则路径）")
    if rehash_pending:
        print("漂移排期: 已超阈值待 rehash —— 运行 `kb rehash`（或开启 [drift] auto_rehash）")
    elif last_rehash:
        print(f"上次 rehash: {last_rehash}")
    return 0


def cmd_report(args) -> int:
    root = Path(args.root)
    with _open_store(root) as store:
        if args.scan and args.scan != "last":
            row = store.conn.execute(
                "SELECT * FROM scans WHERE scan_id=? OR scan_id LIKE ?",
                (args.scan, args.scan + "%"),
            ).fetchone()
        else:
            row = store.last_scan()
        if row is None:
            raise KBError("无扫描记录：先运行 `kb scan`")
        scan = dict(row)
        changes = store.iter_changes(scan["scan_id"])
        counts = store.counts()["units"]
    if args.json:
        print(json.dumps(scan_to_json(scan, changes, counts), ensure_ascii=False, indent=2))
    else:
        print(render_scan(scan, changes, counts))
    return 0


def cmd_reindex(args) -> int:
    root = Path(args.root)
    kb_dir = root / ".kb"
    if not kb_dir.is_dir():
        raise KBError("未初始化：先运行 `kb init`")
    if not args.yes:
        raise KBError("reindex 会删除并重建索引（知识 md 不动）。确认请加 --yes")
    for suffix in ("", "-wal", "-shm"):
        p = kb_dir / f"index.db{suffix}"
        if p.exists():
            p.unlink()
    store = Store(kb_dir / "index.db")
    store.ensure_schema()
    store.close()
    print("索引已重建（空库）。运行 `kb scan` 重新填充。")
    return 0


def cmd_watch(args) -> int:
    from kb.watch import Watcher

    root = Path(args.root)
    cfg = load_config(root)
    interval = args.interval if args.interval is not None else cfg.watch_interval_s
    notify = (not args.no_notify) and cfg.watch_notify
    if not (root / ".kb").is_dir():
        raise KBError("未初始化：先运行 `kb init`")
    watcher = Watcher(
        root, interval_s=interval, debounce_s=cfg.watch_debounce_s, notify=notify
    )
    print(f"watch: 每 {interval}s 轮询 {root.resolve()}（Ctrl-C 退出）")
    # 先建基线（不触发扫描），再进循环
    watcher.poll_once()
    try:
        watcher.run_forever()
    except KeyboardInterrupt:
        print("\nwatch 已停止")
    return 0


def cmd_embed(args) -> int:
    from kb.llm.embeddings import EmbeddingError, SemanticIndex, make_embedding_provider

    root = Path(args.root)
    cfg = load_config(root)
    provider = make_embedding_provider(cfg)
    if provider is None:
        raise KBError(
            "embedding 未配置：在 .kb/config.toml 设 [embedding] "
            "provider/base_url/model（如 Ollama http://localhost:11434/v1）"
        )
    with _open_store(root) as store:
        index = SemanticIndex(store, provider)
        if args.status:
            print(f"provider={provider.name} model={provider.model}")
            print(f"已向量化单元: {index.vector_count()}")
            return 0
        try:
            stats = index.ensure(batch_size=args.batch)
        except EmbeddingError as e:
            raise KBError(str(e))
    print(
        f"嵌入完成: 新增/更新 {stats['embedded']}，"
        f"已最新 {stats['up_to_date']}，共 {stats['total_units']} 单元"
    )
    return 0


def cmd_serve(args) -> int:
    import errno

    from kb.server import KBServer
    from kb.watch import Watcher

    root = Path(args.root)
    cfg = load_config(root)
    if not (root / ".kb").is_dir():
        raise KBError("未初始化：先运行 `kb init`")
    host = args.host or cfg.server_host
    port = args.port if args.port is not None else cfg.server_port
    watcher = None
    if not args.no_watch:
        interval = args.interval if args.interval is not None else cfg.watch_interval_s
        watcher = Watcher(
            root, interval_s=interval,
            debounce_s=cfg.watch_debounce_s, notify=cfg.watch_notify,
        )
        watcher.start_background()
    from kb.llm.anthropic_provider import make_llm
    from kb.llm.embeddings import make_embedding_provider

    embedding = make_embedding_provider(cfg)
    llm = make_llm(cfg)
    server = KBServer(
        root, host=host, port=port, watcher=watcher,
        embedding=embedding, llm=llm,
    )
    try:
        server.ensure_ready()
        return server.serve_forever()
    except OSError as e:
        if e.errno == errno.EADDRINUSE:
            print(f"错误: 端口 {port} 已被占用，换一个 --port", file=sys.stderr)
            if watcher:
                watcher.stop()
            return 1
        raise


def cmd_doctor(args) -> int:
    root = Path(args.root)
    with _open_store(root) as store:
        problems = store.doctor(root)
        if not problems:
            print("doctor: 未发现问题")
        else:
            print(f"doctor: {len(problems)} 个问题")
            for p in problems:
                print(f"  - {p}")
        if args.fix and not problems:
            print("--fix：执行深度扫描复核…")
            cfg = load_config(root)
            result = Pipeline(root, cfg, store).run(trigger="doctor", deep=True)
            print(render(result))
        elif args.fix:
            print("--fix：存在结构问题，需人工处理（M1 不自动改数据）")
    return 0


def cmd_rehash(args) -> int:
    from kb.llm.anthropic_provider import make_llm
    from kb.rehash import run_rehash

    root = Path(args.root)
    if not (root / ".kb").is_dir():
        raise KBError("未初始化：先运行 `kb init`")
    cfg = load_config(root)
    # --offline = 强制规则路径；否则注入 provider（未配置时 make_llm 返回 None）
    llm = None if args.offline else make_llm(cfg)
    with _open_store(root) as store:
        result = run_rehash(root, cfg, store, llm, dry_run=args.dry_run)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    print(
        f"rehash 完成: 换桶 {result['moved']} | 重建产物 {result['rebuilt']}"
        f" | {result['duration_ms']}ms"
    )
    llm_s = result.get("llm") or {}
    if llm_s.get("calls"):
        print(
            f"LLM 调用 {llm_s['calls']}（缓存命中 {llm_s.get('cache_hits', 0)}）"
            f" | tokens in {llm_s.get('tokens_in', 0)} / out {llm_s.get('tokens_out', 0)}"
            f" | 降级 {llm_s.get('degraded', 0)}"
        )
    else:
        print("LLM 调用 0（规则路径 / 缓存全命中）")
    if result.get("dry_run"):
        print("（dry-run：未落盘）")
    return 0


def cmd_export(args) -> int:
    from kb.export import ExportError, export_site

    root = Path(args.root)
    llm = None
    if args.regen_examples:
        from kb.llm.anthropic_provider import make_llm

        if not (root / ".kb").is_dir():
            raise KBError("未初始化：先运行 `kb init`")
        llm = make_llm(load_config(root))
    try:
        stats = export_site(
            root, Path(args.out),
            regen_examples=args.regen_examples, llm=llm,
        )
    except ExportError as e:
        raise KBError(str(e))
    print(f"静态站已导出: {stats['out']}")
    print(
        f"  文件 {stats['files']} · 单元 {stats['units']}"
        f" · 桶 {stats['buckets']} · 扫描记录 {stats['scans']}"
    )
    if stats["examples"]:
        print(f"  示例问答 {stats['examples']} 条（真实 LLM 预生成）")
    else:
        print("  示例问答: 无（qa_examples.json 未生成 — 静态问答降级为本地检索）")
    print("  本地预览: python -m http.server -d <out> 8000")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="kb", description="domey 知识库 · 增量整理系统"
    )
    parser.add_argument("--version", action="version", version=f"kb {__version__}")
    parser.add_argument("-r", "--root", default=".", help="知识库根目录（默认当前目录）")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("init", help="初始化 .kb/ 索引与配置")
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("scan", help="扫描变更并增量整理")
    p.add_argument("--dry-run", action="store_true", help="只算不落盘")
    p.add_argument("--offline", action="store_true", help="强制规则路径（M2+ 生效，M1 等价）")
    p.add_argument("--deep", action="store_true", help="忽略 stat 快路径，全量重读")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_scan)

    p = sub.add_parser("status", help="索引状态总览")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("report", help="可解释变更报告")
    p.add_argument("--scan", default="last", help="scan id（前缀匹配）或 last")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_report)

    p = sub.add_parser("reindex", help="清空索引重建（知识 md 只读不动）")
    p.add_argument("--yes", action="store_true")
    p.set_defaults(func=cmd_reindex)

    p = sub.add_parser("rehash", help="全量重归类（缓存感知，M4）")
    p.add_argument("--offline", action="store_true", help="强制规则路径")
    p.add_argument("--dry-run", action="store_true", help="只算不落盘")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_rehash)

    p = sub.add_parser("doctor", help="索引健康检查")
    p.add_argument("--fix", action="store_true", help="无结构问题时执行深度扫描复核")
    p.set_defaults(func=cmd_doctor)

    p = sub.add_parser("watch", help="轮询监听文件变化并自动扫描（无头常驻）")
    p.add_argument("--interval", type=float, default=None, help="轮询间隔秒（默认读配置 2.0）")
    p.add_argument("--no-notify", action="store_true", help="关闭系统通知")
    p.set_defaults(func=cmd_watch)

    p = sub.add_parser("embed", help="生成/更新单元向量（语义搜索用）")
    p.add_argument("--batch", type=int, default=64, help="每批条数")
    p.add_argument("--status", action="store_true", help="只显示向量化状态")
    p.set_defaults(func=cmd_embed)

    p = sub.add_parser("serve", help="启动本地 Web 界面")
    p.add_argument("--host", default=None, help="默认 127.0.0.1（仅允许 loopback）")
    p.add_argument("--port", type=int, default=None, help="默认 8765")
    p.add_argument("--no-watch", action="store_true", help="不内嵌文件监听")
    p.add_argument("--interval", type=float, default=None, help="watch 轮询间隔秒")
    p.set_defaults(func=cmd_serve)

    p = sub.add_parser("export", help="导出静态快照站（GitHub Pages 等只读托管）")
    p.add_argument("--out", default="site", help="输出目录（默认 ./site）")
    p.add_argument("--regen-examples", action="store_true",
                   help="用 LLM 重生成 qa_examples.json（需 ANTHROPIC_API_KEY）")
    p.set_defaults(func=cmd_export)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except KBError as e:
        print(f"错误: {e}", file=sys.stderr)
        return 1
    except SystemExit:
        raise
    except Exception as e:  # noqa: BLE001 — CLI 顶层统一收口
        print(f"错误: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
