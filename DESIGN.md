# domey 知识库 · 系统设计（DESIGN.md）

> 本文是 [README.md](README.md) 理念的工程落地设计。M1–M5 已按本设计实现并通过验收
> （验收记录见 §11）；原标注 **[M4]** 的章节均已启用。静态快照导出（`kb export`，
> §8）已落地，作为只读展示层复用同一 SPA。

## 0. 一句话方案

标准库优先的 Python 包 `kb`：把三层 hash 思想落成 **六张 SQLite 表**
（files / units / assignments / dependencies / products / scans+changes）
+ **五阶段可插拔流水线**（capture → cascade → rebuild → drift → persist）。
索引只存于 `.kb/`、随时可丢弃重建；知识 md 永远只读。

五个关键决策：

1. **unit_id = 出生自然键派生 + 录得后粘滞**，与内容缓存彻底解耦（§3）
2. **三层切分**：doc / section（标题树）/ paragraph（首行锚，插入零伪变更）（§4）
3. **M1 只实现流水线第 1、5 步**，2/3/4 步同名桩占位 —— 骨架与最终架构同形（§5）
4. **LLM 层从 M1 起定义协议与缓存口径**，M1 零网络调用，扫描永不因 LLM 失败（§6）
5. **运行时零第三方依赖**（hashlib / sqlite3 / argparse / uuid / tomllib）；
   dev 依赖仅 pytest；`uv run --python 3.11` 执行

## 1. 问题与目标

知识库是活的，小编辑会让目录/索引/摘要过期。全量重整理的成本与库大小成正比，
最终导致"不整理"。目标：**编辑成本只与改动量有关，与库大小无关**；
每次整理可解释（动了什么 / 为什么动 / 哪些没动）。

## 2. 总体架构

```
                ┌─────────────────────────────────────────────┐
                │  cli.py  (kb init / scan / status / report  │
                │           / reindex / doctor)               │
                └───────────────────┬─────────────────────────┘
                                    ▼
                ┌─────────────────────────────────────────────┐
                │  pipeline.py  capture → cascade → rebuild   │
                │               → drift → persist（五阶段全启用）│
                └───┬──────────┬───────────┬──────────┬───────┘
                    ▼          ▼           ▼          ▼
             ┌──────────┐ ┌──────────┐ ┌────────┐ ┌──────────┐
             │scanner.py│ │diff.py   │ │report.py│ │store.py  │
             │ 遍历+快路径│ │5步对账   │ │可解释报告│ │SQLite 索引│
             └────┬─────┘ └──────────┘ └────────┘ └──────────┘
                  ▼
             ┌──────────┐            ┌──────────────────────────┐
             │chunker.py│            │ llm/（M2+，M1 仅协议）      │
             │ md→三层   │            │ base.py Provider+derived_hash
             └────┬─────┘            └──────────────────────────┘
                  ▼
             ┌──────────┐
             │hasher.py │   models.py（dataclass 叶子）/ config.py（配置叶子）
             │规范化+指纹│
             └──────────┘
```

依赖方向**只允许向下，禁止环**：

| 模块 | 职责 | 依赖 |
|------|------|------|
| `models.py` | 枚举 + `UnitDraft`/`CurrentUnit`/`UnitRow`/`Change`/`ChangeSet`/`ScanResult` | 无 |
| `config.py` | `.kb/config.toml` → `KBConfig`（缺失用默认值） | 无 |
| `hasher.py` | `normalize_text` / `content_hash` / `unit_id_for` | 无 |
| `chunker.py` | frontmatter、标题树、段落分块、slug → `list[UnitDraft]`（纯函数） | models |
| `scanner.py` | 遍历、stat 快路径、读文件 → `ScanSnapshot`（当前事实） | models, config, chunker, hasher |
| `diff.py` | 新旧对账 + 5 步 reconciler + leaf 标记 → `ChangeSet` | models, hasher |
| `store.py` | 六表 DDL、事务落盘、扫描流水 | models |
| `pipeline.py` | 五阶段编排 + 扫描锁 | scanner, diff, store, report |
| `report.py` | 四段式文本（+成本）/ `--json`（内存与 DB 两源共用） | models |
| `llm/base.py` | `LLMProvider` 协议、`LLMRequest/Response`、`derived_hash` | 无（stdlib） |
| `cli.py` | argparse 六子命令 | 以上全部 |

## 3. 数据模型与 unit_id 稳定性

存放于 `<root>/.kb/index.db`（WAL 模式），schema 版本 `PRAGMA user_version=1`。

```sql
-- 文件快照（stat 快路径的依据）
CREATE TABLE files (
  relpath TEXT PRIMARY KEY,        -- 永远存 POSIX 相对路径
  mtime_ns INTEGER NOT NULL, size INTEGER NOT NULL,
  content_hash TEXT NOT NULL,      -- 全文规范化 hash == doc 单元 hash
  last_scanned_at TEXT NOT NULL
);

-- 单元表（脏检测）
CREATE TABLE units (
  unit_id TEXT PRIMARY KEY,        -- 出生 uuid5(KB_NS, relpath#anchor)，此后粘滞
  level TEXT CHECK (level IN ('doc','section','paragraph')),
  relpath TEXT NOT NULL, anchor_path TEXT NOT NULL,
  parent_id TEXT REFERENCES units(unit_id) ON DELETE CASCADE,
  ordinal INTEGER NOT NULL, heading TEXT,
  content_hash TEXT NOT NULL, preview TEXT,
  first_seen_at TEXT NOT NULL, last_seen_at TEXT NOT NULL,
  UNIQUE (relpath, anchor_path)
);
-- 归属表（M2+ 写入）/ 依赖表（M3 写入）/ 产物表（M2+ 写入）
-- + scans / changes（每次扫描的可解释流水，M1 写入）
```

### 三条身份线解耦（设计核心）

| 身份线 | 载体 | 用途 | 变不变 |
|--------|------|------|--------|
| 结构身份 | `unit_id` | 主键、产物引用 | **永不重算**（出生后粘滞） |
| 匹配键 | `natural_key = (relpath, anchor_path)` | 每轮对账 | 路径/锚变化时变 |
| 内容身份 | `content_hash` | 脏检测 + LLM 产物缓存 | 内容变才变 |

重命名后 unit_id 变了，摘要缓存仍可经 `(kind, prompt_version, model, unit_hash)`
命中复用 —— 身份与缓存互不牵连。

### reconciler 五步配对（`diff.py`）

1. **natural_key 精确命中** → hash 同 = 未变（序号漂移静默 sync，不计变更）；
   hash 异 = `changed(content)`
2. **文件级重命名**：消失路径与新路径的**全文 hash 相同** → 整文件
   `moved(file-rename)`，id 全保留；后代回到步骤 1
3. **同文件 + 锚变 + 内容 hash 同**（改标题致父链变、段落锚漂移）→
   `moved(anchor-rename)`
4. **同文件 + 同父同序号兜底**（改标题致锚与 hash 都变）→
   `changed(ordinal-reconcile)`，id 保留、锚同步更新
5. 剩余 → `added` / `removed`

**leaf / 连带标记**（两轮）：先通用规则 —— 有变更后代的单元记
`ancestor-dirty, leaf=False`；再整文件语义覆盖 —— 整增/整删/整重命名时
doc 是根源（`file-add`/`file-delete`/`file-rename`），其余单元一律连带。
报告中 `●` = leaf（变更根源），`○` = 连带。

已知边界（接受的取舍）：

- 文件**移动且同时编辑** → 全文 hash 配对失败 → 记 add+remove
  （产物缓存仍可经 unit_hash 部分命中）
- 章节**拆分/合并** → id 必然变，依赖它的产物正确失效重建
- 冷重建的 id ≠ 增量路径的 id（重命名过的文件）→ 接受：
  id 只在索引生命周期内有意义，`(natural_key, content_hash)` 集合必须可复现
  （有测试保证）

## 4. 知识单元切分（`chunker.py`）

| 层级 | 切法 | anchor_path | content_hash 覆盖 |
|------|------|-------------|-------------------|
| doc | 整文件（含 frontmatter） | `''` | 规范化后全文 |
| section | ATX + Setext 标题树（围栏内忽略），首个标题前的非空内容为隐式 `_body` | slug 路径，同父冲突 `~2` | 标题行 + 整个子树 |
| paragraph | 章节直接正文按空行分块（**围栏感知**：代码块内空行不分块） | section 锚 + 首行 slug ≤60 字（同节冲突 `~2`） | 仅该块文本 |

- **frontmatter 只计入 doc**：改元数据 = 文档变，不污染 section/paragraph
- **段落锚取首行而非序号**：中间插入一段，上下文各段 natural_key 与 hash
  均不变 → 完全零成本（有测试保证）
- slug：去行内 md 记号 → 小写 → 空白转 `-` → 保 word 字符（含 CJK）；
  空 slug 回退 `sec` / `para`
- **规范化**（`hasher.normalize_text`，幂等）：去 BOM → CRLF/CR→LF → NFC →
  每行去行尾空白 → 去首尾空行；**不折叠内部空白**（保护代码块/表格/缩进）

## 5. 整理流水线（`pipeline.py`）

```
trigger(manual)
   ▼ [1] capture   scanner+chunker+hasher+diff
   │      输出 ChangeSet{added,changed,removed,moved,syncs} + reason + leaf
   │      快路径: (mtime_ns,size) 与 files 表一致 → 复用 DB 指纹不读盘
   │      --deep: 强制全量重读（mtime 不可靠时的兜底）
   ▼ [2] cascade   [M3✅] 快查：ChangeSet 涉及桶 = 候选超集（kb/cascade.py）
   ▼ [3] rebuild   [M2✅] kb/rebuild.py：plan（ChangeSet+维护队列）→ execute
   │      （规则/LLM 生成 + derived_hash 缓存）→ staged writes 随 persist 同事务
   │      [M3✅] 尾部 digest 确认重建：最终成员集重算 derived_hash，
   │      相同零成本放行；rule 模式另按 dependencies 快照比对（不动未变产物）
   ▼ [4] drift     [M4✅] 漂移度量（churn+未分配/文档数）→ 阈值排期
   │      rehash_pending=1；[drift] auto_rehash=true 时下次 scan 自动重归类
   │      （LLM 花费 opt-in）；`kb rehash` / `POST /api/rehash` 手动触发
   ▼ [5] persist   单事务(BEGIN IMMEDIATE): units+files+scans+changes
                   +products+assignments（M2 staged writes）
                   stats 先 finalize 再落盘，persist_ms/total 事后补 UPDATE
                   提交后四段式报告: 动了什么/为什么动/哪些没动/成本
```

工程保障：

- **幂等契约**：同一文件系统状态连续两次 scan，第二次 ChangeSet 必为空（测试强制）
- **并发**：`.kb/scan.lock`（pid + 2h 过期），第二个进程直接拒绝
- **崩溃安全**：persist 单事务，crash → 整轮无痕；失败补记 `scans.status=failed`
- **跳过策略**：非 UTF-8 / 超 `max_file_bytes` / 符号链接 → 记入
  `files_skipped`，**不参与对账**（不会误报删除）
- **触发方式**：M1 手动 CLI；`kb watch`（去抖文件监听）为 M2 计划

## 6. LLM 层（M2+ 生效，M1 只落协议）

`kb/llm/base.py`（M1 零网络、零第三方 import）：

```python
class LLMProvider(Protocol):
    name: str
    def generate(self, req: LLMRequest) -> LLMResponse: ...
    def healthy(self) -> bool: ...
```

- **三个调用方**：`summarize(unit) → {summary, tags}`、
  `classify(unit, buckets) → {bucket, confidence}`（M2+）、
  `digest(bucket, members) → {summary}`（M3+ 桶综述）
- **prompt 版本**：模板放 `kb/prompts/{summarize,classify,digest}/v*.md`，
  内容 hash 前 12 位 = `prompt_version`。**改 prompt = 产物按新版本全失效**
  （prompt 就是 README 所说 derived_hash 里的"生成规则版本"）
- **缓存键** = `derived_hash`（§7 口径）。两层省钱：
  ① 未变单元不进重建队列；② 进队列的先查缓存
- **成本控制**：只对失效单元调用（流水线不变量）；每轮
  `max_tokens_per_scan` 预算，超限写 `stats.pending` 下轮续跑；
  产物记 tokens_in/out，`stats.llm` 逐轮记账，`kb status` /
  `GET /api/cost` 累计（`report.cost_summary()` 聚合 scans 行，无 schema 变更）
- **降级**：provider 失败（2 次指数退避后）→ 回退规则归类
  （`method='rule', degraded=1`）；**扫描绝不因 LLM 失败**；
  `kb scan --offline` 强制规则路径；provider 恢复后经依赖失效重算

## 7. 产物复用与失效（derived_hash 口径）

```
derived_hash = sha256(join(
    kind,                 # summary | assign | digest | embed
    prompt_version,       # 规则归类则填 rule 版本，如 'rule-v1'
    model,
    canonical_json(params),
    sorted(upstream_unit_hashes)   # 排序拼接，与顺序无关
))
```

- 单单元产物（摘要/归类/embedding）：upstream = `[unit_hash]`
- **assign 的 params 含全量桶配置**（`assign_params(cfg)` = 桶名 → 排序关键词）：
  只放桶名会让「桶内关键词增删」对 hash 完全不可见——scan 与 rehash 都会
  缓存命中，config 变更永远无法自愈；关键词入参后 config 变更 → hash 变 →
  `kb rehash` 能对账（普通 scan 的维护队列按行字段判过期，仍看不见，
  这正是 rehash 存在的理由）
- 多单元产物（桶综述，M3+）：upstream = 桶内全部成员 unit_hash 排序拼接 ——
  成员任一变化 → hash 必变 → 该桶单独失效，其他桶零成本（README §2.3）
- **依赖表维护**（M3）：重建时同事务 `DELETE` 后重写全部上游快照行；
  失效检测两段式 = 快查（`units.content_hash ≠ dependencies.upstream_hash`）
  + 确认（重算 derived_hash）
- **M1/M2 过渡**：依赖表为空时失效判定退化为"产物 target 是否在本轮
  ChangeSet"，语义正确，M3 只是泛化到多上游

## 8. 命令行接口

| 命令 | 语义 | 状态 |
|------|------|------|
| `kb init` | 建 `.kb/`（index.db + config.toml 默认值） | ✅ M1 |
| `kb scan [--dry-run] [--offline] [--deep] [--json]` | 跑五阶段（全阶段已启用） | ✅ M1 |
| `kb status [--json]` | 文件/单元计数、上次扫描、索引体积、累计成本、rehash 状态 | ✅ M1（成本行 M5） |
| `kb report [--scan last\|<id>] [--json]` | 四段式可解释报告（从 DB 回看） | ✅ M1（成本段 M5） |
| `kb reindex [--yes]` | 清空索引重建（知识 md 只读不动） | ✅ M1 |
| `kb doctor [--fix]` | integrity / 孤儿行 / DB↔磁盘对账 | ✅ M1 |
| `kb watch` | 轮询监听（默认 2s + 0.5s 去抖）+ 系统通知 | ✅ 已实现 |
| `kb serve` | 本地 Web 界面（内嵌 watch，见 INTERACTION.md） | ✅ 已实现 |
| `kb embed` | 语义搜索向量回填 | ✅ 已实现 |
| `kb rehash [--offline] [--dry-run] [--json]` | 手动全库重归类（缓存感知，M4） | ✅ M4 |
| `kb export [--out site] [--regen-examples]` | 导出静态快照站（只读，GitHub Pages 用；隐私自检剥 root） | ✅ P6 |

全局 `-r/--root` 指定知识库根目录（默认当前目录）。
所有命令支持 `--json`；退出码 0=成功、1=错误。

## 9. README §4 四原则 → 机制映射

| 原则 | 落地机制 | 验证 |
|------|----------|------|
| 1. 没变就不动 | stat 快路径 → hash 比对 → 未变单元不进任何队列；产物缓存键含 unit_hash；reconciler 尽量保 id | 幂等测试：同状态二扫 0 变更；快路径测试 |
| 2. 编辑走增量、rehash 走排期 | 五阶段分离，capture 只产 ChangeSet；drift 独立成阶段、阈值在 config | ✅ M4：drift 度量 + 阈值排期 + `kb rehash`（测试覆盖阈值两侧） |
| 3. 产物可丢弃、可重建 | 索引只写 `.kb/`；store 是唯一写者、md 永远只读；`kb reindex` 一键重建 | 冷重建确定性测试：删 `.kb/` 后 (nk, hash) 集合一致 |
| 4. 每次整理可解释 | changes 表逐单元记 kind+reason+leaf；scans 记 stats；report 四段式 + `--json` | report 测试：四段齐全（含成本） |

## 10. 目录布局

```
domey知识库/
├── README.md              # 产品说明（P7 产品化重写；理念摘要保留。
│                          #   工程事实源 = 本文 + INTERACTION.md）
├── DESIGN.md              # 本文
├── pyproject.toml         # name=domey-kb; scripts: kb
├── kb/                    # 源码包（模块职责见 §2 表）
│   └── llm/base.py        # M1: 仅协议
├── tests/                 # pytest：hasher/chunker/store/diff/pipeline/cli/rebuild…
├── demo/                  # 虚构演示语料 20 篇（产品/工程/运营/规范）+ .kb/config.toml
│   ├── qa_questions.json  # 示例问答问题清单（regen 种子，入库）
│   └── qa_examples.json   # 预生成问答（真实 LLM 产物，入库；--regen-examples 重生成）
├── demo/.kb/              # 演示库运行时：index.db、scan.lock（可删，config.toml 入库）
└── site/                  # kb export 输出（gitignore，不入库）
```

## 11. 里程碑状态

- [x] **M1 · 骨架**：知识单元模型 + 内容 hash + 单元表，能回答"哪些变了"
- [x] **M2 · 增量整理**：脏检测驱动的局部重建（摘要 + 归类）——
  `kb/rebuild.py` 规则/LLM 双路径 + derived_hash 两层缓存 +
  prompt 版本化（`kb/prompts/*/v1.md` 内容 hash 前 12 位）+
  预算截断（`stats.pending`）+ `--offline` 强制规则；
  产物落 `products`/`assignments`，`/api/unit` 带 summary/assignment，
  新端点 `GET /api/buckets`；watch 永不调 LLM（自动编辑不自动花钱）。
  （`kb watch` / `kb serve` / 语义搜索 / 问答带引用此前已落地，见 INTERACTION.md §9）
- [x] **M3 · 级联失效**：依赖表启用 + 派生产物重建（桶综述）——
  `kb/cascade.py` 快查（候选桶）+ 确认（最终成员集重算 derived_hash，
  相同零成本）；digest 产物 `kind="digest"` / `derived_id="digest:bucket:<name>"`，
  upstream=成员 doc content_hash 排序拼接，依赖快照同事务 DELETE 后重写；
  rule 模式按 dependencies 快照比对（不降级未变 LLM digest），
  llm 模式升级 degraded/prompt 过期；`kb doctor` 增孤儿
  assignments/products/dependencies 检查；`GET /api/buckets` 带 digest。
- [x] **M4 · 结构自愈**：漂移度量 + 排期 rehash ——
  `kb/drift.py`（churn 只计内容驱动换桶，新增分配不计，防首扫/增长假阳性；
  ratio = (累计 churn + 本轮 delta + 未分配) / doc 总数）；
  stage 4 超阈值置 `rehash_pending`；`kb rehash` / `POST /api/rehash`
  全量重归类（rule 只对账 config 变更、不毁 LLM 产物；llm 补
  missing/degraded/过期/hash 不符）+ 桶 digest 对账 + 计数清零 +
  scans 行 trigger="rehash" 审计；`[drift] auto_rehash=true`（默认 false）
  时下次 scan 自动执行（LLM 花费 opt-in，watch/rule 模式永不自动）；
  assign hash 参数含全量桶配置（`assign_params`），config 关键词变更可被
  rehash 捕获（普通 scan 维护队列按行字段判过期，刻意看不见）。
- [x] **M5 · 可解释报告**：成本核算完整版 ——
  `stats.llm={calls,cache_hits,tokens_in,tokens_out,ms,degraded,budget_hit}`
  逐轮记账；`report.cost_summary()` 聚合 scans 行（无 schema 变更）；
  `kb status` 累计成本行 / `kb report` 第四段【成本】（LLM 花费 + 漂移 +
  自动 rehash）；新端点 `GET /api/cost`；stages_ms 先 finalize 再 persist
  + commit 后补 UPDATE（回归测试断言 DB 行含全部 6 键且 total>0）。
- [x] **工程化 · 静态快照导出**（2026-11-28，P6）：`kb/export.py` +
  `kb export` —— 复制 SPA（注入 `window.KB_STATIC`）+ 预生成
  `data/*.json`（status/files/units_by_path/units_full/scans/report_last/
  buckets/cost[/qa_examples]）；`status.root` 剥除 + 导出末尾根路径自检；
  前端 `staticApi` 单点分流：读端点→静态文件、搜索→客户端 term 打分
  （移植 `ask.extract_terms`）、问答→预生成示例 + 本地检索降级、
  写端点→只读拒绝；watch/语义/LLM 能力位关闭、无轮询、扫描按钮隐藏；
  `Store.bucket_view()` 下沉供 `/api/buckets` 与 export 共用；
  `qa_examples.json` 经真实 LLM 生成（`--regen-examples` 需 key，
  本机演示库走本地 Ollama 等价通道），sources 只存 relpath+anchor。
- [x] **工程化 · 产品门面**（2026-11-28，P7）：README 产品化重写
  （徽章 / 30 秒 quickstart / 功能表 / 截图 `docs/screenshots/` 6 张 /
  理念摘要）；`.github/workflows/pages.yml`（pytest → init/scan/export →
  Pages 部署，CI 无 key 走规则路径结构性零网络）；版本 0.1.0 → 0.2.0。
- [x] **工程化 · 站内欢迎页**（2026-11-28，P8）：SPA 新路由 `#/welcome`
  （介绍视图：hero + 三特性卡 + 「试一试」三入口 + 模式横幅 + 真实计数 +
  README 主 CTA）；`defaultRouteName()` 三锚点分流 —— 静态空 hash/`#/`
  默认进欢迎页、`kb serve` 默认概览、`refreshStrip` 驻留刷新不覆写欢迎页；
  静态顶栏内建「演示数据 · 虚构语料」与「GitHub ↗」chip（成功路径内建防
  重写冲掉）；导航「介绍」项两模式常驻；README 截图位 `static-dashboard.jpg`
  → `welcome.jpg`（欢迎页）；export.py 零改动（同 index.html 路由）。

M1 验收记录（2026-11-18）：55 pytest 全绿；E2E —— 首扫全 added →
二扫 0 变更（快路径 4/4）→ 改 1 段恰 1 leaf + section/doc 连带、
其余文件零变更 → 重命名 3 单元 moved 且 id 全保留 →
`kb doctor` 无问题 → `--deep` 全读 hash 一致 0 变更。
