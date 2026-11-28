/* domey KB — views.js：八个视图的渲染（hash 路由由 app.js 分发）。
   依赖 ui.js（工具/空态/徽章）与 app.js 运行期全局（api/statusCache/refreshStrip/runScan）。
   本文件可先于 app.js 加载：函数体内引用，调用发生在路由之后。 */
"use strict";

/* ---------------- 视图：介绍（欢迎页） ---------------- */

const GITHUB_URL = "https://github.com/DaoyuanYang/domey-kb";

async function renderWelcome() {
  const view = $("#view");
  const isStatic = !!window.KB_STATIC;

  // 计数行取真实数据（两种模式都走 api()；失败降级占位，不白屏）
  let st = statusCache;
  if (!st) {
    try { st = await api("/api/status"); } catch (_) { st = null; }
  }
  const buckets = await fetchBuckets();
  const c = st && st.counts;
  const countsHtml = c
    ? `<div class="w-counts">
        <span><b>${fmtNum(c.files)}</b> 文件</span>
        <span><b>${fmtNum(c.units)}</b> 单元</span>
        <span><b>${buckets.length}</b> 桶</span>
        <span><b>${fmtNum(c.products)}</b> 派生产物</span>
      </div>`
    : '<div class="w-counts muted">计数暂不可用</div>';

  const bannerHtml = isStatic
    ? `<div class="banner">这是<strong>静态快照演示</strong>：语料为 20 篇虚构文档（零真实客户数据），
        搜索在客户端完成，问答为导出时预生成示例；写操作已禁用。</div>`
    : `<div class="banner">当前是<strong>本地实时服务</strong>：以下数字来自正在运行的 kb serve，
        可在概览页点击「立即扫描」体验增量整理。</div>`;

  view.innerHTML = `
    <div class="welcome">
      <div class="w-hero">
        <div class="w-tag">开源 · Python · 运行时零第三方依赖</div>
        <h1>domey 知识库</h1>
        <p class="w-lead">让知识库在每次小编辑之后自我重整理，且只整理被改动的部分 ——
          借 hash table 的定位思想，编辑成本只与改动量有关，与库大小无关。</p>
        <p class="w-rigor mono">五阶段增量流水线 · 幂等（二扫 0 变更）· 158 项测试零网络 · 契约文档化（DESIGN / INTERACTION）</p>
        <div class="w-try-row">
          <a class="btn ghost" href="${GITHUB_URL}" target="_blank" rel="noopener">GitHub 仓库 ↗</a>
        </div>
      </div>

      <div class="w-features">
        <div class="card">
          <h3>增量整理</h3>
          <p>三层知识单元（文档 / 章节 / 段落）+ 粘滞 unit_id；stat 快路径 + 内容指纹脏检测，
            没变就不动，二扫 0 变更有测试强制。</p>
        </div>
        <div class="card">
          <h3>可解释报告</h3>
          <p>每次扫描四段式：动了什么 / 为什么动 / 哪些没动 / 花了多少。
            逐单元记录 kind + reason + leaf，报告可回看、可 --json。</p>
        </div>
        <div class="card">
          <h3>搜索 + 问答</h3>
          <p>FTS5 trigram 中文搜索 + 可选语义；带引用问答检索 top-8 → LLM 答案附 sources 面板，
            缓存与预算让 LLM 花费可控。</p>
        </div>
      </div>

      <h2>试一试</h2>
      <div class="w-try-row">
        <a class="btn" href="#/dashboard">看概览数字</a>
        <a class="btn" href="#/ask">试示例问答</a>
        <a class="btn" href="#/search?q=${encodeURIComponent("数据看板")}">搜「数据看板」</a>
      </div>

      ${bannerHtml}
      ${countsHtml}

      <div class="w-foot">
        <a class="btn" href="${GITHUB_URL}#readme" target="_blank" rel="noopener">查看 README（作品说明）</a>
        <div class="w-docs muted">
          <a href="${GITHUB_URL}/blob/main/DESIGN.md" target="_blank" rel="noopener">DESIGN.md</a>
          <a href="${GITHUB_URL}/blob/main/INTERACTION.md" target="_blank" rel="noopener">INTERACTION.md</a>
        </div>
      </div>
    </div>`;
}

/* ---------------- 视图：概览 ---------------- */

let costCache = null;      // {data, at} — 3s 轮询不重复打 /api/cost
let costCacheAt = 0;

async function fetchCost(force) {
  if (!force && costCache && Date.now() - costCacheAt < 15000) return costCache.data;
  try {
    const data = await api("/api/cost");
    costCache = { data, at: Date.now() };
    costCacheAt = costCache.at;
    return data;
  } catch (_) { return costCache ? costCache.data : null; }
}

async function renderDashboard() {
  const view = $("#view");
  if (!statusCache) {
    try { await refreshStrip(); } catch (_) { /* 顶栏已兜底 */ }
  }
  const st = statusCache;
  if (!st) { view.innerHTML = emptyState("无法读取状态"); return; }

  let scansHtml = emptyState("尚无扫描记录");
  let cost = null;
  try {
    const [scans, co] = await Promise.all([api("/api/scans?limit=10"), fetchCost()]);
    cost = co;
    if (scans.items.length) {
      scansHtml = `<ul class="scanlist">${scans.items.map((s) => `
        <li>
          <a class="sid" href="#/changes?scan=${esc(s.scan_id)}">${shortId(s.scan_id)}</a>
          <span>${esc(s.trigger)}</span>
          <span class="${s.status === "ok" ? "ok" : "failed"}">${esc(s.status)}</span>
          <span class="muted">${fmtTime(s.finished_at || s.started_at)}</span>
        </li>`).join("")}</ul>`;
    }
  } catch (_) { /* 空/失败显示空态 */ }

  const c = st.counts;
  const lastStats = (st.last_scan && st.last_scan.stats) || {};
  const drift = lastStats.drift && typeof lastStats.drift === "object" ? lastStats.drift : null;
  const driftPct = drift ? Math.min(100, Math.round((drift.ratio || 0) * 100)) : 0;
  const over = drift && drift.threshold ? drift.ratio >= drift.threshold : false;

  const costTile = cost
    ? `<div class="tile"><div class="num">${fmtNum(cost.calls)}</div><div class="lbl">LLM 调用（累计）</div>
        <div class="sub2">in ${fmtNum(cost.tokens_in)} / out ${fmtNum(cost.tokens_out)} · ${fmtNum(cost.ms)}ms</div></div>`
    : `<div class="tile"><div class="num">—</div><div class="lbl">LLM 调用（累计）</div><div class="sub2">成本数据不可用</div></div>`;

  const driftHtml = drift ? `
    <div class="card drift-card">
      <div class="drift-head">
        <span>归类漂移</span>
        <span class="mono">ratio ${drift.ratio} / 阈值 ${drift.threshold}</span>
      </div>
      <div class="drift-track" role="progressbar" aria-valuenow="${driftPct}" aria-valuemin="0" aria-valuemax="100">
        <div class="drift-fill${over ? " over" : ""}" style="width:${driftPct}%"></div>
      </div>
      <div class="drift-sub muted">未分配 ${drift.unassigned} / 共 ${drift.docs_total} doc · 累计换桶 ${drift.churn}</div>
    </div>` : "";

  const rehashBanner = st.rehash_pending ? `
    <div class="banner warn rehash-banner">
      归类漂移已超阈值 —— 建议执行一次全量重归类。
      <button class="btn ghost" id="btn-rehash" type="button">执行 rehash</button>
    </div>` : "";

  view.innerHTML = `
    ${st.backfill_pending ? '<div class="banner warn">内容回填进行中 — 下一次扫描将补齐全文索引。</div>' : ""}
    ${rehashBanner}
    <h1>概览</h1>
    ${st.root ? `<p class="sub mono">${esc(st.root)}</p>` : ""}
    <div class="tiles">
      <div class="tile"><div class="num">${c.files}</div><div class="lbl">文件</div></div>
      <div class="tile"><div class="num">${c.units}</div><div class="lbl">单元</div>
        <div class="sub2">${c.units_doc} doc · ${c.units_section} sec · ${c.units_paragraph} para</div></div>
      <div class="tile"><div class="num">${c.products}</div><div class="lbl">派生产物</div>
        <div class="sub2">${c.assignments} 分配 · 摘要/归类/digest</div></div>
      <div class="tile"><div class="num">${c.scans}</div><div class="lbl">扫描次数</div>
        <div class="sub2">${(st.db_bytes / 1024).toFixed(0)} KiB 索引</div></div>
      ${costTile}
    </div>
    ${driftHtml}
    <h2>最近扫描</h2>
    <div class="card">${scansHtml}</div>`;

  const rh = $("#btn-rehash");
  if (rh) rh.addEventListener("click", () => doRehash(rh));
}

async function doRehash(btn) {
  btn.disabled = true;
  btn.textContent = "rehash 中…";
  try {
    const data = await api("/api/rehash", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: "{}",
    });
    toast(`rehash 完成：换桶 ${data.moved} · 重建 ${data.rebuilt}`);
    costCache = null;
    await refreshStrip();
    route();
  } catch (e) {
    toast(`rehash 失败：${e.message}`);
    btn.disabled = false;
    btn.textContent = "执行 rehash";
  }
}

/* ---------------- 视图：浏览 ---------------- */

let browseSelected = null;
let bucketCache = null;   // /api/buckets 结果（浏览过滤 + 整理视图复用）

async function fetchBuckets(force) {
  if (!force && bucketCache) return bucketCache;
  try {
    const data = await api("/api/buckets");
    bucketCache = data.items;
    return bucketCache;
  } catch (_) { return bucketCache || []; }
}

async function renderBrowse() {
  const view = $("#view");
  const buckets = await fetchBuckets();
  const filterOpts = buckets.map((b) =>
    `<option value="${esc(b.bucket)}">${esc(b.bucket)}（${b.doc_count}）</option>`).join("");

  view.innerHTML = `<h1>浏览</h1><p class="sub">按文件查看知识单元结构</p>
    <div class="browse">
      <div class="card">
        <select id="bucket-filter" class="filter-select" aria-label="按桶过滤文件">
          <option value="">全部桶</option>${filterOpts}
        </select>
        <ul class="filelist" id="filelist">${skeleton(5)}</ul>
      </div>
      <div class="card" id="unitpane"><div class="empty">选择左侧文件</div></div>
    </div>`;

  const loadFiles = async () => {
    const filter = $("#bucket-filter").value;
    try {
      const data = await api("/api/files?limit=200");
      let items = data.items;
      if (filter) {
        const b = buckets.find((x) => x.bucket === filter);
        const allow = new Set((b ? b.members : []).map((m) => m.relpath));
        items = items.filter((f) => allow.has(f.relpath));
      }
      const ul = $("#filelist");
      if (!items.length) {
        ul.innerHTML = filter
          ? `<li>${emptyState("该桶下没有文件")}</li>`
          : `<li>${emptyState("还没有文件 — 跑一次扫描",
              '<button class="btn" id="empty-scan" type="button">立即扫描</button>')}</li>`;
        const es = $("#empty-scan");
        if (es) es.addEventListener("click", () => runScan());
        $("#unitpane").innerHTML = '<div class="empty">选择左侧文件</div>';
        return;
      }
      if (!items.some((f) => f.relpath === browseSelected)) browseSelected = items[0].relpath;
      ul.innerHTML = items.map((f) => `
        <li class="${f.relpath === browseSelected ? "active" : ""}">
          <button data-rel="${esc(f.relpath)}" type="button">
            <span>${esc(f.relpath)}</span><span class="cnt">${f.unit_count}</span>
          </button>
        </li>`).join("");
      ul.onclick = (e) => {
        const btn = e.target.closest("button[data-rel]");
        if (!btn) return;
        browseSelected = btn.dataset.rel;
        renderBrowse();
      };
      await renderUnitPane(browseSelected);
    } catch (e) {
      $("#filelist").innerHTML = `<li>${emptyState(e.message)}</li>`;
    }
  };

  $("#bucket-filter").addEventListener("change", loadFiles);
  await loadFiles();
}

async function renderUnitPane(relpath) {
  const pane = $("#unitpane");
  if (!relpath) return;
  try {
    const data = await api(`/api/units?relpath=${encodeURIComponent(relpath)}`);
    if (!data.items.length) { pane.innerHTML = emptyState("该文件无单元"); return; }
    pane.innerHTML = `<div class="mono muted pane-path">${esc(relpath)}</div>
      <ul class="units">${data.items.map((u) => {
        const depth = u.level === "doc" ? 0 : u.anchor_path.split("/").length - 1;
        const indent = u.level === "paragraph" ? Math.min(depth, 2) : 0;
        return `<li>
          <button class="u-row indent-${indent}" data-id="${esc(u.unit_id)}" type="button">
            ${levelBadge(u.level)}
            <span>${esc(u.heading || u.anchor_path || "(根)")}</span>
            <span class="u-anchor">${esc(u.anchor_path)}</span>
          </button></li>`;
      }).join("")}</ul>`;
    pane.onclick = (e) => {
      const btn = e.target.closest("button[data-id]");
      if (btn) location.hash = `#/unit/${btn.dataset.id}`;
    };
  } catch (e) {
    pane.innerHTML = emptyState(e.message);
  }
}

/* ---------------- 视图：整理（桶） ---------------- */

async function renderBuckets() {
  const view = $("#view");
  view.innerHTML = `
    <h1>整理</h1>
    <p class="sub">文档按关键词桶归类；每个桶有一份自动生成的综述（digest）</p>
    <div class="bucketgrid" id="bucketgrid">${skeleton(4)}</div>`;

  try {
    const items = await fetchBuckets(true);
    const grid = $("#bucketgrid");
    if (!items.length) {
      grid.innerHTML = emptyState("还没有归类数据 — 跑一次扫描",
        '<button class="btn" id="empty-scan" type="button">立即扫描</button>');
      const es = $("#empty-scan");
      if (es) es.addEventListener("click", () => runScan());
      return;
    }
    grid.innerHTML = items.map((b) => {
      const digest = b.digest && b.digest.summary
        ? `<div class="bdigest">${esc(b.digest.summary)}</div>`
        : `<div class="bdigest muted">综述未生成（扫描后自动生成）</div>`;
      const members = b.members.map((m) => `
        <li><button type="button" data-rel="${esc(m.relpath)}">
          <span>${esc(m.heading || m.relpath)}</span>
        </button></li>`).join("");
      return `
        <div class="bcard card">
          <div class="bhead">
            <span class="bname">${esc(b.bucket)}</span>
            <span class="bcount mono">${b.doc_count} 篇</span>
          </div>
          <div class="bmeta">${methodBadge(b.method)}</div>
          ${digest}
          <ul class="bmembers">${members}</ul>
        </div>`;
    }).join("");
    grid.onclick = (e) => {
      const btn = e.target.closest("button[data-rel]");
      if (btn) {
        browseSelected = btn.dataset.rel;
        location.hash = "#/browse";
      }
    };
  } catch (e) {
    $("#bucketgrid").innerHTML = `<div class="banner err">${esc(e.message)}</div>`;
  }
}

/* ---------------- 视图：搜索 ---------------- */

let searchState = { mode: "keyword", level: "" };

async function renderSearch(params) {
  const view = $("#view");
  const q = params.get("q") || "";
  const semOn = statusCache && statusCache.capabilities && statusCache.capabilities.embedding_configured;
  if (searchState.mode === "semantic" && !semOn) searchState.mode = "keyword";

  view.innerHTML = `
    <h1>搜索</h1>
    <div class="searchbar">
      <input type="search" id="q" placeholder="关键词（中文 ≥3 字走全文索引，1–2 字自动兜底）"
             value="${esc(q)}" autocomplete="off">
      <div class="mode-toggle" role="group" aria-label="搜索模式">
        <button type="button" data-mode="keyword" class="${searchState.mode === "keyword" ? "on" : ""}">关键词</button>
        <button type="button" data-mode="semantic" ${semOn ? "" : "disabled title='未配置语义搜索（kb embed）'"}
                class="${searchState.mode === "semantic" ? "on" : ""}">语义</button>
      </div>
      <select id="level">
        <option value="">全部层级</option>
        <option value="doc" ${searchState.level === "doc" ? "selected" : ""}>文档</option>
        <option value="section" ${searchState.level === "section" ? "selected" : ""}>章节</option>
        <option value="paragraph" ${searchState.level === "paragraph" ? "selected" : ""}>段落</option>
      </select>
    </div>
    <div id="search-out">${q ? `<div class="empty">搜索中…</div>` : emptyState("输入关键词开始搜索")}</div>`;

  $("#q").addEventListener("keydown", (e) => {
    if (e.key === "Enter") doSearch($("#q").value);
  });
  $("#level").addEventListener("change", () => {
    searchState.level = $("#level").value;
    doSearch($("#q").value);
  });
  view.querySelectorAll(".mode-toggle button").forEach((b) => {
    b.addEventListener("click", () => {
      if (b.disabled) return;
      searchState.mode = b.dataset.mode;
      renderSearch(new URLSearchParams(q ? `q=${encodeURIComponent(q)}` : ""));
      if (q) doSearch(q);
    });
  });

  if (q) doSearch(q);
}

async function doSearch(q) {
  const out = $("#search-out");
  if (!q.trim()) { out.innerHTML = emptyState("输入关键词开始搜索"); return; }
  out.innerHTML = `<div class="empty">搜索中…</div>`;
  try {
    const qs = new URLSearchParams({
      q, mode: searchState.mode, limit: "20",
      ...(searchState.level ? { level: searchState.level } : {}),
    });
    const data = await api(`/api/search?${qs}`);
    history.replaceState(null, "", `#/search?q=${encodeURIComponent(q)}`);

    if (data.degraded === "semantic_unconfigured") {
      out.innerHTML = '<div class="banner warn">语义搜索未配置，已回退关键词。</div>' + renderResults(data);
    } else if (data.degraded === "semantic_empty") {
      out.innerHTML = '<div class="banner warn">还没有向量 — 运行 <span class="mono">kb embed</span> 后可语义搜索。</div>' + renderResults(data);
    } else if (data.degraded === "semantic_unavailable") {
      out.innerHTML = '<div class="banner warn">语义服务不可用，已回退关键词。</div>' + renderResults(data);
    } else {
      out.innerHTML = renderResults(data);
    }
    bindResultClicks(out);
  } catch (e) {
    out.innerHTML = `<div class="banner err">${esc(e.message)}</div>`;
  }
}

function renderResults(data) {
  if (!data.results.length) {
    return emptyState("没有匹配结果", '换个更短的词试试，或去 <a href="#/browse">浏览</a> 翻文件');
  }
  const modeNote = data.mode_used === "keyword_like" ? "（短查询走 LIKE 兜底）"
    : data.mode_used === "keyword_local" ? "（静态站 · 客户端打分）" : "";
  return `<p class="sub">${data.total_estimate} 条命中 · ${esc(data.mode_used)}${modeNote}</p>
    <ul class="results">${data.results.map((r) => `
      <li data-id="${esc(r.unit_id)}" style="cursor:pointer">
        <div class="r-head">
          ${levelBadge(r.level)}
          <span class="r-path">${esc(r.relpath)}#${esc(r.anchor_path || "(根)")}</span>
          <span class="r-score">${r.score}</span>
        </div>
        <div class="r-snip">${safeMark(r.snippet)}</div>
      </li>`).join("")}</ul>`;
}

function bindResultClicks(root) {
  root.querySelectorAll("li[data-id]").forEach((li) => {
    li.addEventListener("click", () => { location.hash = `#/unit/${li.dataset.id}`; });
  });
}

/* ---------------- 视图：单元详情 ---------------- */

async function renderUnit(id) {
  const view = $("#view");
  view.innerHTML = skeleton(4);
  try {
    const data = await api(`/api/unit?id=${encodeURIComponent(id)}`);
    const u = data.unit;
    const crumbs = data.breadcrumb.map((b, i) =>
      i === 0 && data.breadcrumb.length > 1
        ? `<a href="#/browse">${esc(b.heading || b.anchor_path || "根")}</a>`
        : `<span>${esc(b.heading || b.anchor_path || "(根)")}</span>`
    ).join('<span class="sep">/</span>');
    const hashShort = (u.content_hash || "").slice(0, 12);

    // 摘要卡 + 标签 + 桶徽章（M2 产物面）
    const s = data.summary;
    const a = data.assignment;
    let sumHtml = "";
    if (s || a) {
      sumHtml = `<div class="sumcard card">
        ${s ? `
          <div class="sum-text">${esc(s.summary || "(无摘要)")}</div>
          ${s.tags && s.tags.length ? `<div class="tags">${s.tags.map((t) =>
            `<span class="tag">${esc(t)}</span>`).join("")}</div>` : ""}
          <div class="sum-meta">${methodBadge(s.method)}
            ${s.degraded ? '<span class="mbadge m-degraded">降级</span>' : ""}
            <span class="muted mono">${esc(s.prompt_version || "")}</span></div>`
        : `<div class="sum-text muted">尚未生成摘要 — 扫描后自动补齐</div>`}
        ${a ? `<div class="sum-assign">归入 <b>${esc(a.bucket)}</b> ${methodBadge(a.method)}</div>`
            : (u.level === "doc" ? `<div class="sum-assign muted">未归桶 — 关键词无命中，等 LLM 升级</div>` : "")}
      </div>`;
    } else if (u.level === "doc" || u.level === "section") {
      sumHtml = `<div class="sumcard card"><div class="sum-text muted">
        摘要未生成 — 跑一次扫描即可补齐</div></div>`;
    }

    view.innerHTML = `
      <div class="crumbs">${crumbs}</div>
      <h1>${esc(u.heading || u.anchor_path || u.relpath)}</h1>
      <div class="meta-row">
        <span>level ${esc(u.level)}</span>
        <span>ordinal ${u.ordinal}</span>
        <span>hash ${esc(hashShort)}…</span>
        <span>首次 ${fmtTime(u.first_seen_at)}</span>
        <span>更新 ${fmtTime(u.last_seen_at)}</span>
        <span>${esc(u.relpath)}</span>
      </div>
      ${sumHtml}
      <article class="article">${renderMd(u.content || "(无内容)")}</article>
      ${data.children.length ? `
        <h2>子单元</h2>
        <ul class="children">${data.children.map((ch) => `
          <li><button type="button" data-id="${esc(ch.unit_id)}">
            ${levelBadge(ch.level)}
            ${esc(ch.heading || ch.anchor_path)}
          </button></li>`).join("")}</ul>` : ""}`;

    view.querySelectorAll(".children button").forEach((b) => {
      b.addEventListener("click", () => { location.hash = `#/unit/${b.dataset.id}`; });
    });
  } catch (e) {
    view.innerHTML = `<div class="banner err">${esc(e.message)}</div>`;
  }
}

/* ---------------- 视图：问答 ---------------- */

async function renderAsk() {
  const view = $("#view");
  const isStatic = !!window.KB_STATIC;
  const llmOn = !isStatic && statusCache && statusCache.capabilities
    && statusCache.capabilities.llm_configured;
  const subText = isStatic
    ? "静态快照 — 示例问题为导出时预生成（真实 LLM）；输入其他问题可本地检索相关片段。"
    : (llmOn
      ? "基于知识库内容回答，答案附引用来源。"
      : "当前未配置 LLM — 仍会返回检索到的相关片段；设置 ANTHROPIC_API_KEY 并启用 provider=anthropic 后可得完整回答。");
  view.innerHTML = `
    <h1>问答</h1>
    <p class="sub">${subText}</p>
    <div class="askbox card">
      <textarea id="ask-q" placeholder="例如：安装需要哪些步骤？"></textarea>
      <div class="row"><button class="btn" id="ask-go" type="button">提问</button></div>
    </div>
    ${isStatic ? '<div id="ask-examples"></div>' : ""}
    <div id="ask-out"></div>`;

  const go = async () => {
    const q = $("#ask-q").value.trim();
    const out = $("#ask-out");
    if (!q) { out.innerHTML = '<div class="banner warn">先输入问题。</div>'; return; }
    $("#ask-go").disabled = true;
    out.innerHTML = `<div class="empty">检索与思考中…</div>`;
    try {
      const data = await api("/api/ask", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ question: q }),
      });
      out.innerHTML = renderAnswer(data);
      bindCitations(out);
    } catch (e) {
      out.innerHTML = `<div class="banner err">${esc(e.message)}</div>`;
    } finally {
      $("#ask-go").disabled = false;
    }
  };
  $("#ask-go").addEventListener("click", go);
  $("#ask-q").addEventListener("keydown", (e) => {
    if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) go();
  });

  // 静态站：预生成示例问题 chips（无 qa_examples.json 时静默隐藏）
  if (isStatic) {
    try {
      const ex = await staticLoad("qa_examples.json");
      const items = (ex && ex.items) || [];
      if (items.length) {
        const box = $("#ask-examples");
        box.innerHTML = `
          <h2>示例问题（预生成${ex.generated_at ? ` · ${fmtTime(ex.generated_at)}` : ""}）</h2>
          <div class="scanpick" id="ask-example-list">${items.map((it, i) => `
            <button type="button" data-i="${i}">${esc(it.question)}</button>`).join("")}</div>`;
        box.querySelectorAll("button[data-i]").forEach((b) => {
          b.addEventListener("click", () => {
            $("#ask-q").value = items[Number(b.dataset.i)].question;
            go();
          });
        });
      }
    } catch (_) { /* 无示例文件 → 不渲染 chips */ }
  }
}

function renderAnswer(data) {
  if (data.status === "retrieval_only") {
    return '<div class="banner warn">没有找到相关片段 — 换个问法试试。</div>';
  }
  let banner = "";
  if (data.pregenerated) {
    banner = '<div class="banner">预生成问答 —— 导出时由真实 LLM 生成，答案与来源已固化于快照。</div>';
  } else if (data.status === "llm_not_configured") {
    banner = `<div class="banner warn">${esc(data.message)}</div>`;
  }
  const answerHtml = data.answer
    ? `<div class="answer">${linkCitations(esc(data.answer))}</div>`
    : "";
  const sources = (data.sources || []).map((s) => `
    <li id="src-${s.n}">
      <div class="s-head">
        <span class="s-n">[${s.n}]</span>
        <span class="s-path">${esc(s.relpath)}#${esc(s.anchor_path || "(根)")}</span>
        ${levelBadge(s.level)}
      </div>
      <div class="s-body">${esc((s.snippet || "").slice(0, 240))}${(s.snippet || "").length > 240 ? "…" : ""}</div>
    </li>`).join("");
  const tokens = (typeof data.tokens_in === "number" && typeof data.tokens_out === "number")
    ? ` · in ${data.tokens_in} / out ${data.tokens_out}` : "";
  const timings = data.timings_ms || {};
  const meta = data.status === "ok"
    ? `<p class="sub mono">${esc(data.model || "")}${tokens} · 检索 ${timings.retrieve || 0}ms · 生成 ${timings.llm || 0}ms</p>`
    : "";
  return `${banner}${answerHtml}${meta}
    ${sources ? `<h2>来源（${data.sources.length}）</h2><ul class="sources">${sources}</ul>` : ""}`;
}

function linkCitations(escapedText) {
  return escapedText.replace(/\[(\d+)\]/g,
    '<button class="cite" data-n="$1" type="button">$1</button>');
}

function bindCitations(root) {
  root.querySelectorAll(".cite").forEach((b) => {
    b.addEventListener("click", () => {
      const el = root.querySelector(`#src-${b.dataset.n}`);
      if (el) {
        el.scrollIntoView({ block: "center", behavior: "smooth" });
        el.style.borderColor = "var(--pine)";
        setTimeout(() => { el.style.borderColor = ""; }, 1500);
      }
    });
  });
}

/* ---------------- 视图：变更 ---------------- */

async function renderChanges(params) {
  const view = $("#view");
  // 静态站只导出最近一次报告 —— 选择器与请求都强制 last
  const wantScan = window.KB_STATIC ? "last" : (params.get("scan") || "last");
  view.innerHTML = `<h1>变更</h1><p class="sub">每次扫描的可解释报告（动了什么 / 为什么动 / 哪些没动 / 成本）</p>
    <div class="scanpick" id="scanpick">${skeleton(1)}</div>
    <div id="chg-body">${skeleton(4)}</div>`;

  try {
    const scans = await api("/api/scans?limit=15");
    if (window.KB_STATIC) scans.items = scans.items.slice(0, 1);  // 只有最近一次报告
    const pick = $("#scanpick");
    if (!scans.items.length) {
      pick.innerHTML = "";
      $("#chg-body").innerHTML = emptyState("尚无扫描记录",
        '<button class="btn" id="empty-scan" type="button">立即扫描</button>');
      const es = $("#empty-scan");
      if (es) es.addEventListener("click", () => runScan());
      return;
    }
    const active = wantScan === "last" ? scans.items[0].scan_id : wantScan;
    pick.innerHTML = scans.items.map((s) => `
      <button type="button" data-sid="${esc(s.scan_id)}"
        class="${s.scan_id.startsWith(active) || active.startsWith(s.scan_id) ? "on" : ""}">
        ${shortId(s.scan_id)} · ${esc(s.trigger)}
      </button>`).join("");
    pick.onclick = (e) => {
      const b = e.target.closest("button[data-sid]");
      if (b) location.hash = `#/changes?scan=${b.dataset.sid}`;
    };

    const report = await api(`/api/report?scan=${encodeURIComponent(active)}`);
    $("#chg-body").innerHTML = renderReport(report);
    $("#chg-body").querySelectorAll("[data-uid]").forEach((el) => {
      el.addEventListener("click", () => { location.hash = `#/unit/${el.dataset.uid}`; });
    });
  } catch (e) {
    $("#chg-body").innerHTML = `<div class="banner err">${esc(e.message)}</div>`;
  }
}

/** 成本段（M5）：LLM 花费 + stages_ms 迷你条 + 漂移状态。 */
function renderCostSection(stats) {
  const llm = stats.llm || {};
  const llmLine = llm.calls
    ? `LLM 调用 ${llm.calls}（缓存命中 ${llm.cache_hits || 0}） · tokens in ${llm.tokens_in || 0} / out ${llm.tokens_out || 0}
       · ${llm.ms || 0}ms · 降级 ${llm.degraded || 0}${llm.budget_hit ? " · 预算截断" : ""}`
    : "LLM 调用 0（规则路径 / 零网络）";

  const stages = stats.stages_ms || {};
  const stageKeys = [["capture", "捕获"], ["cascade", "级联"], ["rebuild", "重建"], ["drift", "漂移"], ["persist", "落盘"]];
  const total = stages.total || stageKeys.reduce((s, [k]) => s + (stages[k] || 0), 0) || 1;
  const stageBars = stageKeys.map(([k, label]) => {
    const ms = stages[k] || 0;
    const pct = Math.max(2, Math.round((ms / total) * 100));
    return `<div class="stagebar">
      <span class="stage-lbl">${label}</span>
      <span class="stage-track"><span class="stage-fill" style="width:${pct}%"></span></span>
      <span class="stage-ms mono">${ms}ms</span>
    </div>`;
  }).join("");

  const drift = stats.drift && typeof stats.drift === "object" ? stats.drift : null;
  const driftLine = drift
    ? `漂移 ratio ${drift.ratio}（阈值 ${drift.threshold} · 未分配 ${drift.unassigned}/${drift.docs_total}）${drift.scheduled ? " · 已排期 rehash" : ""}`
    : "";
  const rh = stats.rehash && stats.rehash.auto
    ? `自动 rehash：换桶 ${stats.rehash.moved || 0}` : "";

  return `<h2>成本</h2>
    <div class="card cost-card">
      <div class="cost-line">${llmLine}</div>
      ${driftLine ? `<div class="cost-line muted">${driftLine}</div>` : ""}
      ${rh ? `<div class="cost-line muted">${rh}</div>` : ""}
      ${stages.total ? `<div class="stagebars">${stageBars}
        <div class="stagebar total"><span class="stage-lbl">合计</span>
          <span class="stage-track"></span><span class="stage-ms mono">${stages.total}ms</span></div>
      </div>` : ""}
    </div>`;
}

function renderReport(rep) {
  const stats = rep.stats || {};
  const ch = stats.changes || {};
  const changes = rep.changes || [];
  const total = (rep.totals && rep.totals.units) || stats.units_total || 0;
  const metaLine = `<p class="sub mono">${shortId(rep.scan_id)} · ${esc(rep.trigger)} · ${fmtTime(rep.finished_at || rep.started_at)}</p>`;

  if (!changes.length) {
    return `<div class="banner">这次扫描没有变更 — 与上一轮完全一致。</div>
      ${metaLine}
      <p class="sub">单元未变 ${total} / 共 ${total} · 文件快路径 ${stats.files_fast || 0} 个（零成本）</p>
      ${renderCostSection(stats)}`;
  }

  const leaves = changes.filter((c) => c.leaf);
  const collateral = changes.filter((c) => !c.leaf);

  const item = (c) => `
    <li data-uid="${esc(c.unit_id)}" style="cursor:pointer">
      <span class="${c.leaf ? "leaf-dot" : "collateral-dot"}">${c.leaf ? "●" : "○"}</span>
      <span class="kind ${esc(c.kind)}">${esc(c.kind)}</span>
      <span class="chg-path">${esc(c.relpath)} :: ${esc(c.anchor_path || "(根)")}</span>
      <span class="chg-reason">${esc(c.reason)}</span>
    </li>`;

  const reasonCounts = {};
  for (const c of changes) reasonCounts[c.reason] = (reasonCounts[c.reason] || 0) + 1;

  return `
    ${metaLine}
    <p class="sub">新增 ${ch.added || 0} 修改 ${ch.changed || 0} 删除 ${ch.removed || 0} 移动 ${ch.moved || 0}</p>
    <div class="banner">文件：磁盘 ${stats.files_on_disk ?? "—"} · 读取 ${stats.files_read ?? "—"} · 快路径 ${stats.files_fast ?? "—"} · 跳过 ${Object.keys(stats.files_skipped || {}).length}</div>
    <h2>动了什么 <span class="muted" style="font-weight:400;font-size:13px">● 变更根源 · ○ 连带</span></h2>
    <div class="card"><ul class="chg-list">${changes.map(item).join("")}</ul></div>
    <h2>为什么动</h2>
    <div class="card"><div class="reason-counts">
      ${Object.entries(reasonCounts).map(([r, n]) => `<span>${esc(r)} <b>${n}</b></span>`).join("")}
    </div></div>
    <h2>哪些没动</h2>
    <div class="card"><div class="reason-counts">
      <span>单元未变 <b>${Math.max(total - changes.length, 0)} / ${total}</b></span>
      <span>leaf <b>${leaves.length}</b></span>
      <span>连带 <b>${collateral.length}</b></span>
      <span>同步校正 <b>${ch.synced || 0}</b></span>
    </div></div>
    ${renderCostSection(stats)}`;
}
