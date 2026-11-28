/* domey KB — ui.js：DOM 工具 / toast / md 渲染 / 主题 / 空态·骨架·徽章。
   视图无关层；views.js 与 app.js 依赖本文件（脚本顺序 ui → views → app）。 */
"use strict";

const $ = (sel, el = document) => el.querySelector(sel);
const $$ = (sel, el = document) => Array.from(el.querySelectorAll(sel));

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c])
  );
}

/** snippet 只允许 <mark>：先整体转义，再放行这一种标签。 */
function safeMark(s) {
  return esc(s).replace(/&lt;mark&gt;/g, "<mark>").replace(/&lt;\/mark&gt;/g, "</mark>");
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

function fmtNum(n) {
  const v = Number(n) || 0;
  if (v >= 1e6) return (v / 1e6).toFixed(1) + "M";
  if (v >= 1e4) return (v / 1e3).toFixed(1) + "k";
  return String(v);
}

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

/* ---------------- 主题（head 内联脚本已防闪白） ---------------- */

function effectiveTheme() {
  const t = document.documentElement.dataset.theme;
  if (t === "light" || t === "dark") return t;
  return window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
}

function syncThemeBtn() {
  const btn = $("#btn-theme");
  if (!btn) return;
  const dark = effectiveTheme() === "dark";
  btn.textContent = dark ? "☀" : "☾";
  btn.title = dark ? "当前：深色（点击切换浅色）" : "当前：浅色（点击切换深色）";
}

function toggleTheme() {
  const next = effectiveTheme() === "dark" ? "light" : "dark";
  document.documentElement.dataset.theme = next;
  try { localStorage.setItem("kb-theme", next); } catch (_) { /* 无 localStorage 则本次会话生效 */ }
  syncThemeBtn();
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

/* ---------------- 空态 / 骨架 / 徽章 ---------------- */

/** 空态：一行文案 + 可选 CTA（引导，不留白屏）。 */
function emptyState(text, ctaHtml) {
  return `<div class="empty">${esc(text)}${ctaHtml ? `<div class="empty-cta">${ctaHtml}</div>` : ""}</div>`;
}

/** 加载骨架（3 行可调）。 */
function skeleton(rows = 3) {
  return `<div class="skel-wrap" aria-hidden="true">${Array.from({ length: rows }, () =>
    `<div class="skel"><span></span><span></span></div>`).join("")}</div>`;
}

/** 归类方式徽章：LLM / 规则 / 混合。 */
function methodBadge(m) {
  const map = {
    llm: ["LLM", "m-llm"],
    rule: ["规则", "m-rule"],
    mixed: ["混合", "m-mixed"],
  };
  const [label, cls] = map[m] || [m || "?", "m-rule"];
  return `<span class="mbadge ${cls}">${label}</span>`;
}

function levelBadge(level) {
  return `<span class="lv ${esc(level)}">${esc(level)}</span>`;
}
