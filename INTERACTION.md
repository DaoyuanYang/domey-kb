# domey 知识库 · 交互设计（INTERACTION.md）

> 本文是交互层事实源：信息架构、用户旅程、JSON API 契约、watch 行为、降级矩阵、
> schema v2 迁移口径均以本文为准。系统内核设计见 [DESIGN.md](DESIGN.md)。
> 状态：✅ = 已实现，🟡 = 设计定稿待实现。

## 0. 定位与原则

- **主通道 = 本地 Web 界面**（`kb serve` → `http://127.0.0.1:8765`），CLI 是它的底座
  （serve / watch / scan / embed 等触发与运维命令）。
- 继承 README §4：索引是缓存（读侧永远可由 `.kb/` 重建）；每次变更可解释；
  **运行时零第三方依赖**（http.server / urllib / sqlite3 / struct / base64 全 stdlib）。
- 读多写少：HTTP 写端点仅 `POST /api/scan` 与 `POST /api/rehash`；
  watch 的写发生在服务进程内部。
- **降级不是错误**：能力缺失（未配 LLM / embedding / FTS5 不可用）一律
  HTTP 200 + payload 内状态字段，绝不 500。
- 安全：单用户本地工具无鉴权，但强制绑 `127.0.0.1`，写端点校验 Host + Origin。

## 1. 信息架构（八视图，hash 路由）

布局：左侧导航 + 主内容区；顶部状态条（上次扫描时间、watch 状态、能力徽章、
主题切换、立即扫描）。主题：`prefers-color-scheme` 跟随系统 + 顶栏按钮手动覆盖
（`localStorage.kb-theme`，head 内联脚本防闪白）。资源路径全部相对（`assets/…`），
兼容子路径部署。加载态用骨架屏；空态一律带一行引导 + CTA。

| # | 视图 | 路由 | 元素 | 数据来源 |
|---|------|------|------|----------|
| 0 | 介绍（欢迎页，P8） | `#/welcome` | hero（价值主张 + mono 严谨行 + GitHub 入口）、三张特性卡、「试一试」三入口（概览 / 问答 / 搜索 `?q=` 预填）、模式横幅（静态=演示数据说明 / live=实时服务说明）、真实计数行、页脚 README 主 CTA + DESIGN/INTERACTION 绝对文档链接 | `GET /api/status`、`GET /api/buckets` |
| 1 | Dashboard | `#/dashboard` | 计数磁贴（文件/单元/派生产物+分配/扫描/累计 LLM 成本）、漂移进度条（ratio/阈值/未分配）、rehash 横幅按钮（pending 时）、能力徽章、最近扫描列表、「立即扫描」、回填提示条 | `GET /api/status`、`GET /api/scans`、`GET /api/cost`、`POST /api/scan`、`POST /api/rehash` |
| 2 | 结构树 | `#/browse` | 左：桶过滤下拉 + 文件树；右：选中文件的单元列表（分层缩进），点单元进详情 | `GET /api/files`、`GET /api/units?relpath=`、`GET /api/buckets`（过滤） |
| 3 | 整理 | `#/buckets` | 桶卡片网格（名称/文档数/归类方式徽章/digest 综述/成员列表），成员点击跳浏览 | `GET /api/buckets` |
| 4 | 搜索 | `#/search` | 搜索框、模式切换（关键词/语义，未配 embedding 时禁用）、level 过滤、结果列表（level 徽章、`relpath#anchor`、分数、`<mark>` 高亮）、分页 | `GET /api/search` |
| 5 | 单元详情 | `#/unit/<id>` | 面包屑、元数据行、**摘要卡**（摘要 + 标签 chips + 桶徽章 + 归类方式）、正文轻量 md 渲染、子单元跳转 | `GET /api/unit?id=`（summary/assignment） |
| 6 | 问答 | `#/ask` | 输入框、答案区（`[n]` 可点上标）、sources 面板（点击进详情）、降级横幅 | `POST /api/ask` |
| 7 | 变更报告 | `#/changes` | 四段式（动了什么/为什么动/哪些没动/成本）、成本段含 LLM 花费 + stages_ms 迷你条 + 漂移状态、leaf `●`/连带 `○`、扫描历史切换 | `GET /api/report?scan=` |

无登录页、无设置页（配置改 `.kb/config.toml` + 环境变量）。

**静态模式**（`kb export` 导出的快照站，§3.14）：`index.html` 注入
`window.KB_STATIC` 后，同一套 SPA 自动切换 —— 无轮询（status 单次加载）、
「立即扫描」按钮隐藏、写端点只读拒绝、搜索走客户端 term 打分
（`mode_used:"keyword_local"`）、问答展示预生成示例 + 自由输入本地检索降级。
**默认路由**随模式分流：静态空 hash 与 `#/` 均解析到 `#/welcome`（`defaultRouteName()`），
`kb serve` 保持 `#/dashboard`（未知路由仍兜底概览）；顶栏能力 chips 在
`refreshStrip` 成功路径内建「演示数据 · 虚构语料」（最左）与「GitHub ↗」链接
（最右），防轮询/刷新重写冲掉；「介绍」导航项两模式常驻。

## 2. 三条典型日常旅程

**旅程 1 ·「改完文档回来看变了什么」**
编辑 md → Watcher ≤2s 发现 stat 变化 → 0.5s 去抖合并 →
`Pipeline(trigger="watch")` → macOS 通知「domey KB · 3 处变更 · notes/a.md」→
SPA 打开时 3s 轮询发现 scan_id 变化 → 站内 toast → 变更视图四段式报告 →
`●` leaf 点开看新正文。手动 scan 持锁时 watcher 静默跳过下轮重试。

**旅程 2 ·「找关于 X 的内容」**
搜「快路径」（3 字）→ FTS5 trigram MATCH + bm25 + 高亮 → 点进详情（面包屑定位）。
搜「扫描」（2 字）→ 自动 LIKE 路径（`mode_used:"keyword_like"`，正常路径非降级）。
切「语义」（已配置）→ 命中关键词搜不到的同义表述；未配置 → 开关禁用 + tooltip。

**旅程 3 ·「问一个需要综合多篇的问题」**
提问 → **term 打分**（问题句不是短语：CJK 滑动二元 + 拉丁词 + 停用词过滤，
按命中 term 数排序、同分偏好短单元）top-20 + 语义 top-20（若可用）→
RRF 融合 → top-8（每条截断 1500 字）→ prompt 带 `[n]` 引用 + `relpath#anchor`
→ LLM → 答案含 [1][2] + sources 面板。
未配 key → `status:"llm_not_configured"` 仍返回检索 sources，横幅说明配置法。

## 3. JSON API 契约

Base：`http://127.0.0.1:8765/api/...`；UTF-8 JSON；
错误信封 `{"error":{"code","message"}}` + 4xx/5xx；
降级 = 200 + `capabilities` / `degraded` / `status` 字段。

### 3.1 `GET /api/status`（SPA 轮询核心）
```json
200: {
  "root": "...", "schema_version": 2, "backfill_pending": false,
  "rehash_pending": false, "last_rehash_at": null,
  "counts": {"files": 4, "units": 52, "units_doc": 4, "units_section": 18,
             "units_paragraph": 30, "products": 0, "assignments": 0, "scans": 7},
  "db_bytes": 151040,
  "last_scan": {"scan_id","trigger","status","started_at","finished_at","stats"} | null,
  "capabilities": {
    "fts5": true, "fts_tokenizer": "trigram",
    "llm_configured": false, "llm_provider": "anthropic",
    "embedding_configured": false, "embedding_model": null,
    "watch": {"enabled": true, "interval_s": 2.0,
              "last_poll_at": "...", "last_change_at": null}
  },
  "pending_changes": false
}
503: not_initialized（未 kb init）
```

### 3.2 `GET /api/files?limit=100&offset=0&prefix=`
→ `{"total", "items":[{"relpath","unit_count","last_scanned_at"}]}`

### 3.3 `GET /api/units?relpath=&limit=200&offset=0`
→ `{"total", "items":[{unit_id, level, anchor_path, parent_id, ordinal, heading, content_hash, preview}]}`（列表不含全文）

### 3.4 `GET /api/unit?id=` 或 `?relpath=&anchor=`
→ `{"unit":{…, "content": "全文", "first_seen_at","last_seen_at"},
    "summary": {summary, tags, method, prompt_version, model, degraded,
                tokens_in, tokens_out} | null,
    "assignment": {bucket, method, updated_at} | null,
    "breadcrumb":[{unit_id,level,heading,anchor_path}], "children":[…]}`；404 `unit_not_found`

### 3.4b `GET /api/buckets`（M2 归属 + M3 桶综述）
→ `{"items":[{"bucket","doc_count","method":"rule|llm|mixed",
    "digest": null | {summary, member_count, updated_at},   // 空桶/未扫描时为 null
    "members":[{"relpath","heading"}]}]}`（按 doc_count 降序）

### 3.5 `GET /api/search?q=&mode=keyword|semantic&level=&limit=20&offset=0`（limit ≤50）
```json
200: {"mode_requested","mode_used": "semantic|keyword|keyword_like",
  "degraded": null | "semantic_unconfigured" | "fts_unavailable",
  "results": [{"unit_id","level","relpath","anchor_path","heading",
               "snippet": "…<mark>快路径</mark>…", "score": 4.21}],
  "total_estimate": 6}
400: invalid_query（q 空）
```
查询分派：`len(q) ≥ 3` → FTS5 trigram MATCH + bm25 + snippet；
`len(q) < 3` → LIKE 兜底（转义 `%_`）。见 §6 实测依据。

### 3.6 `POST /api/ask`（同源校验）
```json
请求: {"question": "...", "top_k": 8}
200 status:"ok": {"answer":"…[1][2]…", "sources":[{"n","unit_id","relpath",
  "anchor_path","heading","snippet"}], "retrieval":{...}, "model",
  "tokens_in","tokens_out","timings_ms":{"retrieve","llm"}}
200 status:"llm_not_configured": {"message", "sources":[...]}   // 降级不崩
200 status:"retrieval_only": {"message":"未找到相关片段", "sources":[]}
400 invalid_question（空 / >4000 字）  403 origin_rejected
502 llm_unavailable（运行时故障，与未配置区分）  503 not_initialized
```

### 3.7 `GET /api/report?scan=last|<id前缀>`
复用 `kb.report.scan_to_json`（与 `kb report --json` 完全一致）；404 `scan_not_found`。

### 3.8 `GET /api/scans?limit=10`
→ `{"items":[{scan_id,trigger,status,started_at,finished_at,stats}]}`

### 3.9 `POST /api/scan`（HTTP 写操作之一）
`{"deep": false}` → 200 ScanResult（同 `kb scan --json`）；
409 `scan_in_progress`（ScanLock 冲突）；403 origin/host rejected。

### 3.10 写端点安全校验
1. `Host` 必须是 `127.0.0.1:<port>` / `localhost:<port>`，否则 403（防 DNS rebinding）
2. 带 `Origin` 时必须等于 `http://127.0.0.1:<port>`，否则 403；无 Origin（curl）放行
3. 启动只绑 loopback，不提供 0.0.0.0 选项
4. 不发 CORS 头
5. 适用于全部写端点（`/api/scan`、`/api/rehash`、`/api/ask`）

### 3.11 静态资源
`GET /` → `kb/web/index.html`；`/assets/*`；路径规范化后必须仍在 `kb/web/` 内（防穿越）。

### 3.12 `GET /api/cost`（M5 累计成本）
→ `{"scans":N,"calls":N,"cache_hits":N,"tokens_in":N,"tokens_out":N,"ms":N,"degraded":N}`；
`report.cost_summary()` 聚合 `scans.stats.llm`（status='ok'，含 trigger="rehash"
轮次），无 schema 变更。规则路径库同样返回全 0（结构稳定，前端不用分支）。

### 3.13 `POST /api/rehash`（M4 全量重归类）
200 → `{"moved":N,"buckets":N,"rebuilt":N,"duration_ms":N,"llm":{…}}`
（同 `kb rehash --json`）；409 `scan_in_progress`（ScanLock 冲突）；
403 origin/host rejected（§3.10）。body 忽略；LLM 可用时补
missing/degraded/过期/hash 不符的归类，否则只对账 config 变更
（rule 模式不毁已有 LLM 产物）。服务端持 `_scan_lock` + ScanLock 双锁。

### 3.14 `kb export [--out site] [--regen-examples]`（静态快照站，P6）
CLI 而非 HTTP：导出只读站供 GitHub Pages 托管。输出结构：

```
site/
├── index.html            # 复制 web/index.html + 注入 <script>window.KB_STATIC={base:"data/"};</script>
├── assets/               # ui.js views.js app.js style.css 原样复制（相对路径，子路径部署安全）
└── data/
    ├── status.json       # 同 GET /api/status，但剥除 root 键；
    │                     #   capabilities 强制 llm_configured=false、embedding=false、watch.enabled=false；
    │                     #   static:true；provider 名保留（仅展示）
    ├── files.json        # 同 GET /api/files（全量，无分页）
    ├── units_by_path.json    # {relpath: {total, items}} ← GET /api/units 按文件聚合
    ├── units_full.json       # {unit_id: unit/summary/assignment/breadcrumb/children} ← GET /api/unit 全量
    ├── scans.json        # 同 GET /api/scans（limit 10）
    ├── report_last.json  # 最近一次扫描的 GET /api/report?scan=last；无扫描则缺省该文件
    ├── buckets.json      # 同 GET /api/buckets（Store.bucket_view()，与服务端同源）
    ├── cost.json         # 同 GET /api/cost
    └── qa_examples.json  # 预生成问答（若根目录存在；--regen-examples 用真实 LLM 重生成）
```

前端 `staticApi()` 按 `window.KB_STATIC.base` 拉取对应文件；缺文件 →
404 语义。**写端点**（`POST /api/scan`、`POST /api/rehash`）→
400 `static_readonly`；`GET /api/ask` → 预生成问答精确/包含匹配，
否则客户端检索降级（横幅引导克隆仓库跑 `kb serve`）；`GET /api/search`
→ 客户端 term 打分（移植 `ask.extract_terms` 口径：CJK 滑二元 + 拉丁词 +
停用词，≥3 字整词 +3 分，按分数/长度排序）；`GET /api/report?scan=` 仅
接受最近一次（其他 scan id → 404 `scan_not_found`）。

**隐私铁律**（导出自检 + 测试双保险）：`status` 不含 `root`；导出末尾
`_assert_no_root_leak` 扫描全部 `data/*.json`，含根路径字符串即
`ExportError`；测试另断言无 `/Users/` 绝对路径。

## 4. watch 自动化

### 4.1 轮询循环
```
每 interval_s（默认 2.0）:
  1. 快照 = {relpath:(mtime_ns,size)}   # 只 stat 不读内容
  2. diff vs 内存基线 → changed/added/removed
  3. 非空 → 去抖 debounce_s（默认 0.5）合并同批变更
  4. Pipeline(trigger="watch")；ScanLock 冲突 → 静默下轮重试
     完成且 ChangeSet 非空 → notify(摘要)；更新基线
  5. 异常 → 记 stderr 不崩溃
```
基线启动时初始化（启动不触发扫描）。watch 只负责「发现变化」，
脏检测仍由 pipeline 快路径 + hash 对账完成；所有 scan 共用 ScanLock。

### 4.2 通知
`subprocess.run(["osascript","-e",'display notification …'], timeout=5)`；
仅 Darwin 执行、异常静默、`[watch] notify=false` 可关。
文案：`3 处变更（2 新增 1 修改）· notes/a.md`（leaf 取前 2 个 relpath）。
SPA toast 为第二通道（3s 轮询 `/api/status` 发现 scan_id 变化）。

### 4.3 serve 与 watch 的关系
共享一个 `Watcher` 类，两个宿主：`kb watch`（无头常驻）、
`kb serve [--watch/--no-watch]`（HTTP + 内嵌 watcher 线程，**默认开启**）。
同时开不冲突（ScanLock 互斥）；退出时停线程、shutdown、关 store。

## 5. 降级矩阵

| 场景 | 结构树/详情 | 关键词搜索 | 语义搜索 | 问答 | 变更报告 | watch |
|------|------------|-----------|---------|------|---------|-------|
| 全配置齐全 | ✅ | ✅ FTS | ✅ | ✅ 带引用 | ✅ | ✅ |
| 未配 LLM | ✅ | ✅ | ✅ | **200 `llm_not_configured`** + sources | ✅ | ✅ |
| 未配 embedding | ✅ | ✅ | 入口禁用；直连 `degraded:"semantic_unconfigured"` 回退关键词 | ✅（仅 FTS） | ✅ | ✅ |
| FTS5 不可用 | ✅ | LIKE 兜底（`degraded:"fts_unavailable"`） | 可用则可用 | 检索退化 LIKE | ✅ | ✅ |
| content 回填未完成 | ✅（preview） | ⚠️ 命中不全 + 顶部提示 | ⚠️ | ⚠️ | ✅ | ✅ |
| LLM 运行时故障 | ✅ | ✅ | ✅ | **502 `llm_unavailable`** | ✅ | ✅ |
| 非 macOS / osascript 失败 | ✅ | ✅ | ✅ | ✅ | ✅ | 扫描照常，无系统通知 |
| 静态快照站（`kb export`） | ✅ | 客户端打分（`keyword_local`） | 入口禁用（embedding=false） | **预生成示例**；自由输入 → 本地检索 + 横幅引导 `kb serve` | 仅最近一次（其他 scan → 404） | 无（watch=false、无轮询、扫描按钮隐藏）；写端点 400 `static_readonly` |

## 6. 中文搜索口径（本机实测，SQLite 3.50.4）

- **unicode61 对 CJK 完全失效**（整段汉字一个 token，MATCH 恒空）→ 排除
- **trigram 有 3 字下限**：`MATCH '知识库'` 命中，`MATCH '知识'` 恒空 → 必须回退
- **LIKE 全长可用** → 1–2 字查询走 LIKE（转义 `%_`），属正常路径
- 最终方案：外部内容 FTS5 表 `units_fts` + `tokenize="trigram remove_diacritics 2"`
  + 三 AFTER 触发器随 persist 同步 + `rebuild` 兜底；
  查询分派 `len≥3 → MATCH+bm25+snippet`，`len<3 → LIKE`

## 7. schema v2 迁移口径

### 7.1 变更（`PRAGMA user_version` 1 → 2）
```sql
ALTER TABLE units ADD COLUMN content TEXT;
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE VIRTUAL TABLE IF NOT EXISTS units_fts USING fts5(
  relpath, heading, content,
  content='units', content_rowid='rowid',
  tokenize="trigram remove_diacritics 2");
-- AFTER INSERT/UPDATE/DELETE ON units 三触发器同事务同步 FTS
```

### 7.2 回填状态机（关键决策：回填不走 diff）
deep 扫描下 hash 不变的单元不进 ChangeSet → apply_scan 不会写 content。
因此：`meta.content_backfill=1` → 本轮强制 `deep=True` → persist 事务内
步骤 0 `UPDATE units SET content=? WHERE unit_id=? AND content IS NULL`
（用本轮快照全文）→ 同事务清 flag → `units_fts rebuild`。
失败文件（encoding/too-large）content 保持 NULL，搜索自然跳过。
幂等：flag 置一次、成功即清；v2 库短路无回填；`kb reindex` 直接落 v2 空库。

### 7.3 取舍记录
不选「读时现分块」（丢快路径红利）；不选「content 变更算进 diff」（污染 changes 语义）；
不选独立普通表（正文再复制一份）。接受：全文 + 倒排 ≈ 正文 3–4 倍体积，
MB 级个人库可接受，`.kb/` 可丢弃原则不变。

## 8. 配置与密钥

`.kb/config.toml` 新增节（key **只从环境变量读，不落盘**）：
```toml
[server]  host = "127.0.0.1"  port = 8765
[watch]   interval_s = 2.0  debounce_s = 0.5  notify = true
[llm]     provider = "anthropic"  model = "claude-opus-5-5"     # env: ANTHROPIC_API_KEY
[embedding] provider = "openai_compat"  base_url = ""  model = ""  # env: EMBEDDING_API_KEY
```

## 9. 实现状态

- [x] M1 写侧（见 DESIGN.md §11）
- [x] 交互层（2026-11-18 全部落地并通过 E2E 走查）：
  schema v2 + FTS5 trigram 中文检索 / 本地 Web 六视图 /
  watch 轮询 + 系统通知 + SPA toast / 语义搜索（`kb embed`）/
  问答带引用（`uv run --extra llm` 启用 Anthropic provider）
- [x] M2 增量重建（2026-11-28）：`/api/unit` 带 summary/assignment、
  `GET /api/buckets`、`/api/status counts.assignments`；
  watch 扫描永不调 LLM（规则路径），`POST /api/scan` 与 `kb scan` 注入 provider
- [x] M3 级联失效（2026-11-28）：桶 digest 产物 + dependencies 快照同事务维护；
  改一个 doc 只重建其单元产物与所属桶 digest，其他桶零成本；
  `/api/buckets.digest` 由 null → 实际综述
- [x] M4 结构自愈（2026-11-28）：`GET /api/status` 带
  `rehash_pending`/`last_rehash_at`/`cost`；新端点 `POST /api/rehash`
  （§3.13）；漂移超阈值 → 状态提示「待 rehash」；
  `[drift] auto_rehash=true` 时下次 scan 自动重归类（默认 false）
- [x] M5 成本核算（2026-11-28）：新端点 `GET /api/cost`（§3.12）；
  `GET /api/report` stats 含 `stages_ms`（finalize-before-persist）
  与逐轮 `llm`/`drift`/`rehash` 记账；报告第四段【成本】
- [x] P6 静态快照导出（2026-11-28）：`kb export`（§3.14）+ 前端
  `KB_STATIC` 适配层（`staticApi` 单点分流）；客户端搜索
  `keyword_local`、预生成问答 chips、写端点只读拒绝、无轮询；
  `demo/qa_questions.json` 种子 + `demo/qa_examples.json` 真实 LLM 产物
- [x] P8 站内欢迎页（2026-11-28）：`#/welcome` 视图 + `defaultRouteName()`
  三锚点默认路由分流（静态→欢迎页 / serve→概览）、顶栏演示身份 chip、
  「试一试」三快捷入口、导航「介绍」项
- 备注：问答检索用 term 打分替代 FTS 短语（§2 旅程 3 已更新口径）
