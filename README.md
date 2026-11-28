# domey 知识库 · 自动管理整理系统

[![CI](https://github.com/DaoyuanYang/domey-kb/actions/workflows/ci.yml/badge.svg)](https://github.com/DaoyuanYang/domey-kb/actions/workflows/ci.yml)
[![Pages](https://github.com/DaoyuanYang/domey-kb/actions/workflows/pages.yml/badge.svg)](https://github.com/DaoyuanYang/domey-kb/actions/workflows/pages.yml)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)](https://www.python.org/)
[![Runtime deps](https://img.shields.io/badge/runtime%20deps-0-green)](#开发)

让知识库在**每次小编辑之后自我重整理**，且只整理被改动的部分——不为一行修改重跑整库。

**在线只读 Demo**：[daoyuanyang.github.io/domey-kb](https://daoyuanyang.github.io/domey-kb/)
（静态快照，由 `kb export` 生成、GitHub Pages 托管；客户端搜索 + 预生成示例问答）

## 30 秒快速开始

```bash
git clone https://github.com/DaoyuanYang/domey-kb.git && cd domey-kb
uv run kb -r demo init     # 初始化演示知识库索引（demo/ 是 20 篇虚构语料）
uv run kb -r demo scan     # 首次扫描：规则归类，零网络
uv run kb -r demo serve    # 打开 http://127.0.0.1:8765
```

用自己的知识库：

```bash
uv run kb -r /path/to/notes init
uv run kb -r /path/to/notes scan
uv run kb -r /path/to/notes serve --watch   # watch 自动扫描 + 系统通知
```

可选增强（都 opt-in，默认零网络）：

```bash
export ANTHROPIC_API_KEY=sk-...
uv run --extra llm kb -r demo scan     # LLM 摘要/归类/桶综述（带缓存与预算）
uv run kb -r demo embed                # 语义搜索向量回填
uv run kb -r demo export --out site    # 导出静态快照站（GitHub Pages 用）
```

## 功能一览

| 能力 | 说明 |
|------|------|
| 三层知识单元 | 文档 / 章节 / 段落，粘滞 `unit_id`（重命名不丢产物） |
| 五阶段增量流水线 | capture → cascade → rebuild → drift → persist；幂等（二扫 0 变更）、单事务落盘、扫描锁 |
| 摘要 / 归类 / 桶综述 | 规则与 LLM 双路径；`derived_hash` 两级缓存 + prompt 版本化，没变就不调用 |
| 级联失效 | 依赖表快查 + 确认；改一篇只重建其产物与所属桶综述，其他桶零成本 |
| 结构自愈 | 漂移度量超阈值 → 排期 `kb rehash` 全库重归类（LLM 花费 opt-in） |
| 可解释报告 | 每次扫描四段式：动了什么 / 为什么动 / 哪些没动 / 成本（含 stages 明细） |
| 本地 Web 八视图 | 介绍（静态站欢迎页）· 概览 · 浏览 · 整理 · 搜索 · 问答 · 单元详情 · 变更；暗色模式、移动端适配 |
| 中文搜索 | FTS5 trigram（≥3 字 MATCH + bm25，1–2 字 LIKE 兜底）+ 可选语义搜索 |
| 带引用问答 | 检索 top-8 → prompt 引用 `[n]` → LLM 答案 + sources 面板 |
| watch 自动化 | 轮询 stat 去抖触发扫描 + macOS 通知；**watch 永不调 LLM**（自动编辑不自动花钱） |
| 静态导出 | `kb export` 一键生成只读快照站（隐私自检：零绝对路径泄漏） |

## 截图

| 概览（暗色 · 实时服务） | 整理（桶 + 综述） |
|---|---|
| ![概览](docs/screenshots/dashboard-dark.jpg) | ![整理](docs/screenshots/buckets.jpg) |

| 单元详情（摘要卡 + 归属） | 搜索（高亮 + 客户端打分） |
|---|---|
| ![单元详情](docs/screenshots/unit-detail.jpg) | ![搜索](docs/screenshots/search.jpg) |

| 变更报告（四段式 + 成本） | 静态快照站（欢迎页） |
|---|---|
| ![变更](docs/screenshots/changes.jpg) | ![静态站欢迎页](docs/screenshots/welcome.jpg) |

## 文档

- [DESIGN.md](DESIGN.md) — 系统设计：数据模型、五阶段流水线、derived_hash 口径、里程碑验收（事实源）
- [INTERACTION.md](INTERACTION.md) — 交互契约：八视图、JSON API、watch 行为、降级矩阵、静态导出契约（事实源）
- 本文其余部分是理念摘要；工程细节以上述两份为准。

## 核心理念（摘要）

朴素的"每次编辑后全量重整理"成本与库大小成正比，最终导致不整理。本项目借 **hash table 的定位思想**：每个知识单元有稳定内容指纹，编辑只失效并重建受影响的格子——

1. **内容指纹 → 脏检测**：`unit_hash = hash(规范化内容)`，比 hash 即知谁变了，未变单元零成本复用
2. **指纹 → 归属桶**：增量归类 O(1)；全库 rehash 是低频事件，只在结构漂移超阈值时触发
3. **依赖指纹 → 级联失效**：派生产物记录上游 hash 清单，上游任一变化即局部传播重建
4. **每次整理可解释**：报告永远回答"动了什么、为什么动、哪些没动、花了多少"

四条工程铁律：**没变就不动** · **编辑走增量、rehash 走排期** · **产物可丢弃可重建（索引是缓存，原文永远只读）** · **每次整理可解释**。

## 开发

```bash
uv run --extra dev pytest        # 全量测试（158 项，零网络）
```

- **运行时零第三方依赖**：hashlib / sqlite3 / http.server / argparse 全 stdlib；`llm` extra 才装 anthropic SDK
- **测试结构性零网络**：CI 只装 `dev` extra → anthropic SDK 缺席 → `make_llm()` 返回 None
- **Pages 流水线**：push main → pytest → `kb init/scan/export`（CI 无 key = 规则路径）→ 部署静态站
- 一次性手动步骤：仓库 Settings → Pages → Source: **GitHub Actions**

## 名词表

| 术语 | 含义 |
|------|------|
| 知识单元 | 整理的最小粒度（段落/章节/文档），有稳定 `unit_id` |
| 内容指纹 | 单元规范化内容的 hash，用于脏检测 |
| 桶 | 主题/分类的归属容器，对应 hash table 的槽位 |
| 派生产物 | 由一个或多个单元生成的整理结论（摘要、综述、索引条目） |
| rehash | 全库重新归类，低频触发的结构重平衡 |
| 静态快照站 | `kb export` 生成的只读站点，客户端搜索 + 预生成问答 |
