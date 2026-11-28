/* domey KB — app.js：api 收敛点 / 顶栏轮询 / hash 路由 / 启动。
   依赖 ui.js（工具）与 views.js（七个视图渲染函数）。 */
"use strict";

/* ---------------- api ---------------- */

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
  $("#strip-chips").innerHTML = chips
    .map(([name, on]) => `<span class="chip ${on ? "on" : ""}">${name}</span>`)
    .join("");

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
  else if ((location.hash || "#/dashboard").startsWith("#/dashboard")) renderDashboard();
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

const ROUTES = {
  dashboard: renderDashboard,
  browse: renderBrowse,
  buckets: renderBuckets,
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
  syncThemeBtn();
  route();
  refreshStrip();
  setInterval(refreshStrip, 3000);

  $("#btn-scan").addEventListener("click", runScan);
  $("#btn-theme").addEventListener("click", toggleTheme);
});

window.addEventListener("hashchange", route);
