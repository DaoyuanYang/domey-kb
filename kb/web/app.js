/* domey KB SPA — 原生 ES2020，无构建。hash 路由六视图。 */
"use strict";

/* ---------------- 工具 ---------------- */

const $ = (sel, el = document) => el.querySelector(sel);

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c])
  );
}

/** snippet 只允许 <mark>：先整体转义，再放行这一种标签。 */
function safeMark(s) {
  return esc(s).replace(/&lt;mark&gt;/g, "<mark>").replace(/&lt;\/mark&gt;/g, "</mark>");
}

async function api(path, opts) {
  const resp = await fetch(path, opts);
  let data = null;
  try { data = await resp.json(); } catch (_) { /* 非 JSON */ }
  if (!resp.ok) {
    const msg = data && data.error ? data.error.message : `HTTP ${resp.status}`;
    const err = new Error(msg);
    err.code = data && data.error ? data.error.code : "http_error";
    err.status = resp.status;
    throw err;
  }
  return data;
}

function fmtTime(iso) {
  if (!iso) return "—";
  try {
    const d = new Date(iso);
    const p = (n) => String(n).padStart(2, "0");
    return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
  } catch (_) { return iso; }
}

function shortId(id) { return String(id || "").slice(0, 8); }

/* ---------------- toast ---------------- */

let toastTimer = null;
function toast(msg, href, label) {
  const el = $("#toast");
  el.innerHTML = "";
  el.append(document.createTextNode(msg));
  if (href) {
    const a = document.createElement("a");
    a.href = href;
    a.textContent = label || "查看";
    el.append(a);
  }
  el.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.hidden = true; }, 6000);
}

/* ---------------- 顶栏状态轮询 ---------------- */

let statusCache = null;
let lastSeenScanId = null;
let firstPoll = true;

async function refreshStrip() {
  let st;
  try {
    st = await api("/api/status");
  } catch (e) {
    if (e.status === 503) {
      $("#strip-scan").textContent = "未初始化 — 请先运行 kb init";
      $("#strip-chips").innerHTML = "";
      return;
    }
    $("#strip-scan").textContent = "状态不可用";
    return;
  }
  statusCache = st;
  const last = st.last_scan;
  $("#strip-scan").textContent = last
    ? `上次扫描 ${fmtTime(last.finished_at || last.started_at)} · ${last.status === "ok" ? "正常" : last.status}`
    : "尚未扫描";

  const caps = st.capabilities || {};
  const chips = [
    ["FTS5", caps.fts5],
    ["LLM", caps.llm_configured],
    ["语义", caps.embedding_configured],
    ["watch", caps.watch && caps.watch.enabled],
  ];
  $("#strip-chips").innerHTML = chips
    .map(([name, on]) => `<span class="chip ${on ? "on" : ""}">${name}</span>`)
    .join("");

  $("#side-foot").textContent = `${st.counts.files} 文件 · ${st.counts.units} 单元`;

  // watch 扫描到达 → toast
  if (last && !firstPoll) {
    if (last.scan_id !== lastSeenScanId && last.trigger === "watch") {
      const ch = (last.stats && last.stats.changes) || {};
      const n = (ch.added || 0) + (ch.changed || 0) + (ch.removed || 0) + (ch.moved || 0);
      if (n > 0) toast(`知识库更新：${n} 处变更`, "#/changes", "看报告");
    }
  }
  if (last) lastSeenScanId = last.scan_id;
  firstPoll = false;

  // 若当前在概览，顺带刷新数字
  if ((location.hash || "#/dashboard").startsWith("#/dashboard")) renderDashboard();
}

/* ---------------- 轻量 md 渲染（转义优先） ---------------- */

function renderMd(text) {
  const blocks = String(text || "").split(/\n{2,}/);
  const out = [];
  for (const raw of blocks) {
    const b = raw.replace(/^\n+|\n+$/g, "");
    if (!b) continue;
    if (/^```/.test(b)) {
      out.push(`<pre><code>${esc(b.replace(/^```\w*\n?/, "").replace(/\n?```$/, ""))}</code></pre>`);
      continue;
    }
    const h = b.match(/^(#{1,4})\s+(.*)$/);
    if (h) {
      const lvl = h[1].length;
      out.push(`<h${lvl}>${inlineMd(h[2])}</h${lvl}>`);
      continue;
    }
    if (/^([-*+]|\d+\.)\s+/m.test(b)) {
      const items = b.split("\n").map((line) => {
        const m = line.match(/^\s*(?:[-*+]|\d+\.)\s+(.*)$/);
        return m ? `<li>${inlineMd(m[1])}</li>` : "";
      }).filter(Boolean);
      out.push(`<ul>${items.join("")}</ul>`);
      continue;
    }
    out.push(`<p>${b.split("\n").map(inlineMd).join("<br>")}</p>`);
  }
  return out.join("");
}

function inlineMd(s) {
  let t = esc(s);
  t = t.replace(/`([^`]+)`/g, "<code>$1</code>");
  t = t.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
  t = t.replace(/\[([^\]]+)\]\((https?:\/\/[^)\s]+)\)/g,
    '<a href="$2" target="_blank" rel="noopener">$1</a>');
  return t;
}

/* ---------------- 视图：概览 ---------------- */

async function renderDashboard() {
  const view = $("#view");
  if (!statusCache) {
    try { await refreshStrip(); } catch (_) { /* 顶栏已兜底 */ }
  }
  const st = statusCache;
  if (!st) { view.innerHTML = '<div class="empty">无法读取状态</div>'; return; }

  let scansHtml = '<div class="empty">尚无扫描记录</div>';
  try {
    const data = await api("/api/scans?limit=10");
    if (data.items.length) {
      scansHtml = `<ul class="scanlist">${data.items.map((s) => `
        <li>
          <a class="sid" href="#/changes?scan=${esc(s.scan_id)}">${shortId(s.scan_id)}</a>
          <span>${esc(s.trigger)}</span>
          <span class="${s.status === "ok" ? "ok" : "failed"}">${esc(s.status)}</span>
          <span class="muted">${fmtTime(s.finished_at || s.started_at)}</span>
        </li>`).join("")}</ul>`;
    }
  } catch (_) { /* 空/失败显示空态 */ }

  const c = st.counts;
  view.innerHTML = `
    ${st.backfill_pending ? '<div class="banner warn">内容回填进行中 — 下一次扫描将补齐全文索引。</div>' : ""}
    <h1>概览</h1>
    <p class="sub mono">${esc(st.root)}</p>
    <div class="tiles">
      <div class="tile"><div class="num">${c.files}</div><div class="lbl">文件</div></div>
      <div class="tile"><div class="num">${c.units}</div><div class="lbl">单元</div>
        <div class="sub2">${c.units_doc} doc · ${c.units_section} sec · ${c.units_paragraph} para</div></div>
      <div class="tile"><div class="num">${c.products}</div><div class="lbl">派生产物</div>
        <div class="sub2">向量 / 摘要（M2+）</div></div>
      <div class="tile"><div class="num">${c.scans}</div><div class="lbl">扫描次数</div>
        <div class="sub2">${(st.db_bytes / 1024).toFixed(0)} KiB 索引</div></div>
    </div>
    <h2>最近扫描</h2>
    <div class="card">${scansHtml}</div>`;
}

/* ---------------- 视图：浏览 ---------------- */

let browseSelected = null;

async function renderBrowse() {
  const view = $("#view");
  view.innerHTML = `<h1>浏览</h1><p class="sub">按文件查看知识单元结构</p>
    <div class="browse">
      <div class="card"><ul class="filelist" id="filelist"><li class="empty">加载中…</li></ul></div>
      <div class="card" id="unitpane"><div class="empty">选择左侧文件</div></div>
    </div>`;

  try {
    const data = await api("/api/files?limit=200");
    const ul = $("#filelist");
    if (!data.items.length) {
      ul.innerHTML = '<li class="empty">还没有文件 — 跑一次 kb scan</li>';
      return;
    }
    ul.innerHTML = data.items.map((f) => `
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
    if (!browseSelected) browseSelected = data.items[0].relpath;
    await renderUnitPane(browseSelected);
  } catch (e) {
    $("#filelist").innerHTML = `<li class="empty">${esc(e.message)}</li>`;
  }
}

async function renderUnitPane(relpath) {
  const pane = $("#unitpane");
  try {
    const data = await api(`/api/units?relpath=${encodeURIComponent(relpath)}`);
    if (!data.items.length) { pane.innerHTML = '<div class="empty">该文件无单元</div>'; return; }
    pane.innerHTML = `<div class="mono muted" style="margin-bottom:8px">${esc(relpath)}</div>
      <ul class="units">${data.items.map((u) => {
        const depth = u.level === "doc" ? 0 : u.anchor_path.split("/").length - 1;
        const indent = u.level === "paragraph" ? Math.min(depth, 2) : 0;
        return `<li>
          <button class="u-row indent-${indent}" data-id="${esc(u.unit_id)}" type="button">
            <span class="lv ${esc(u.level)}">${esc(u.level)}</span>
            <span>${esc(u.heading || u.anchor_path || "(根)")}</span>
            <span class="u-anchor">${esc(u.anchor_path)}</span>
          </button></li>`;
      }).join("")}</ul>`;
    pane.onclick = (e) => {
      const btn = e.target.closest("button[data-id]");
      if (btn) location.hash = `#/unit/${btn.dataset.id}`;
    };
  } catch (e) {
    pane.innerHTML = `<div class="empty">${esc(e.message)}</div>`;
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
    <div id="search-out">${q ? '<div class="empty">搜索中…</div>' : '<div class="empty">输入关键词开始搜索</div>'}</div>`;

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
  if (!q.trim()) { out.innerHTML = '<div class="empty">输入关键词开始搜索</div>'; return; }
  out.innerHTML = '<div class="empty">搜索中…</div>';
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
  if (!data.results.length) return '<div class="empty">没有匹配结果</div>';
  const modeNote = data.mode_used === "keyword_like" ? "（短查询走 LIKE 兜底）" : "";
  return `<p class="sub">${data.total_estimate} 条命中 · ${esc(data.mode_used)}${modeNote}</p>
    <ul class="results">${data.results.map((r) => `
      <li data-id="${esc(r.unit_id)}" style="cursor:pointer">
        <div class="r-head">
          <span class="lv ${esc(r.level)}">${esc(r.level)}</span>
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
  view.innerHTML = '<div class="empty">加载中…</div>';
  try {
    const data = await api(`/api/unit?id=${encodeURIComponent(id)}`);
    const u = data.unit;
    const crumbs = data.breadcrumb.map((b, i) =>
      i === 0 && data.breadcrumb.length > 1
        ? `<a href="#/browse">${esc(b.heading || b.anchor_path || "根")}</a>`
        : `<span>${esc(b.heading || b.anchor_path || "(根)")}</span>`
    ).join('<span class="sep">/</span>');
    const hashShort = (u.content_hash || "").slice(0, 12);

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
      <article class="article">${renderMd(u.content || "(无内容)")}</article>
      ${data.children.length ? `
        <h2>子单元</h2>
        <ul class="children">${data.children.map((ch) => `
          <li><button type="button" data-id="${esc(ch.unit_id)}">
            <span class="lv ${esc(ch.level)}">${esc(ch.level)}</span>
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
  const llmOn = statusCache && statusCache.capabilities && statusCache.capabilities.llm_configured;
  view.innerHTML = `
    <h1>问答</h1>
    <p class="sub">${llmOn
      ? "基于知识库内容回答，答案附引用来源。"
      : "当前未配置 LLM — 仍会返回检索到的相关片段；设置 ANTHROPIC_API_KEY 并启用 provider=anthropic 后可得完整回答。"}</p>
    <div class="askbox card">
      <textarea id="ask-q" placeholder="例如：安装需要哪些步骤？"></textarea>
      <div class="row"><button class="btn" id="ask-go" type="button">提问</button></div>
    </div>
    <div id="ask-out"></div>`;

  const go = async () => {
    const q = $("#ask-q").value.trim();
    const out = $("#ask-out");
    if (!q) { out.innerHTML = '<div class="banner warn">先输入问题。</div>'; return; }
    $("#ask-go").disabled = true;
    out.innerHTML = '<div class="empty">检索与思考中…</div>';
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
}

function renderAnswer(data) {
  if (data.status === "retrieval_only") {
    return '<div class="banner warn">没有找到相关片段 — 换个问法试试。</div>';
  }
  let banner = "";
  if (data.status === "llm_not_configured") {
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
        <span class="lv ${esc(s.level)}">${esc(s.level)}</span>
      </div>
      <div class="s-body">${esc((s.snippet || "").slice(0, 240))}${(s.snippet || "").length > 240 ? "…" : ""}</div>
    </li>`).join("");
  const meta = data.status === "ok"
    ? `<p class="sub mono">${esc(data.model || "")} · in ${data.tokens_in} / out ${data.tokens_out} · 检索 ${data.timings_ms.retrieve}ms · 生成 ${data.timings_ms.llm}ms</p>`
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
  const wantScan = params.get("scan") || "last";
  view.innerHTML = `<h1>变更</h1><p class="sub">每次扫描的可解释报告</p>
    <div class="scanpick" id="scanpick">加载中…</div>
    <div id="chg-body"><div class="empty">加载中…</div></div>`;

  try {
    const scans = await api("/api/scans?limit=15");
    const pick = $("#scanpick");
    if (!scans.items.length) {
      pick.innerHTML = "";
      $("#chg-body").innerHTML = '<div class="empty">尚无扫描记录</div>';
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

    const activeId = active;
    const report = await api(`/api/report?scan=${encodeURIComponent(activeId)}`);
    $("#chg-body").innerHTML = renderReport(report);
    $("#chg-body").querySelectorAll("[data-uid]").forEach((el) => {
      el.addEventListener("click", () => { location.hash = `#/unit/${el.dataset.uid}`; });
    });
  } catch (e) {
    $("#chg-body").innerHTML = `<div class="banner err">${esc(e.message)}</div>`;
  }
}

function renderReport(rep) {
  const stats = rep.stats || {};
  const ch = stats.changes || {};
  const changes = rep.changes || [];
  const total = (rep.totals && rep.totals.units) || stats.units_total || 0;

  if (!changes.length) {
    return `<div class="banner">这次扫描没有变更 — 与上一轮完全一致。</div>
      <p class="sub mono">${shortId(rep.scan_id)} · ${esc(rep.trigger)} · ${fmtTime(rep.finished_at || rep.started_at)}</p>
      <p class="sub">单元未变 ${total} / 共 ${total} · 文件快路径 ${stats.files_fast || 0} 个（零成本）</p>`;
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
    <p class="sub mono">${shortId(rep.scan_id)} · ${esc(rep.trigger)} · ${fmtTime(rep.finished_at || rep.started_at)}
      · 新增 ${ch.added || 0} 修改 ${ch.changed || 0} 删除 ${ch.removed || 0} 移动 ${ch.moved || 0}</p>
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
    </div></div>`;
}

/* ---------------- 路由 ---------------- */

const ROUTES = {
  dashboard: renderDashboard,
  browse: renderBrowse,
  search: renderSearch,
  unit: null,      // 特殊：#/unit/<id>
  ask: renderAsk,
  changes: renderChanges,
};

function route() {
  const hash = location.hash || "#/dashboard";
  const [pathPart, queryPart] = hash.slice(2).split("?");
  const segs = pathPart.split("/");
  const name = segs[0] || "dashboard";
  const params = new URLSearchParams(queryPart || "");

  document.querySelectorAll(".side a[data-nav]").forEach((a) => {
    if (a.dataset.nav === name) a.setAttribute("aria-current", "page");
    else a.removeAttribute("aria-current");
  });

  if (name === "unit" && segs[1]) return renderUnit(decodeURIComponent(segs[1]));
  const fn = ROUTES[name] || renderDashboard;
  return fn(params);
}

/* ---------------- 启动 ---------------- */

document.addEventListener("DOMContentLoaded", () => {
  route();
  refreshStrip();
  setInterval(refreshStrip, 3000);

  $("#btn-scan").addEventListener("click", async () => {
    const btn = $("#btn-scan");
    btn.disabled = true;
    btn.textContent = "扫描中…";
    try {
      const data = await api("/api/scan", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({}),
      });
      const n = data.changes ? data.changes.length : 0;
      toast(n ? `扫描完成：${n} 处变更` : "扫描完成：无变更", n ? "#/changes" : null, "看报告");
      statusCache = null;
      await refreshStrip();
      route();
    } catch (e) {
      toast(`扫描失败：${e.message}`);
    } finally {
      btn.disabled = false;
      btn.textContent = "立即扫描";
    }
  });
});

window.addEventListener("hashchange", route);
