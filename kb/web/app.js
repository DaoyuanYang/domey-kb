/* domey KB — app.js：api 收敛点（含静态快照适配层）/ 顶栏轮询 / hash 路由 / 启动。
   依赖 ui.js（工具）与 views.js（八个视图渲染函数）。 */
"use strict";

/* ---------------- api ---------------- */

async function api(path, opts) {
  if (window.KB_STATIC) return staticApi(path, opts);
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

/* ---------------- 静态快照适配层（window.KB_STATIC 注入时启用） ----------------
   kb export 产出 data/*.json；本层把七个读端点映射到静态文件，
   搜索/问答降级为客户端打分与预生成示例；写端点一律拒绝。 */

let _staticCache = {};

async function staticLoad(file) {
  if (!(file in _staticCache)) {
    const base = (window.KB_STATIC && window.KB_STATIC.base) || "data/";
    const resp = await fetch(base + file);
    if (!resp.ok) {
      const err = new Error(`静态数据缺失: ${file}`);
      err.code = "not_found";
      err.status = 404;
      throw err;
    }
    _staticCache[file] = await resp.json();
  }
  return _staticCache[file];
}

function _staticErr(code, message, status) {
  const err = new Error(message);
  err.code = code;
  err.status = status;
  return err;
}

/** 问答式分词（移植 kb/ask.py extract_terms）：CJK 滑动二元 + 拉丁词 + 停用过滤。 */
function extractTerms(question) {
  const stop = new Set([
    "什么", "怎么", "哪些", "为何", "是否", "如何", "这个", "那个", "一下",
    "为什么", "怎么样", "是不是", "有没有", "the", "and", "for", "what",
    "how", "why", "this", "that",
  ]);
  const terms = new Set();
  const runs = question.match(/[\u4e00-\u9fff]+/g) || [];
  for (const run of runs) {
    if (run.length === 1) terms.add(run);
    else for (let i = 0; i < run.length - 1; i++) terms.add(run.slice(i, i + 2));
  }
  for (const w of question.match(/[A-Za-z0-9_]{2,}/g) || []) terms.add(w);
  return [...terms].filter((t) => !stop.has(t)).sort();
}

/** 静态搜索：对 units_full 全文做 term 打分（短语命中加权），同分偏好短单元。 */
async function staticSearch(qs) {
  const mode = qs.get("mode") || "keyword";
  const level = qs.get("level") || "";
  const limit = Math.min(parseInt(qs.get("limit") || "20", 10) || 20, 50);
  const offset = parseInt(qs.get("offset") || "0", 10) || 0;
  const q = (qs.get("q") || "").trim();
  if (!q) throw _staticErr("invalid_query", "q 为空", 400);

  const full = await staticLoad("units_full.json");
  const terms = extractTerms(q);
  const scored = [];
  for (const entry of Object.values(full)) {
    const u = entry.unit;
    if (level && u.level !== level) continue;
    const content = u.content || "";
    if (!content) continue;
    let score = 0;
    for (const t of terms) if (content.includes(t)) score++;
    if (q.length >= 3 && content.includes(q)) score += 3;  // 短语命中加权（贴近 FTS）
    if (score > 0) scored.push({ score, len: content.length, u });
  }
  scored.sort((a, b) => b.score - a.score || a.len - b.len);
  const page = scored.slice(offset, offset + limit);
  return {
    mode_requested: mode,
    mode_used: "keyword_local",
    degraded: null,
    results: page.map((r) => ({
      unit_id: r.u.unit_id,
      level: r.u.level,
      relpath: r.u.relpath,
      anchor_path: r.u.anchor_path,
      heading: r.u.heading,
      snippet: staticSnippet(r.u.content || "", q, terms),
      score: r.score,
    })),
    total_estimate: scored.length,
  };
}

/** 片段：定位第一个命中（短语优先），前后截断，只放行 <mark>（safeMark 会转义其余）。 */
function staticSnippet(text, phrase, terms) {
  let idx = text.indexOf(phrase);
  let len = phrase.length;
  if (idx < 0) {
    idx = -1;
    for (const t of terms) {
      const i = text.indexOf(t);
      if (i >= 0 && (idx < 0 || i < idx)) { idx = i; len = t.length; }
    }
  }
  if (idx < 0) return text.slice(0, 140) + (text.length > 140 ? "…" : "");
  const start = Math.max(0, idx - 60);
  const end = Math.min(text.length, idx + len + 60);
  return (start > 0 ? "…" : "")
    + text.slice(start, idx)
    + "<mark>" + text.slice(idx, idx + len) + "</mark>"
    + text.slice(idx + len, end)
    + (end < text.length ? "…" : "");
}

/** 静态问答：预生成示例精确/包含匹配 → 否则本地检索 sources + 降级横幅。 */
async function staticAsk(body) {
  const q = (body.question || "").trim();
  if (!q) throw _staticErr("invalid_question", "问题为空", 400);
  if (q.length > 4000) throw _staticErr("invalid_question", "问题超过 4000 字", 400);

  let examples = null;
  try { examples = await staticLoad("qa_examples.json"); } catch (_) { /* 无示例文件 */ }
  const items = (examples && examples.items) || [];
  const hit = items.find((it) => it.question === q)
    || items.find((it) => it.question.includes(q) || q.includes(it.question));
  if (hit) {
    return {
      status: "ok",
      pregenerated: true,
      answer: hit.answer,
      sources: hit.sources || [],
      model: hit.model,
      tokens_in: hit.tokens_in,
      tokens_out: hit.tokens_out,
      timings_ms: { retrieve: 0, llm: 0 },
    };
  }

  const sr = await staticSearch(new URLSearchParams({ q, limit: "8" }));
  const sources = sr.results.map((r, i) => ({
    n: i + 1,
    level: r.level,
    relpath: r.relpath,
    anchor_path: r.anchor_path,
    heading: r.heading,
    snippet: r.snippet.replace(/<\/?mark>/g, ""),
  }));
  if (!sources.length) {
    return { status: "retrieval_only", message: "未找到相关片段",
             sources: [], retrieval: {}, timings_ms: { retrieve: 0 } };
  }
  return {
    status: "llm_not_configured",
    message: "静态快照不含实时 LLM —— 示例问题见上方预生成问答；完整问答请克隆仓库运行 kb serve",
    sources,
    retrieval: { mode: "local" },
    timings_ms: { retrieve: 0 },
  };
}

async function staticApi(path, opts) {
  const [p, query] = path.split("?");
  const qs = new URLSearchParams(query || "");
  switch (p) {
    case "/api/status":
      return staticLoad("status.json");
    case "/api/files": {
      const data = await staticLoad("files.json");
      let items = data.items;
      const prefix = qs.get("prefix") || "";
      if (prefix) items = items.filter((f) => f.relpath.startsWith(prefix));
      const limit = parseInt(qs.get("limit") || "100", 10) || 100;
      const offset = parseInt(qs.get("offset") || "0", 10) || 0;
      return { total: items.length, items: items.slice(offset, offset + limit) };
    }
    case "/api/units": {
      const all = await staticLoad("units_by_path.json");
      const block = all[qs.get("relpath") || ""] || { total: 0, items: [] };
      const limit = parseInt(qs.get("limit") || "200", 10) || 200;
      const offset = parseInt(qs.get("offset") || "0", 10) || 0;
      return { total: block.total, items: block.items.slice(offset, offset + limit) };
    }
    case "/api/unit": {
      const all = await staticLoad("units_full.json");
      const id = qs.get("id");
      if (id && all[id]) return all[id];
      const rel = qs.get("relpath");
      const anchor = qs.get("anchor");
      if (rel) {
        const found = Object.values(all).find(
          (e) => e.unit.relpath === rel && e.unit.anchor_path === anchor);
        if (found) return found;
      }
      throw _staticErr("unit_not_found", "单元不存在", 404);
    }
    case "/api/search":
      return staticSearch(qs);
    case "/api/scans":
      return staticLoad("scans.json");
    case "/api/report": {
      const report = await staticLoad("report_last.json");
      if (!report) throw _staticErr("scan_not_found", "无扫描记录", 404);
      const want = qs.get("scan") || "last";
      if (want !== "last" && !report.scan_id.startsWith(want)
          && !want.startsWith(report.scan_id)) {
        throw _staticErr("scan_not_found", "静态站仅导出最近一次报告", 404);
      }
      return report;
    }
    case "/api/buckets":
      return staticLoad("buckets.json");
    case "/api/cost":
      return staticLoad("cost.json");
    case "/api/ask": {
      let body = {};
      try { body = JSON.parse((opts && opts.body) || "{}"); } catch (_) { /* 空体 */ }
      return staticAsk(body);
    }
    case "/api/scan":
    case "/api/rehash":
      throw _staticErr("static_readonly", "静态快照为只读 —— 请克隆仓库运行 kb serve", 400);
    default:
      throw _staticErr("not_found", `未知端点 ${p}`, 404);
  }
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
    ["待rehash", st.rehash_pending],
  ];
  let chipsHtml = chips
    .map(([name, on]) => `<span class="chip ${on ? "on" : ""}">${name}</span>`)
    .join("");
  if (window.KB_STATIC) {
    // 静态快照：演示身份 + 仓库入口（内建于成功路径，防 refreshStrip 重写冲掉）
    chipsHtml = '<span class="chip on">演示数据 · 虚构语料</span>' + chipsHtml
      + '<a class="chip" href="https://github.com/DaoyuanYang/domey-kb" '
      + 'target="_blank" rel="noopener">GitHub ↗</a>';
  }
  $("#strip-chips").innerHTML = chipsHtml;

  $("#side-foot").textContent = `${st.counts.files} 文件 · ${st.counts.units} 单元`;

  // watch 扫描到达 → toast + 刷新当前视图
  let scannedChanged = false;
  if (last && !firstPoll && last.scan_id !== lastSeenScanId) {
    scannedChanged = true;
    costCache = null;
    if (last.trigger === "watch") {
      const ch = (last.stats && last.stats.changes) || {};
      const n = (ch.added || 0) + (ch.changed || 0) + (ch.removed || 0) + (ch.moved || 0);
      if (n > 0) toast(`知识库更新：${n} 处变更`, "#/changes", "看报告");
    }
  }
  if (last) lastSeenScanId = last.scan_id;
  firstPoll = false;

  if (scannedChanged) route();  // 新扫描落地 → 刷新当前视图（含概览数字）
  // 概览驻留刷新；默认路由感知（静态空 hash = 欢迎页，不可被此处覆写）
  else if ((location.hash || `#/${defaultRouteName()}`).startsWith("#/dashboard")) renderDashboard();
}

/* ---------------- 扫描（按钮与空态 CTA 共用） ---------------- */

let scanning = false;
async function runScan() {
  if (scanning) return;
  scanning = true;
  const btn = $("#btn-scan");
  if (btn) { btn.disabled = true; btn.textContent = "扫描中…"; }
  try {
    const data = await api("/api/scan", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({}),
    });
    const n = data.changes ? data.changes.length : 0;
    toast(n ? `扫描完成：${n} 处变更` : "扫描完成：无变更", n ? "#/changes" : null, "看报告");
    statusCache = null;
    costCache = null;
    await refreshStrip();
    route();
  } catch (e) {
    toast(`扫描失败：${e.message}`);
  } finally {
    scanning = false;
    if (btn) { btn.disabled = false; btn.textContent = "立即扫描"; }
  }
}

/* ---------------- 路由 ---------------- */

/* 默认路由：静态站打开即欢迎页；kb serve 保持概览。 */
function defaultRouteName() {
  return window.KB_STATIC ? "welcome" : "dashboard";
}

const ROUTES = {
  welcome: renderWelcome,
  dashboard: renderDashboard,
  browse: renderBrowse,
  buckets: renderBuckets,
  search: renderSearch,
  unit: null,      // 特殊：#/unit/<id>
  ask: renderAsk,
  changes: renderChanges,
};

function route() {
  const hash = location.hash || `#/${defaultRouteName()}`;
  const [pathPart, queryPart] = hash.slice(2).split("?");
  const segs = pathPart.split("/");
  const name = segs[0] || defaultRouteName();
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
  syncThemeBtn();
  if (window.KB_STATIC) {
    $("#btn-scan").hidden = true;   // 只读快照：不提供扫描入口
  }
  route();
  refreshStrip();
  if (!window.KB_STATIC) setInterval(refreshStrip, 3000);

  $("#btn-scan").addEventListener("click", runScan);
  $("#btn-theme").addEventListener("click", toggleTheme);
});

window.addEventListener("hashchange", route);
