/* Hoardarr UI. Vanilla JS, no build step, no node_modules black hole. */
"use strict";

const $ = (sel, el = document) => el.querySelector(sel);
const view = $("#view");
const toolbar = $("#toolbar");
let pollTimer = null;
let profilesCache = [];

// ---------------------------------------------------------------- helpers
function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}
function h(html) { const t = document.createElement("template"); t.innerHTML = html.trim(); return t.content.firstElementChild; }

async function api(path, opts = {}) {
  const res = await fetch("/api" + path, {
    method: opts.method || "GET",
    headers: opts.body ? { "Content-Type": "application/json" } : {},
    body: opts.body ? JSON.stringify(opts.body) : undefined,
  });
  let data = null;
  try { data = await res.json(); } catch { /* empty */ }
  if (!res.ok) throw new Error((data && data.detail && (typeof data.detail === "string" ? data.detail : JSON.stringify(data.detail))) || res.statusText);
  return data;
}

function toast(msg, kind = "info") {
  const t = h(`<div class="toast ${kind}">${esc(msg)}</div>`);
  $("#toasts").append(t);
  setTimeout(() => t.remove(), 4500);
}

async function guard(fn, ok) {
  try { const r = await fn(); if (ok) toast(ok, "success"); return r; }
  catch (e) { toast(e.message, "error"); throw e; }
}

function bytes(n) {
  if (!n) return "0 B";
  const u = ["B", "KB", "MB", "GB", "TB"]; let i = 0;
  while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; }
  return `${n.toFixed(i ? 1 : 0)} ${u[i]}`;
}
function dur(s) {
  if (!s) return "";
  s = Math.round(s); const hh = Math.floor(s / 3600), mm = Math.floor(s % 3600 / 60), ss = s % 60;
  return (hh ? hh + ":" + String(mm).padStart(2, "0") : mm) + ":" + String(ss).padStart(2, "0");
}
function ymd(d) { return d && d.length === 8 ? `${d.slice(0, 4)}-${d.slice(4, 6)}-${d.slice(6)}` : ""; }
function ago(ts) {
  if (!ts) return "never";
  const s = (Date.now() - new Date(ts).getTime()) / 1000;
  if (s < 60) return "just now";
  if (s < 3600) return Math.floor(s / 60) + "m ago";
  if (s < 86400) return Math.floor(s / 3600) + "h ago";
  return Math.floor(s / 86400) + "d ago";
}
function when(ts) { return ts ? new Date(ts).toLocaleString() : ""; }
const STATUS_LABEL = { wanted: "Queued", downloading: "Downloading", done: "Downloaded", failed: "Failed", ignored: "Ignored", skipped: "Not grabbed", deleted: "Deleted" };
function pill(status) { return `<span class="pill ${esc(status)}">${esc(STATUS_LABEL[status] || status)}</span>`; }

function setToolbar(html) { toolbar.innerHTML = html; }
function stopPolling() { if (pollTimer) clearInterval(pollTimer); pollTimer = null; }
function poll(fn, ms) { stopPolling(); pollTimer = setInterval(fn, ms); }

// ---------------------------------------------------------------- modal
function modal(title, bodyHtml, { okText = "Save", danger = false, onOk, wide = false } = {}) {
  const bg = h(`<div class="modal-bg"><div class="modal" ${wide ? 'style="width:min(820px,100%)"' : ""}>
    <header><span>${esc(title)}</span><button class="small" data-x>✕</button></header>
    <div class="content">${bodyHtml}</div>
    <footer><button data-x>Cancel</button>${onOk ? `<button class="${danger ? "danger" : "primary"}" data-ok>${esc(okText)}</button>` : ""}</footer>
  </div></div>`);
  const close = () => bg.remove();
  bg.addEventListener("click", e => { if (e.target === bg || e.target.hasAttribute("data-x")) close(); });
  const okBtn = $("[data-ok]", bg);
  if (okBtn) okBtn.onclick = async () => {
    okBtn.disabled = true;
    try { if ((await onOk(bg)) !== false) close(); } catch { /* toast already shown */ } finally { okBtn.disabled = false; }
  };
  $("#modal-root").append(bg);
  const first = $("input,select", bg); if (first) first.focus();
  return bg;
}
function confirmBox(title, text, okText, onOk) {
  return modal(title, `<p>${text}</p>`, { okText, danger: true, onOk });
}

function profileOptions(selected) {
  return profilesCache.map(p => `<option value="${p.id}" ${p.id === selected ? "selected" : ""}>${esc(p.name)}</option>`).join("");
}
async function loadProfiles() { profilesCache = await api("/profiles"); return profilesCache; }

function formData(root) {
  const out = {};
  root.querySelectorAll("[name]").forEach(el => {
    if (el.type === "checkbox") out[el.name] = el.checked;
    else if (el.type === "number") out[el.name] = el.value === "" ? null : Number(el.value);
    else out[el.name] = el.value;
  });
  return out;
}

// ---------------------------------------------------------------- subscriptions
async function viewSubscriptions() {
  setToolbar(`<button class="primary" id="add-sub">＋ Add subscription</button>
    <button id="refresh-all">⟳ Check all now</button>
    <input id="filter" placeholder="Filter…" style="max-width:220px;margin-left:auto">`);
  $("#add-sub").onclick = addSubscriptionModal;
  $("#refresh-all").onclick = () => guard(() => api("/subscriptions/refresh-all", { method: "POST" }), "Checking every channel. Hold onto something.");

  const render = async () => {
    const subs = await api("/subscriptions");
    const f = ($("#filter")?.value || "").toLowerCase();
    const shown = subs.filter(s => s.name.toLowerCase().includes(f));
    if (!subs.length) {
      view.innerHTML = `<div class="empty"><div class="big">🕸️</div>
        <p>Nothing here but cobwebs.</p><p>Add a channel or playlist and Hoardarr will start squirreling away every new upload.</p>
        <button class="primary" onclick="addSubscriptionModal()">＋ Add your first subscription</button></div>`;
      return;
    }
    view.innerHTML = `<div class="cards">${shown.map(s => {
      const st = s.stats, pct = st.total ? Math.round(st.done / Math.max(1, st.total - (st.skipped || 0)) * 100) : 0;
      const flag = !s.enabled ? `<span class="pill disabled">Paused</span>` : s.last_error ? `<span class="pill failed">Error</span>`
        : s.refreshing ? `<span class="pill downloading">Checking…</span>` : st.queued ? `<span class="pill wanted">${st.queued} queued</span>` : "";
      return `<div class="card" data-id="${s.id}">
        <div class="poster" style="${s.thumbnail ? `background-image:url('${esc(s.thumbnail)}')` : ""}">
          ${s.thumbnail ? "" : `<div class="ph">▶</div>`}<div class="flag">${flag}</div></div>
        <div class="bar"><div style="width:${Math.min(100, pct)}%"></div></div>
        <div class="body"><div class="title" title="${esc(s.name)}">${esc(s.name)}</div>
        <div class="meta">${st.done} downloaded · ${bytes(st.bytes)}</div>
        <div class="meta">${s.kind === "playlist" ? "Playlist" : "Channel"} · checked ${ago(s.last_checked)}</div></div></div>`;
    }).join("")}</div>`;
    view.querySelectorAll(".card").forEach(c => c.onclick = () => location.hash = `#/subscriptions/${c.dataset.id}`);
  };
  $("#filter").oninput = render;
  await render();
  poll(render, 10000);
}

async function addSubscriptionModal() {
  await loadProfiles();
  let previewed = null;
  const m = modal("Add subscription", `
    <label class="field"><span>Channel or playlist URL</span>
      <div style="display:flex;gap:8px"><input name="url" placeholder="https://www.youtube.com/@SomeChannel"><button id="pv">Look up</button></div>
      <div class="hint">Channel URLs track the Videos tab. Want Shorts or streams? Paste the /shorts or /streams URL.</div></label>
    <div id="pv-out"></div>
    <div class="grid2">
      <label class="field"><span>Name</span><input name="name" placeholder="(from YouTube)"></label>
      <label class="field"><span>Quality profile</span><select name="profile_id">${profileOptions(profilesCache[0]?.id)}</select></label>
      <label class="field"><span>On first check, grab</span><select name="backfill">
        <option value="0">Nothing old, only future uploads</option>
        <option value="5" selected>The latest 5</option><option value="25">The latest 25</option>
        <option value="-1">Everything (godspeed, disk)</option></select></label>
      <label class="field"><span>Check every (minutes)</span><input type="number" name="check_interval" min="5" placeholder="default"></label>
    </div>
    <details><summary class="muted" style="cursor:pointer;margin-bottom:10px">Filters &amp; retention</summary>
      <div class="grid2">
        <label class="field"><span>Title must match (regex)</span><input name="title_include"></label>
        <label class="field"><span>Title must not match (regex)</span><input name="title_exclude" placeholder="e.g. #shorts|live"></label>
        <label class="field"><span>Min duration (seconds)</span><input type="number" name="min_duration" value="0"></label>
        <label class="field"><span>Max duration (seconds)</span><input type="number" name="max_duration" value="0"></label>
        <label class="field"><span>Delete downloads after (days)</span><input type="number" name="retention_days" value="0"><div class="hint">0 = keep forever, like a true hoarder.</div></label>
      </div></details>`, {
    okText: "Subscribe", onOk: async (root) => {
      const d = formData(root);
      if (!d.url) { toast("Need a URL. I'm good, not psychic.", "error"); return false; }
      d.backfill = Number(d.backfill); d.profile_id = Number(d.profile_id);
      for (const k of ["min_duration", "max_duration", "retention_days"]) d[k] = d[k] || 0;
      if (!d.name) delete d.name;
      if (!d.check_interval) delete d.check_interval;
      const s = await guard(() => api("/subscriptions", { method: "POST", body: d }), "Subscribed. The hoarding begins.");
      location.hash = `#/subscriptions/${s.id}`;
    },
  });
  const urlInput = $("[name=url]", m);
  $("#pv", m).onclick = async () => {
    const out = $("#pv-out", m);
    out.innerHTML = `<p class="muted">Summoning yt-dlp…</p>`;
    try {
      const p = await api("/subscriptions/preview", { method: "POST", body: { url: urlInput.value } });
      previewed = p;
      urlInput.value = p.url;
      if (!$("[name=name]", m).value) $("[name=name]", m).value = p.name;
      if (p.kind === "playlist") $("[name=backfill]", m).value = "-1";
      out.innerHTML = `<div class="preview">${p.poster ? `<img src="${esc(p.poster)}">` : ""}
        <div><b>${esc(p.name)}</b> <span class="pill">${p.kind}</span>
        <ul>${p.entries.map(e => `<li>${esc(e.title)}</li>`).join("") || "<li>No videos found (yet)</li>"}</ul></div></div>`;
    } catch (e) { out.innerHTML = `<p class="err-text">${esc(e.message)}</p>`; }
  };
}

async function viewSubscription(id) {
  await loadProfiles();
  let tab = "all";
  const render = async () => {
    let sub;
    try { sub = await api(`/subscriptions/${id}`); } catch { location.hash = "#/subscriptions"; return; }
    const vids = await api(`/subscriptions/${id}/videos`);
    const prof = profilesCache.find(p => p.id === sub.profile_id);
    const counts = vids.reduce((a, v) => (a[v.status] = (a[v.status] || 0) + 1, a), {});
    const tabs = [["all", "All", vids.length], ["done", "Downloaded", counts.done], ["queue", "Queue", (counts.wanted || 0) + (counts.downloading || 0)],
      ["skipped", "Not grabbed", counts.skipped], ["failed", "Failed", counts.failed], ["ignored", "Ignored", counts.ignored]];
    const shown = vids.filter(v => tab === "all" || (tab === "queue" ? ["wanted", "downloading"].includes(v.status) : v.status === tab));
    view.innerHTML = `
      <div class="detail-head">
        ${sub.thumbnail ? `<img src="${esc(sub.thumbnail)}">` : `<div class="noimg"></div>`}
        <div class="info">
          <h1 style="margin-bottom:4px">${esc(sub.name)} ${sub.enabled ? "" : `<span class="pill disabled">Paused</span>`}</h1>
          <div class="muted"><a href="${esc(sub.url)}" target="_blank" rel="noopener">${esc(sub.url)}</a></div>
          <div class="desc">${esc(sub.description || "")}</div>
          ${sub.last_error ? `<div class="err-text">Last check failed: ${esc(sub.last_error)}</div>` : ""}
          <div class="stats">
            <div><b>${sub.stats.done}</b><span>downloaded</span></div>
            <div><b>${bytes(sub.stats.bytes)}</b><span>on disk</span></div>
            <div><b>${esc(prof ? prof.name : "?")}</b><span>profile</span></div>
            <div><b>${sub.check_interval}m</b><span>check interval</span></div>
            <div><b>${sub.refreshing ? "now…" : ago(sub.last_checked)}</b><span>last checked</span></div>
            <div><b>📁 ${esc(sub.folder)}</b><span>folder</span></div>
          </div>
        </div>
      </div>
      <div class="tabs">${tabs.map(([k, l, n]) => `<button class="small ${tab === k ? "active" : ""}" data-tab="${k}">${l} ${n ? `(${n})` : ""}</button>`).join("")}</div>
      ${shown.length ? `<div class="table-wrap"><table><thead><tr><th class="hide-sm"></th><th>Title</th><th class="hide-sm">Uploaded</th><th class="hide-sm">Length</th><th>Status</th><th></th></tr></thead><tbody>
      ${shown.map(v => `<tr>
        <td class="hide-sm"><img class="thumb" loading="lazy" src="${v.status === "done" ? `/api/videos/${v.id}/thumb` : esc(v.thumbnail || "")}" onerror="this.style.visibility='hidden'"></td>
        <td><a href="${esc(v.url)}" target="_blank" rel="noopener">${esc(v.title)}</a>
          ${v.status === "downloading" ? `<div class="progress" style="margin-top:6px"><div style="width:${v.progress}%"></div></div><div class="hint">${v.progress}% ${esc(v.speed || "")} ${v.eta ? "· ETA " + esc(v.eta) : ""}</div>` : ""}
          ${v.error && ["failed", "ignored", "skipped"].includes(v.status) ? `<div class="err-text">${esc(v.error)}</div>` : ""}
          ${v.file_path ? `<div class="hint" title="${esc(v.file_path)}">${esc(v.file_path.split(/[\\/]/).pop())} · ${bytes(v.file_size)}</div>` : ""}</td>
        <td class="hide-sm nowrap">${ymd(v.upload_date)}</td><td class="hide-sm nowrap">${dur(v.duration)}</td>
        <td>${pill(v.status)}</td>
        <td class="actions">${videoActions(v)}</td></tr>`).join("")}
      </tbody></table></div>` : `<div class="empty">${sub.refreshing || !sub.last_checked ? "Checking the channel… the videos will rise shortly." : "Nothing in this pile."}</div>`}`;
    view.querySelectorAll("[data-tab]").forEach(b => b.onclick = () => { tab = b.dataset.tab; render(); });
    bindVideoActions(render);
  };

  setToolbar(`<button onclick="location.hash='#/subscriptions'">← Back</button>
    <button id="s-refresh">⟳ Check now</button>
    <button id="s-graball">⬇ Grab everything not grabbed</button>
    <button id="s-edit">✎ Edit</button>
    <button id="s-toggle"></button>
    <button class="danger" id="s-del">🗑 Delete</button>`);
  const sub0 = await api(`/subscriptions/${id}`);
  $("#s-toggle").textContent = sub0.enabled ? "⏸ Pause" : "▶ Resume";
  $("#s-refresh").onclick = async () => {
    $("#s-refresh").disabled = true;
    const p = api(`/subscriptions/${id}/refresh`, { method: "POST" });
    setTimeout(render, 300);
    try { const r = await p; toast(r.status === "ok" ? `Found ${r.wanted} new` : (r.error || r.status), r.status === "ok" ? "success" : "error"); }
    catch (e) { toast(e.message, "error"); }
    $("#s-refresh").disabled = false; render();
  };
  $("#s-graball").onclick = async () => { const r = await guard(() => api(`/subscriptions/${id}/grab-all`, { method: "POST" })); toast(`Queued ${r.queued}. Hope you bought the big drives.`, "success"); render(); };
  $("#s-toggle").onclick = async () => {
    const s = await api(`/subscriptions/${id}`);
    await guard(() => api(`/subscriptions/${id}`, { method: "PATCH", body: { enabled: !s.enabled } }));
    $("#s-toggle").textContent = s.enabled ? "▶ Resume" : "⏸ Pause"; render();
  };
  $("#s-edit").onclick = () => editSubscriptionModal(id, render);
  $("#s-del").onclick = () => confirmBox("Delete subscription", `Stop tracking <b>${esc(sub0.name)}</b>?<br><br>
      <label class="check"><input type="checkbox" id="del-files"> Also delete its folder <code>${esc(sub0.folder)}</code> from disk</label>`, "Delete",
    async (root) => {
      const files = $("#del-files", root).checked;
      await guard(() => api(`/subscriptions/${id}?delete_files=${files}`, { method: "DELETE" }), files ? "Deleted, files and all. Rest in pieces." : "Unsubscribed. Files left untouched.");
      location.hash = "#/subscriptions";
    });
  await render();
  poll(render, 3000);
}

function videoActions(v) {
  const b = [];
  if (["skipped", "failed", "ignored", "deleted"].includes(v.status)) b.push(`<button class="small" data-act="download" data-id="${v.id}">⬇ ${v.status === "failed" ? "Retry" : "Grab"}</button>`);
  if (v.status === "done") b.push(`<button class="small" data-act="download" data-id="${v.id}" title="Download again">⟳</button>`);
  if (["wanted", "downloading"].includes(v.status)) b.push(`<button class="small" data-act="cancel" data-id="${v.id}">✕ Cancel</button>`);
  if (["skipped", "failed", "wanted"].includes(v.status)) b.push(`<button class="small" data-act="ignore" data-id="${v.id}">Ignore</button>`);
  if (v.status === "done") b.push(`<button class="small danger" data-act="delfile" data-id="${v.id}">🗑</button>`);
  return b.join(" ");
}
function bindVideoActions(after) {
  view.querySelectorAll("[data-act]").forEach(btn => btn.onclick = async () => {
    const { act, id } = btn.dataset;
    if (act === "delfile") {
      return confirmBox("Delete file", "Delete this video and its sidecar files from disk?", "Delete", async () => {
        await guard(() => api(`/videos/${id}/file`, { method: "DELETE" }), "Gone. Like tears in rain.");
        after();
      });
    }
    btn.disabled = true;
    try {
      if (act === "download") await api(`/videos/${id}/download`, { method: "POST" });
      if (act === "cancel") await api(`/videos/${id}/cancel`, { method: "POST" });
      if (act === "ignore") await api(`/videos/${id}/ignore`, { method: "POST" });
    } catch (e) { toast(e.message, "error"); }
    after();
  });
}

async function editSubscriptionModal(id, after) {
  const s = await api(`/subscriptions/${id}`);
  modal("Edit subscription", `
    <div class="grid2">
      <label class="field"><span>Name</span><input name="name" value="${esc(s.name)}"></label>
      <label class="field"><span>Folder</span><input name="folder" value="${esc(s.folder)}"><div class="hint">Renaming won't move files already downloaded.</div></label>
      <label class="field"><span>Quality profile</span><select name="profile_id">${profileOptions(s.profile_id)}</select></label>
      <label class="field"><span>Check every (minutes)</span><input type="number" min="5" name="check_interval" value="${s.check_interval}"></label>
      <label class="field"><span>Title must match (regex)</span><input name="title_include" value="${esc(s.title_include)}"></label>
      <label class="field"><span>Title must not match (regex)</span><input name="title_exclude" value="${esc(s.title_exclude)}"></label>
      <label class="field"><span>Min duration (s)</span><input type="number" name="min_duration" value="${s.min_duration}"></label>
      <label class="field"><span>Max duration (s)</span><input type="number" name="max_duration" value="${s.max_duration}"></label>
      <label class="field"><span>Delete downloads after (days)</span><input type="number" name="retention_days" value="${s.retention_days}"><div class="hint">0 = forever</div></label>
    </div>
    <label class="check"><input type="checkbox" name="enabled" ${s.enabled ? "checked" : ""}> Enabled</label>`, {
    onOk: async (root) => {
      const d = formData(root); d.profile_id = Number(d.profile_id);
      await guard(() => api(`/subscriptions/${id}`, { method: "PATCH", body: d }), "Saved");
      after();
    },
  });
}

// ---------------------------------------------------------------- activity
async function viewActivity() {
  setToolbar(`<button id="retry-all">⟳ Retry all failed</button>`);
  $("#retry-all").onclick = async () => { const r = await guard(() => api("/failed/retry", { method: "POST" })); toast(`Re-queued ${r.queued}. Second chances all round.`, "success"); render(); };
  const render = async () => {
    const [q, f] = await Promise.all([api("/queue"), api("/failed")]);
    view.innerHTML = `<h1>Activity</h1><h2>Queue (${q.length})</h2>
      ${q.length ? `<div class="table-wrap"><table><thead><tr><th>Video</th><th class="hide-sm">Subscription</th><th>Status</th><th>Progress</th><th></th></tr></thead><tbody>
      ${q.map(v => `<tr><td><a href="${esc(v.url)}" target="_blank" rel="noopener">${esc(v.title)}</a></td>
        <td class="hide-sm"><a href="#/subscriptions/${v.sub_id}">${esc(v.sub_name)}</a></td><td>${pill(v.status)}</td>
        <td>${v.status === "downloading" ? `<div class="progress"><div style="width:${v.progress}%"></div></div><div class="hint">${v.progress}% ${esc(v.speed || "")} ${v.eta ? "· ETA " + esc(v.eta) : ""}</div>` : `<span class="muted">waiting its turn</span>`}</td>
        <td class="actions"><button class="small" data-act="cancel" data-id="${v.id}">✕</button></td></tr>`).join("")}
      </tbody></table></div>` : `<div class="empty">Queue's empty. The silence is deafening.</div>`}
      <h2>Failed (${f.length})</h2>
      ${f.length ? `<div class="table-wrap"><table><thead><tr><th>Video</th><th class="hide-sm">Subscription</th><th class="hide-sm">Attempts</th><th></th></tr></thead><tbody>
      ${f.map(v => `<tr><td><a href="${esc(v.url)}" target="_blank" rel="noopener">${esc(v.title)}</a><div class="err-text">${esc(v.error || "")}</div></td>
        <td class="hide-sm"><a href="#/subscriptions/${v.sub_id}">${esc(v.sub_name)}</a></td><td class="hide-sm">${v.attempts}</td>
        <td class="actions">${videoActions(v)}</td></tr>`).join("")}
      </tbody></table></div>` : `<div class="empty">No failures. Suspicious, honestly.</div>`}`;
    bindVideoActions(render);
  };
  await render();
  poll(render, 2000);
}

// ---------------------------------------------------------------- history
async function viewHistory() {
  let level = "";
  setToolbar(`<select id="lvl" style="max-width:180px"><option value="">Everything</option><option value="success">Downloads</option><option value="error">Errors</option><option value="warning">Warnings</option><option value="info">Info</option></select>
    <button class="danger" id="clear" style="margin-left:auto">Clear history</button>`);
  const render = async () => {
    const ev = await api(`/history?limit=300${level ? "&level=" + level : ""}`);
    view.innerHTML = `<h1>History</h1>${ev.length ? `<div class="table-wrap"><table><thead><tr><th>When</th><th></th><th>What happened</th><th class="hide-sm">Subscription</th></tr></thead><tbody>
      ${ev.map(e => `<tr><td title="${esc(when(e.ts))}" style="white-space:nowrap">${ago(e.ts)}</td><td><span class="pill ${esc(e.level)}">${esc(e.kind)}</span></td>
      <td>${esc(e.message)}</td><td class="hide-sm">${e.sub_id && e.sub_name ? `<a href="#/subscriptions/${e.sub_id}">${esc(e.sub_name)}</a>` : ""}</td></tr>`).join("")}
      </tbody></table></div>` : `<div class="empty">No history. A clean slate. Ominous.</div>`}`;
  };
  $("#lvl").onchange = e => { level = e.target.value; render(); };
  $("#clear").onclick = () => confirmBox("Clear history", "Erase all history? Your files stay put.", "Clear", async () => { await api("/history", { method: "DELETE" }); render(); });
  await render();
  poll(render, 5000);
}

// ---------------------------------------------------------------- profiles
async function viewProfiles() {
  setToolbar(`<button class="primary" id="add-prof">＋ Add profile</button>`);
  $("#add-prof").onclick = () => profileModal(null, render);
  async function render() {
    const ps = await loadProfiles();
    view.innerHTML = `<h1>Quality profiles</h1><div class="table-wrap"><table><thead><tr><th>Name</th><th>Quality</th><th class="hide-sm">Container</th><th class="hide-sm">Subtitles</th><th class="hide-sm">SponsorBlock</th><th></th></tr></thead><tbody>
      ${ps.map(p => `<tr><td><b>${esc(p.name)}</b></td>
        <td>${p.audio_only ? `Audio only (${esc(p.audio_format)})` : p.max_height ? `≤ ${p.max_height}p` : "Best available"}</td>
        <td class="hide-sm">${p.audio_only ? "-" : esc(p.container)}</td>
        <td class="hide-sm">${p.subtitles ? esc(p.subtitle_langs) : "-"}</td>
        <td class="hide-sm">${esc(p.sponsorblock || "-")}</td>
        <td class="actions"><button class="small" data-edit="${p.id}">✎</button> <button class="small danger" data-del="${p.id}">🗑</button></td></tr>`).join("")}
      </tbody></table></div>
      <p class="muted" style="max-width:720px">Tip: "Best" uses MKV because the best YouTube streams are often VP9/AV1 + Opus, which MP4 handles badly. MP4 profiles prefer H.264/AAC streams for maximum TV compatibility.</p>`;
    view.querySelectorAll("[data-edit]").forEach(b => b.onclick = () => profileModal(ps.find(p => p.id == b.dataset.edit), render));
    view.querySelectorAll("[data-del]").forEach(b => b.onclick = () => confirmBox("Delete profile", "Delete this profile?", "Delete",
      async () => { await guard(() => api(`/profiles/${b.dataset.del}`, { method: "DELETE" }), "Profile deleted"); render(); }));
  }
  await render();
  stopPolling();
}

function profileModal(p, after) {
  p = p || { name: "", max_height: 1080, container: "mp4", audio_only: 0, audio_format: "m4a", subtitles: 0, subtitle_langs: "en", sponsorblock: "" };
  const heights = [["", "Best available"], [2160, "2160p (4K)"], [1440, "1440p"], [1080, "1080p"], [720, "720p"], [480, "480p"], [360, "360p"]];
  modal(p.id ? "Edit profile" : "New profile", `
    <label class="field"><span>Name</span><input name="name" value="${esc(p.name)}"></label>
    <label class="check"><input type="checkbox" name="audio_only" ${p.audio_only ? "checked" : ""}> Audio only (podcasts, music, ASMR, you do you)</label>
    <div class="grid2">
      <label class="field"><span>Max resolution</span><select name="max_height">${heights.map(([v, l]) => `<option value="${v}" ${String(p.max_height ?? "") === String(v) ? "selected" : ""}>${l}</option>`).join("")}</select></label>
      <label class="field"><span>Container</span><select name="container">${["mp4", "mkv", "webm"].map(c => `<option ${p.container === c ? "selected" : ""}>${c}</option>`).join("")}</select></label>
      <label class="field"><span>Audio format (audio only)</span><select name="audio_format">${["m4a", "mp3", "opus", "flac"].map(c => `<option ${p.audio_format === c ? "selected" : ""}>${c}</option>`).join("")}</select></label>
      <label class="field"><span>Subtitle languages</span><input name="subtitle_langs" value="${esc(p.subtitle_langs)}"><div class="hint">Comma separated, e.g. en,de</div></label>
    </div>
    <label class="check"><input type="checkbox" name="subtitles" ${p.subtitles ? "checked" : ""}> Download subtitles as .srt sidecars</label>
    <label class="field"><span>SponsorBlock: cut these segments</span><input name="sponsorblock" value="${esc(p.sponsorblock)}" placeholder="sponsor,selfpromo,interaction">
      <div class="hint">Categories: sponsor, intro, outro, selfpromo, preview, filler, interaction, music_offtopic. Leave empty to keep the ads, you monster.</div></label>`, {
    onOk: async (root) => {
      const d = formData(root);
      d.max_height = d.max_height ? Number(d.max_height) : null;
      if (p.id) await guard(() => api(`/profiles/${p.id}`, { method: "PUT", body: d }), "Saved");
      else await guard(() => api("/profiles", { method: "POST", body: d }), "Profile created");
      after();
    },
  });
}

// ---------------------------------------------------------------- settings
async function viewSettings() {
  setToolbar(`<button class="primary" id="save">Save settings</button>`);
  stopPolling();
  const [s, st] = await Promise.all([api("/settings"), api("/status")]);
  view.innerHTML = `<h1>Settings</h1><div class="panel" id="sform">
    <h2 style="margin-top:0">Downloads</h2>
    <div class="grid2">
      <label class="field"><span>Concurrent downloads</span><input type="number" min="1" max="10" name="concurrent_downloads" value="${s.concurrent_downloads}"></label>
      <label class="field"><span>Bandwidth limit per download</span><input name="rate_limit" value="${esc(s.rate_limit)}" placeholder="e.g. 5M (empty = unlimited)"></label>
      <label class="field"><span>Auto-retry failed downloads (attempts)</span><input type="number" min="1" name="max_attempts" value="${s.max_attempts}"></label>
      <label class="field"><span>Default check interval (minutes)</span><input type="number" min="5" name="default_check_interval" value="${s.default_check_interval}"></label>
      <label class="field"><span>Videos to scan on first check</span><input type="number" min="1" name="initial_scan_limit" value="${s.initial_scan_limit}"></label>
      <label class="field"><span>Videos to scan on later checks</span><input type="number" min="1" name="refresh_scan_limit" value="${s.refresh_scan_limit}"></label>
    </div>
    <h2>Library</h2>
    <label class="field"><span>File naming</span><select name="naming_style">
      <option value="season_year" ${s.naming_style === "season_year" ? "selected" : ""}>Channel - S2026E112901 - Title [id] (Jellyfin / Kodi / Plex)</option>
      <option value="date" ${s.naming_style === "date" ? "selected" : ""}>Channel - 2026-11-29 - Title [id] (Plex date-based)</option></select></label>
    <label class="check"><input type="checkbox" name="write_nfo" ${s.write_nfo ? "checked" : ""}> Write .nfo metadata (Jellyfin / Kodi / Emby)</label>
    <label class="check"><input type="checkbox" name="write_thumbnails" ${s.write_thumbnails ? "checked" : ""}> Save thumbnails next to each video</label>
    <h2>YouTube account</h2>
    <label class="check"><input type="checkbox" name="use_cookies" ${s.use_cookies ? "checked" : ""}> Use cookies.txt for members-only / age-gated videos you can already watch</label>
    <div class="hint">Put a Netscape-format cookies.txt in your /config folder. Status: ${st.cookies_present ? "✅ found" : "❌ not found"}. Use a throwaway account if you value it.</div>
    <h2>About</h2>
    <div class="muted">Hoardarr ${esc(st.version)} · yt-dlp ${esc(st.yt_dlp || "?")} · Media folder <code>${esc(st.media_dir)}</code>
    ${st.disk ? ` · ${bytes(st.disk.free)} free of ${bytes(st.disk.total)}` : ""}</div>
  </div>`;
  $("#save").onclick = async () => {
    const d = formData($("#sform"));
    await guard(() => api("/settings", { method: "PUT", body: d }), "Settings saved");
  };
}

// ---------------------------------------------------------------- router
async function route() {
  stopPolling();
  document.body.classList.remove("nav-open");
  const parts = (location.hash.replace(/^#\/?/, "") || "subscriptions").split("/");
  document.querySelectorAll("[data-nav]").forEach(a => a.classList.toggle("active", a.dataset.nav === parts[0]));
  view.innerHTML = `<p class="muted">Loading…</p>`;
  try {
    if (parts[0] === "subscriptions" && parts[1]) await viewSubscription(Number(parts[1]));
    else if (parts[0] === "activity") await viewActivity();
    else if (parts[0] === "history") await viewHistory();
    else if (parts[0] === "profiles") await viewProfiles();
    else if (parts[0] === "settings") await viewSettings();
    else await viewSubscriptions();
  } catch (e) {
    view.innerHTML = `<div class="empty"><div class="big">⚰️</div><p>Something died: ${esc(e.message)}</p></div>`;
  }
}

async function heartbeat() {
  try {
    const st = await api("/status");
    const n = (st.videos.wanted || 0) + (st.videos.downloading || 0);
    const b = $("#queue-badge"); b.textContent = n; b.classList.toggle("hidden", !n);
    $("#sidebar-foot").innerHTML = `${st.subscriptions} subscriptions · ${st.videos.done || 0} hoarded<br>${st.disk ? bytes(st.disk.free) + " free" : ""}<br>v${esc(st.version)}`;
  } catch { /* server napping */ }
}

$("#menu-btn").onclick = () => document.body.classList.toggle("nav-open");
window.addEventListener("hashchange", route);
window.addSubscriptionModal = addSubscriptionModal;
route();
heartbeat();
setInterval(heartbeat, 5000);
