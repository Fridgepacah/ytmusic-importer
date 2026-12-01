"use strict";

// =====================================================================
// Helpers
// =====================================================================
const $ = s => document.querySelector(s);
const ESC = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ESC[c]);
const VERDICTS = ["safe", "good", "manual", "review", "bad", "not_found", "error", "skipped", "pending"];
const LABELS = {
  safe: "Safe", good: "Good", manual: "Manual", review: "Review", bad: "Bad",
  not_found: "Not found", error: "Error", skipped: "Skipped", pending: "Pending",
};
const VERDICT_HELP = {
  safe: "confident match", good: "good match", manual: "picked by hand", review: "needs a check",
  bad: "probably wrong", not_found: "not found", error: "error, retried on the next run",
  skipped: "excluded", pending: "not searched yet",
};
const PHASES = { connect: "Connecting…", search: "Searching", add: "Adding" };
const ADDABLE = new Set(["safe", "good", "manual"]);
const NEEDS_REVIEW = new Set(["review", "bad", "not_found"]);
const VIDEO_ID = /^[A-Za-z0-9_-]{11}$/;
const thumbOf = m => m && (m.thumb || (VIDEO_ID.test(m.video_id || "") ? `https://i.ytimg.com/vi/${m.video_id}/default.jpg` : ""));
const watchUrl = id => `https://music.youtube.com/watch?v=${encodeURIComponent(id)}`;
const verdictColor = v => `var(--v-${VERDICTS.includes(v) ? v : "pending"})`;
const label = v => LABELS[v] || v;
const plural = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;

function fmtDur(s) {
  s = Math.max(0, Math.round(s));
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m}m ${String(s % 60).padStart(2, "0")}s`;
  return `${Math.floor(m / 60)}h ${String(m % 60).padStart(2, "0")}m`;
}

async function api(path, body) {
  const opts = body === undefined ? {} : {
    method: "POST", body: JSON.stringify(body),
    headers: { "Content-Type": "application/json", "X-Requested-With": "ytmi" },
  };
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), 90000);
  let r;
  try { r = await fetch(path, Object.assign(opts, { signal: ctrl.signal })); }
  catch (e) {
    throw new Error(e.name === "AbortError" ? "The importer did not answer in time. Try again."
                                            : "Can't reach the importer: is it still running?");
  } finally { clearTimeout(timer); }
  const d = await r.json().catch(() => ({}));
  if (!r.ok) {
    const e = new Error(d.message || r.statusText);
    e.code = d.error;
    throw e;
  }
  return d;
}

function toast(msg, kind = "info", action, ms = 5000) {
  const el = document.createElement("div");
  el.className = `toast ${kind}`;
  const text = document.createElement("span");
  text.className = "grow"; text.textContent = msg;
  el.appendChild(text);
  if (action) {
    const b = document.createElement("button");
    b.className = "btn sm primary"; b.textContent = action.label;
    b.onclick = () => { el.remove(); action.fn(); };
    el.appendChild(b);
  }
  const x = document.createElement("button");
  x.className = "btn sm ghost"; x.textContent = "✕"; x.onclick = () => el.remove();
  el.appendChild(x);
  $("#toasts").appendChild(el);
  if (kind === "error" && ms) ms = Math.max(ms, 12000);
  if (ms) setTimeout(() => el.remove(), action ? ms * 2 : ms);
}
const clearErrorToasts = () => document.querySelectorAll("#toasts .toast.error").forEach(t => t.remove());
const fail = e => {
  if (e.code === "not_signed_in") return toast(e.message, "error", { label: "Sign in", fn: openSignIn });
  if (e.code === "locked") return toast(e.message, "error", { label: "Unlock", fn: openUnlock });
  toast(e.message || String(e), "error");
};

// =====================================================================
// State
// =====================================================================
const S = {
  rows: [], byKey: new Map(), view: [], filter: "all", q: "",
  sel: null, multi: new Set(), anchor: null,
  job: { running: false }, playlist: {}, list: {}, settings: {}, account: {},
  detail: null, drawer: false, playing: null, rate: [], msg: null, queryKey: null,
  resumeKind: null, namedFor: null,
};

function setState(st) {
  S.rows = st.rows;
  S.byKey = new Map(S.rows.map((r, i) => [r.key, i]));
  S.playlist = st.playlist; S.list = st.list || {}; S.settings = st.settings; S.account = st.account;
  S.job = st.job || { running: false };
  if (st.logs) { $("#logbox").textContent = ""; st.logs.forEach(addLog); }
  if (st.load_error) toast(st.load_error, "error");
  $("#optReview").checked = !!st.settings.include_review;
  $("#optWorkers").value = String(st.settings.workers || 3);
  $("#plPrivacy").value = (st.settings.privacy || "private").toLowerCase();
  if (S.sel && !S.byKey.has(S.sel)) closeDrawer();
  S.multi = new Set([...S.multi].filter(k => S.byKey.has(k)));
  renderAll();
}
async function refresh() { setState(await api("/api/state")); }

// =====================================================================
// Side panel
// =====================================================================
const fileName = p => (p || "").split(/[\\/]/).pop();

function renderAccount() {
  const a = S.account || {};
  let dot = "bad", who = "Not signed in", where = "Sign in to search and add songs.";
  if (a.signed_in) {
    dot = a.error ? "warn" : "ok";
    who = a.name ? `${a.name}${a.handle ? " · " + a.handle : ""}` : (a.checked ? "Signed in" : "Signed in (checking…)");
    where = a.error ? a.error : (a.stored === "browser" ? `Using ${a.where}` : `Stored in the ${a.where}`);
  } else if (a.locked) {
    dot = "warn"; who = "Locked"; where = "Enter your passphrase to unlock the sign-in.";
  } else if (a.error) {
    dot = "warn"; who = "Sign-in unavailable"; where = a.error;
  }
  $("#dotAuth").className = "dot " + dot;
  $("#authWho").textContent = who;
  $("#authWhere").textContent = where;
  $("#authWhere").title = where;
  $("#signInBtn").hidden = !!a.signed_in || !!a.locked;
  $("#unlockBtn").hidden = !a.locked;
  $("#checkBtn").hidden = !a.signed_in;
  $("#signOutBtn").hidden = !a.stored;
}

function renderSide() {
  const l = S.list || {};
  $("#listName").textContent = l.name || "No song list yet";
  $("#listName").title = l.path || "";
  $("#listCount").textContent = !l.path ? "Open a file, or paste a list."
    : !l.exists ? "File not found." : `${plural(S.rows.length, "song")} · ${l.type || "list"}`;
  $("#dotList").className = "dot " + (l.exists && S.rows.length ? "ok" : "bad");
  $("#editListBtn").textContent = l.path ? "Edit" : "Paste a list";
  $("#editListBtn").hidden = !!l.path && !l.editable;
  // The playlist is named after the file, unless you type something else
  if (!S.playlist.id && l.path && S.namedFor !== l.path) {
    S.namedFor = l.path;
    $("#plNameIn").value = l.default_name || "";
  }
  renderAccount();

  const pl = S.playlist || {};
  const linked = !!pl.id;
  $("#plLinked").hidden = !linked; $("#plNew").hidden = linked;
  if (linked) {
    $("#plName").textContent = pl.name; $("#plDesc").textContent = pl.description || "";
    $("#plOpen").href = pl.url;
    $("#plPill").hidden = false; $("#plPill").href = pl.url; $("#plPill").textContent = "♫ " + pl.name;
  } else $("#plPill").hidden = true;

  const run = S.job.running;
  ["#allBtn", "#searchBtn", "#addBtn", "#exportBtn", "#projBtn", "#editListBtn", "#openFileBtn", "#signInBtn", "#signOutBtn"]
    .forEach(s => $(s).disabled = run);
  $("#stopBtn").hidden = !run;
}

// =====================================================================
// Counters + filter
// =====================================================================
// Group filters use names that no verdict uses ("review" is also a verdict)
const FILTERS = {
  all: () => true,
  doubtful: r => NEEDS_REVIEW.has(r.verdict) && !r.added,
  ready: r => ADDABLE.has(r.verdict) && !r.added,
  added: r => r.added,
};
VERDICTS.forEach(v => FILTERS[v] = r => r.verdict === v);

function renderChips() {
  const c = { all: S.rows.length, doubtful: 0, ready: 0, added: 0 };
  VERDICTS.forEach(v => c[v] = 0);
  for (const r of S.rows) {
    c[r.verdict]++;
    if (r.added) c.added++;
    else if (NEEDS_REVIEW.has(r.verdict)) c.doubtful++;
    else if (ADDABLE.has(r.verdict)) c.ready++;
  }
  const chip = (f, text, dot) => (f === "all" || c[f] || S.filter === f)
    ? `<button class="chip ${S.filter === f ? "on" : ""}" data-f="${f}" title="${esc(dot ? VERDICT_HELP[f] : "")}">` +
      `${dot ? `<span class="dot" style="background:${verdictColor(f)}"></span>` : ""}${esc(text)} <b>${c[f]}</b></button>`
    : "";
  $("#chips").innerHTML = chip("all", "All") + chip("doubtful", "Needs review") + chip("ready", "Ready") +
    chip("added", "In playlist") + `<span style="width:8px"></span>` + VERDICTS.map(v => chip(v, label(v), true)).join("");
  $("#reviewBtn").disabled = !c.doubtful;
}

function computeView() {
  const f = FILTERS[S.filter] || FILTERS.all;
  const q = S.q.trim().toLowerCase();
  S.view = [];
  for (const r of S.rows) {
    if (!f(r)) continue;
    if (q) {
      const hay = (r.artist + " " + r.title + " " + (r.match ? r.match.title + " " + r.match.artist : "")).toLowerCase();
      if (!hay.includes(q)) continue;
    }
    S.view.push(r);
  }
}

// =====================================================================
// Virtual table (only the visible rows are in the DOM)
// =====================================================================
const RH = 40;
const vp = $("#vp"), rowsEl = $("#rows"), spacer = $("#spacer");
let lastRange = "";

function rowHtml(r, i) {
  const m = r.match;
  let match = "";
  if (m && m.video_id) {
    match = `<img loading="lazy" alt="" src="${esc(thumbOf(m))}"><span class="mt">${esc(m.title)} <span class="ma">— ${esc(m.artist)}</span></span>`;
  } else if (r.verdict === "error" && r.error) {
    match = `<span class="err mt">${esc(r.error.slice(0, 120))}</span>`;
  }
  const cls = ["trow", "cols"];
  if (r.key === S.sel) cls.push("sel");
  if (S.multi.has(r.key)) cls.push("multi");
  return `<div class="${cls.join(" ")}" data-i="${i}" style="--vc:${verdictColor(r.verdict)}">` +
    `<span class="num c-line">${Number(r.line) || ""}</span><span class="c-artist">${esc(r.artist)}</span><span class="c-title">${esc(r.title)}</span>` +
    `<span><span class="badge" style="--vc:${verdictColor(r.verdict)}" title="${esc(VERDICT_HELP[r.verdict])}">${esc(label(r.verdict))}</span></span>` +
    `<span class="num c-score">${esc(r.score ?? "")}</span><span class="c-match">${match}</span><span class="c-added">${r.added ? "✓" : ""}</span></div>`;
}

function renderTable(force) {
  const n = S.view.length;
  spacer.style.height = `${n * RH}px`;
  const top = vp.scrollTop, h = vp.clientHeight || 600;
  const start = Math.max(0, Math.floor(top / RH) - 8);
  const end = Math.min(n, Math.ceil((top + h) / RH) + 8);
  const range = `${start}:${end}:${n}`;
  if (!force && range === lastRange) return;
  lastRange = range;
  rowsEl.style.transform = `translateY(${start * RH}px)`;
  let html = "";
  for (let i = start; i < end; i++) html += rowHtml(S.view[i], i);
  rowsEl.innerHTML = html;
  renderEmpty();
}
vp.addEventListener("scroll", () => requestAnimationFrame(() => renderTable(false)), { passive: true });
const resizeObserver = new ResizeObserver(() => renderTable(true));
resizeObserver.observe(vp);

function renderEmpty() {
  const el = $("#empty");
  if (S.rows.length === 0) {
    const s1 = !!(S.list.exists && S.rows.length > 0), s2 = !!(S.account && S.account.signed_in);
    const list = S.list.exists && !S.rows.length
      ? `${esc(S.list.name)} has no songs in a format the importer understands yet.` : "Text, Markdown, CSV, M3U or XSPF, or your Spotify data export. You can also drop a file onto the window.";
    el.innerHTML = `<div class="box"><h2>Let's get started</h2><div class="muted">Three steps and your list becomes a playlist.</div>
      <div class="steps">
        <div class="step ${s1 ? "done" : ""}"><span class="n">${s1 ? "✓" : 1}</span><span class="grow">Choose your song list<div class="faint small">${list}</div></span><button class="btn sm" data-act="file">Open a file…</button><button class="btn sm" data-act="spotify">From Spotify…</button><button class="btn sm" data-act="list">Paste a list</button></div>
        <div class="step ${s2 ? "done" : ""}"><span class="n">${s2 ? "✓" : 2}</span><span class="grow">Sign in to YouTube Music</span>${s2 ? "" : `<button class="btn sm" data-act="auth">Sign in</button>`}</div>
        <div class="step"><span class="n">3</span><span class="grow">Search, review the doubtful ones, add</span></div>
      </div></div>`;
    el.hidden = false;
  } else if (S.view.length === 0) {
    el.innerHTML = `<div class="box muted">No song matches the filter.</div>`;
    el.hidden = false;
  } else el.hidden = true;
}

let renderQueued = false;
function scheduleRender() {
  if (renderQueued) return;
  renderQueued = true;
  setTimeout(() => { renderQueued = false; computeView(); renderChips(); renderTable(true); renderBulk(); }, 120);
}
function renderAll() { computeView(); renderSide(); renderChips(); renderTable(true); renderBulk(); renderProgress(); }

function renderBulk() {
  const n = S.multi.size;
  $("#bulk").classList.toggle("on", n > 1);
  $("#bulkN").textContent = `${n} selected`;
}

// Selection
rowsEl.addEventListener("click", e => {
  const el = e.target.closest(".trow"); if (!el) return;
  const i = +el.dataset.i, r = S.view[i]; if (!r) return;
  if (e.shiftKey && S.anchor != null) {
    const a = S.view.findIndex(x => x.key === S.anchor);
    const [lo, hi] = a < 0 ? [i, i] : [Math.min(a, i), Math.max(a, i)];
    if (!(e.ctrlKey || e.metaKey)) S.multi.clear();
    for (let k = lo; k <= hi; k++) S.multi.add(S.view[k].key);
    renderTable(true); renderBulk(); return;
  }
  if (e.ctrlKey || e.metaKey) {
    if (S.multi.size === 0 && S.sel) S.multi.add(S.sel);
    S.multi.has(r.key) ? S.multi.delete(r.key) : S.multi.add(r.key);
    S.anchor = r.key; renderTable(true); renderBulk(); return;
  }
  S.multi.clear(); S.anchor = r.key;
  select(r.key, true);
});
$("#chips").addEventListener("click", e => {
  const b = e.target.closest("[data-f]"); if (!b) return;
  S.filter = S.filter === b.dataset.f && b.dataset.f !== "all" ? "all" : b.dataset.f;
  vp.scrollTop = 0; computeView(); renderChips(); renderTable(true);
});
let qTimer;
$("#q").addEventListener("input", e => {
  clearTimeout(qTimer);
  qTimer = setTimeout(() => { S.q = e.target.value; vp.scrollTop = 0; computeView(); renderTable(true); }, 90);
});
$("#bulk").addEventListener("click", async e => {
  const b = e.target.closest("[data-bulk]"); if (!b) return;
  try { await api("/api/action", { action: b.dataset.bulk, keys: [...S.multi] }); S.multi.clear(); renderBulk(); }
  catch (err) { fail(err); }
});
$("#bulkClear").onclick = () => { S.multi.clear(); renderTable(true); renderBulk(); };
$("#empty").addEventListener("click", e => {
  const b = e.target.closest("[data-act]"); if (!b) return;
  if (b.dataset.act === "list") openList();
  else if (b.dataset.act === "file") $("#fileInput").click();
  else if (b.dataset.act === "spotify") openSpotify();
  else openSignIn();
});

function ensureVisible(key) {
  const i = S.view.findIndex(r => r.key === key); if (i < 0) return;
  const top = i * RH, h = vp.clientHeight;
  if (top < vp.scrollTop) vp.scrollTop = top - RH;
  else if (top + RH > vp.scrollTop + h) vp.scrollTop = top - h + RH * 2;
}

// =====================================================================
// Review panel
// =====================================================================
let detailSeq = 0;
async function select(key, open) {
  if (key !== S.sel) {
    S.msg = null;
    if (S.detail && S.detail.key !== key) {
      S.detail = null; S.playing = null;
      $("#dBody").innerHTML = `<div class="muted small">Loading…</div>`;
    }
  }
  S.sel = key;
  if (open) S.drawer = true;
  ensureVisible(key); renderTable(true);
  if (!S.drawer) return;
  $("#drawer").classList.add("on");
  const seq = ++detailSeq;
  const r = S.rows[S.byKey.get(key)];
  if (r) renderDrawerHead(r);       // show what we know right away
  try {
    const d = await api("/api/song?key=" + encodeURIComponent(key));
    if (seq !== detailSeq) return;
    S.detail = d; renderDrawer();
  } catch (e) { fail(e); }
}
function closeDrawer() {
  S.drawer = false; S.detail = null; S.playing = null;
  $("#drawer").classList.remove("on");
  $("#dBody").textContent = "";
  vp.focus({ preventScroll: true });
}
function renderDrawerHead(r) {
  const i = S.view.findIndex(x => x.key === r.key);
  $("#dPos").textContent = `line ${r.line}${i >= 0 ? `  ·  ${i + 1} of ${S.view.length}` : ""}`;
  $("#dTitle").textContent = r.title;
  $("#dArtist").textContent = r.artist;
  $("#dStatus").innerHTML = `<span class="badge" style="--vc:${verdictColor(r.verdict)}">${esc(label(r.verdict))}</span>` +
    `<span class="muted small">${esc(VERDICT_HELP[r.verdict])}${r.score != null ? " · score " + esc(r.score) : ""}${r.added ? " · already in the playlist" : ""}</span>`;
  if (S.queryKey !== r.key) { S.queryKey = r.key; $("#dQuery").value = `${r.artist} ${r.title}`; $("#dLink").value = ""; }
}
function scoreVerdict(s) { return s >= 250 ? "safe" : s >= 200 ? "good" : s >= 150 ? "review" : "bad"; }

function renderDrawer(msg) {
  const d = S.detail; if (!d) return;
  if (msg !== undefined) S.msg = { key: d.key, text: msg };
  msg = S.msg && S.msg.key === d.key ? S.msg.text : "";
  renderDrawerHead(d);
  const cur = d.match && d.match.video_id;
  const cands = d.alternatives || [];
  let html = "";
  if (S.playing && VIDEO_ID.test(S.playing)) {
    html += `<div class="player"><button class="btn sm x" id="pClose">✕</button><iframe src="https://www.youtube-nocookie.com/embed/${S.playing}?autoplay=1&rel=0" allow="autoplay; encrypted-media; picture-in-picture" allowfullscreen referrerpolicy="strict-origin-when-cross-origin" sandbox="allow-scripts allow-same-origin allow-presentation allow-popups"></iframe></div>`;
  }
  if (msg) html += `<div class="muted small">${esc(msg)}</div>`;
  if (!cands.length) html += `<div class="muted">No saved results: search with your own words or paste a link.</div>`;
  html += `<div class="cands">` + cands.map((c, i) => {
    const isCur = c.video_id === cur;
    const meta = [c.artist, c.album, c.duration].filter(Boolean).map(esc).join(" · ");
    const scoreColor = c.score != null ? verdictColor(scoreVerdict(c.score)) : "var(--muted)";
    return `<div class="cand ${isCur ? "current" : ""}" data-ci="${i}">
      ${thumbOf(c) ? `<img loading="lazy" alt="" src="${esc(thumbOf(c))}">` : `<span class="thumb-ph"></span>`}
      <div style="min-width:0"><div class="t" title="${esc(c.title)}">${esc(c.title)}</div><div class="a" title="${meta}">${meta}</div>
        ${isCur ? `<div class="small" style="color:var(--v-manual)">● current match</div>` : ""}</div>
      <div class="side"><span class="score" style="color:${scoreColor}">${c.score ?? "—"}</span>
        <div class="btns"><button class="btn sm" data-play="${i}" title="Play (Shift+${i + 1})">▶</button><button class="btn sm ${i === 0 ? "primary" : ""}" data-use="${i}" title="Use this (${i + 1})">Use${i < 9 ? ` <span class="k">${i + 1}</span>` : ""}</button></div></div>
    </div>`;
  }).join("") + `</div>`;
  if (cur) html += `<a class="small" href="${watchUrl(cur)}" target="_blank" rel="noopener noreferrer">Open the current match on YouTube Music ↗</a>`;
  $("#dBody").innerHTML = html;
  $("#dAccept").disabled = !cur;
  const pc = $("#pClose"); if (pc) pc.onclick = () => play(S.playing);
}
function play(id) { S.playing = S.playing === id ? null : id; renderDrawer(); }
$("#dBody").addEventListener("mouseleave", e => {
  if (e.target.classList && e.target.classList.contains("player") &&
      document.activeElement && document.activeElement.tagName === "IFRAME") {
    document.activeElement.blur();
    vp.focus({ preventScroll: true });
  }
}, true);

$("#dBody").addEventListener("click", e => {
  const p = e.target.closest("[data-play]"), u = e.target.closest("[data-use]");
  const cands = (S.detail && S.detail.alternatives) || [];
  if (p) { const c = cands[+p.dataset.play]; if (c) play(c.video_id); return; }
  if (u) { useCand(+u.dataset.use); return; }
  const card = e.target.closest("[data-ci]");
  if (card && e.detail === 2) useCand(+card.dataset.ci);
});

function neighbour(delta, key = S.sel) {
  const i = S.view.findIndex(r => r.key === key);
  const j = i + delta;
  return j >= 0 && j < S.view.length ? S.view[j].key : null;
}
let acting = false;
async function act(action, extra, msg) {
  const key = S.sel; if (!key || acting) return;      // one action at a time
  acting = true;
  const next = neighbour(1);
  S.playing = null;
  try { await api("/api/action", Object.assign({ action, keys: [key] }, extra || {})); }
  catch (e) { return fail(e); }
  finally { acting = false; }
  // the table updates through the live events; meanwhile move on
  if (next) select(next, true); else { toast("That was the last one.", "ok"); select(key, true); }
  if (msg) toast(msg, "ok", null, 1800);
}
function useCand(i) {
  if (!S.detail || S.detail.key !== S.sel) return;     // still loading this song
  const c = S.detail.alternatives[i];
  if (c) act("choose", { candidate: c }, `Picked: ${c.title} — ${c.artist}`);
}
$("#dAccept").onclick = () => act("accept", null, "Accepted");
$("#dReject").onclick = () => act("reject", null, "Excluded");
$("#dReset").onclick = () => act("reset", null, "Will be searched again on the next run");
$("#dClose").onclick = closeDrawer;
$("#dPrev").onclick = () => { const k = neighbour(-1); if (k) select(k, true); };
$("#dNext").onclick = () => { const k = neighbour(1); if (k) select(k, true); };

async function customSearch() {
  const key = S.sel, q = $("#dQuery").value.trim(); if (!key || !q) return;
  $("#dSearch").disabled = true;
  renderDrawer("Searching…");
  try {
    const res = await api("/api/search", { key, query: q });
    if (key !== S.sel) return;
    S.detail = await api("/api/song?key=" + encodeURIComponent(key));
    renderDrawer(`${plural(res.results.length, "result")} for “${q}”: press 1–9 to use one`);
    if (document.activeElement === $("#dQuery")) $("#dQuery").blur();
  } catch (e) { fail(e); renderDrawer(""); }
  finally { $("#dSearch").disabled = false; }
}
$("#dSearch").onclick = customSearch;
$("#dQuery").addEventListener("keydown", e => { if (e.key === "Enter") { e.preventDefault(); customSearch(); } });

async function useLink() {
  const key = S.sel, link = $("#dLink").value.trim(); if (!key || !link) return;
  $("#dLinkBtn").disabled = true;
  try {
    const next = neighbour(1);
    const r = await api("/api/lookup", { key, link });
    $("#dLink").value = "";
    $("#dLink").blur();
    toast(`Picked: ${r.candidate.title}`, "ok", null, 2000);
    select(next || key, true);
  } catch (e) { fail(e); }
  finally { $("#dLinkBtn").disabled = false; }
}
$("#dLinkBtn").onclick = useLink;
$("#dLink").addEventListener("keydown", e => { if (e.key === "Enter") { e.preventDefault(); useLink(); } });

function reviewDoubts() {
  S.filter = "doubtful"; S.q = ""; $("#q").value = "";
  computeView(); renderChips(); renderTable(true);
  if (!S.view.length) return toast("Nothing to review.");
  vp.scrollTop = 0; select(S.view[0].key, true);
}
$("#reviewBtn").onclick = reviewDoubts;

// =====================================================================
// Jobs
// =====================================================================
function jobParams(kind) {
  return {
    kind, include_review: $("#optReview").checked, redo: $("#optRedo").checked,
    workers: +$("#optWorkers").value,
    playlist: { name: $("#plNameIn").value, description: $("#plDescIn").value,
                privacy: $("#plPrivacy").value, existing: $("#plExisting").value },
  };
}
async function startJob(kind) {
  try { await api("/api/job", jobParams(kind)); }
  catch (e) {
    if (e.code === "need_name") $("#plNameIn").focus();
    fail(e);
  }
}
$("#allBtn").onclick = () => startJob("all");
$("#searchBtn").onclick = () => startJob("search");
$("#addBtn").onclick = () => startJob("add");
$("#stopBtn").onclick = () => api("/api/stop", {}).catch(fail);

function renderProgress() {
  const j = S.job, on = !!j.running;
  $("#prog").classList.toggle("on", on);
  if (!on) return;
  const total = j.total || 0, done = j.done || 0;
  $("#progPhase").textContent = PHASES[j.phase] || PHASES.connect;
  $("#progCount").textContent = total ? `${done} / ${total}` : "";
  $("#progBar").classList.toggle("indet", !total);
  $("#progBar").firstElementChild.style.width = total ? `${(done / total) * 100}%` : "";
  // speed and time left, from the last 60 seconds
  const now = performance.now() / 1000, rs = S.rate.filter(x => now - x[0] < 60);
  let eta = "";
  if (rs.length > 1 && total) {
    const [t0, d0] = rs[0], [t1, d1] = rs[rs.length - 1];
    const v = (d1 - d0) / (t1 - t0);
    if (v > 0) eta = `${v.toFixed(1)}/s · about ${fmtDur((total - done) / v)} left`;
  }
  $("#progEta").textContent = eta;
}

function onJob(j) {
  const was = S.job.running;
  S.job = j; S.rate = [];
  renderSide(); renderProgress();
  if (was && !j.running) {
    if (j.result === "stopped") toast("Stopped. Progress is saved: resume any time.", "warn");
    else if (j.result === "error" && j.code === "auth") {
      // Sign in again, then offer to carry on where it stopped
      S.resumeKind = j.kind;
      toast("YouTube Music no longer accepts your sign-in. Progress is saved.", "error",
            { label: "Sign in again", fn: openSignIn }, 0);
    }
    else if (j.result === "error") toast(j.error, "error", null, 0);
    else {
      const msg = j.kind === "search" ? "Search finished." : "Songs added.";
      if (j.doubtful) toast(`${msg} ${plural(j.doubtful, "song")} need a check.`, "ok", { label: "Review now", fn: reviewDoubts }, 15000);
      else toast(msg, "ok");
    }
    refresh().catch(() => {});
  }
}

// =====================================================================
// Log
// =====================================================================
const logbox = $("#logbox");
function addLog(e) {
  const stick = logbox.scrollTop + logbox.clientHeight >= logbox.scrollHeight - 20;
  const div = document.createElement("div");
  if (["ok", "warn", "bad", "error"].includes(e.level)) div.className = "l-" + e.level;
  div.textContent = e.msg;
  logbox.appendChild(div);
  while (logbox.childElementCount > 3000) logbox.firstElementChild.remove();
  if (stick) logbox.scrollTop = logbox.scrollHeight;
  if (e.msg.trim()) $("#logLast").textContent = e.msg.split("\n").pop();
}

// =====================================================================
// Live events from the importer
// =====================================================================
function connect() {
  const es = new EventSource("/api/events");
  es.addEventListener("hello", () => { $("#offline").classList.remove("on"); refresh().catch(fail); });
  es.addEventListener("resync", () => refresh().catch(() => {}));
  es.addEventListener("log", e => addLog(JSON.parse(e.data)));
  es.addEventListener("row", e => {
    const r = JSON.parse(e.data);
    const i = S.byKey.get(r.key);
    if (i === undefined) { S.byKey.set(r.key, S.rows.length); S.rows.push(r); }
    else S.rows[i] = r;
    if (S.drawer && r.key === S.sel && S.detail) {
      api("/api/song?key=" + encodeURIComponent(r.key))
        .then(d => { if (S.sel === r.key) { S.detail = d; renderDrawer(); } }).catch(() => {});
    }
    scheduleRender();
  });
  es.addEventListener("progress", e => {
    const p = JSON.parse(e.data);
    Object.assign(S.job, p);
    S.rate.push([performance.now() / 1000, p.done]);
    if (S.rate.length > 400) S.rate.splice(0, 200);
    renderProgress();
  });
  es.addEventListener("job", e => onJob(JSON.parse(e.data)));
  es.addEventListener("playlist", e => { S.playlist = JSON.parse(e.data); renderSide(); });
  es.addEventListener("account", e => { S.account = JSON.parse(e.data); renderAccount(); renderEmpty(); });
  es.onerror = () => { $("#offline").classList.add("on"); };
}

// =====================================================================
// Dialogs
// =====================================================================
function openModal(id) {
  const m = $(id); m.classList.add("on");
  const f = m.querySelector("input:not([type=checkbox]),textarea");
  if (f) setTimeout(() => f.focus(), 30);
}
function closeModals() {
  document.querySelectorAll(".modal.on").forEach(m => m.classList.remove("on"));
  clearSecrets();
}
function clearSecrets() {
  ["#aText", "#aPass", "#aPass2", "#uPass"].forEach(s => { $(s).value = ""; });
  $("#aErr").hidden = true;
  $("#aShow").checked = false; $("#aText").classList.remove("show");
}
document.querySelectorAll(".modal").forEach(m => m.addEventListener("click", e => {
  if (e.target === m || e.target.closest("[data-close]")) closeModals();
}));

// Choose a song list
const pick = (path, current) =>
  `<button class="pill ${path === current ? "on" : ""}" data-path="${esc(path)}" title="${esc(path)}">${esc(fileName(path))}</button>`;

async function openProject() {
  $("#pIn").value = "";
  const current = S.list.path || "";
  const recent = (S.settings.recent || []).filter(p => p !== current).slice(0, 8);
  $("#recent").innerHTML = recent.map(p => pick(p, current)).join("");
  $("#recentBox").hidden = !recent.length;
  $("#folderLists").dataset.empty = "No song lists in this folder.";
  $("#folderLists").innerHTML = "";
  openModal("#mProject");
  try {
    const d = await api("/api/lists?folder=" + encodeURIComponent(S.list.folder || ""));
    $("#folderLists").innerHTML = d.files.map(p => pick(p, current)).join("");
    $("#folderLists").title = d.folder;
  } catch (_) { /* the path field still works */ }
}
async function useList(path) {
  try {
    setState(await api("/api/config", { input: path }));
    closeModals(); toast(`Loaded ${S.list.name}`, "ok", null, 2000);
  } catch (e) { fail(e); }
}
["#recent", "#folderLists"].forEach(sel => $(sel).addEventListener("click", e => {
  const b = e.target.closest("[data-path]"); if (b) useList(b.dataset.path);
}));
let compTimer;
$("#pIn").addEventListener("input", e => {
  clearTimeout(compTimer);
  compTimer = setTimeout(async () => {
    try {
      const d = await api(`/api/complete?path=${encodeURIComponent(e.target.value)}&dirs=0`);
      $("#dlPath").innerHTML = d.items.map(p => `<option value="${esc(p)}">`).join("");
    } catch (_) { /* suggestions are optional */ }
  }, 120);
});
$("#pIn").addEventListener("keydown", e => { if (e.key === "Enter") $("#pSave").click(); });
$("#pSave").onclick = () => { if ($("#pIn").value.trim()) useList($("#pIn").value.trim()); };
$("#pNew").onclick = () => { closeModals(); openList(true); };
$("#projBtn").onclick = openProject;

// Open a file: the browser hands over its content, the importer saves it next to the current list
async function fileBase64(f) {
  const bytes = new Uint8Array(await f.arrayBuffer());
  let bin = "";
  for (let i = 0; i < bytes.length; i += 0x8000) bin += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  return btoa(bin);
}
async function uploadFile(f) {
  if (!f) return;
  // A Spotify export dropped on the window goes to the Spotify dialog
  if (/\.zip$/i.test(f.name) || /^(playlist\d*|yourlibrary)\.json$/i.test(f.name)) return openSpotify(f);
  if (f.size > 10 * 1024 * 1024) return toast("That file is too large for a song list.", "error");
  try { setState(await api("/api/upload", { name: f.name, data: await fileBase64(f) })); toast(`Loaded ${S.list.name}`, "ok"); }
  catch (err) { fail(err); }
}

// Song lists from a Spotify data export
function spError(msg) { $("#spErr").textContent = msg || ""; $("#spErr").hidden = !msg; }
function spCount() {
  const boxes = [...document.querySelectorAll("#spList input")];
  const on = boxes.filter(b => b.checked);
  const songs = on.reduce((n, b) => n + +b.dataset.songs, 0);
  $("#spCount").textContent = `${plural(on.length, "playlist")} chosen · ${plural(songs, "song")}`;
  $("#spSave").disabled = !on.length;
}
async function openSpotify(file) {
  spError(""); $("#spHow").hidden = false; $("#spPick").hidden = true; $("#spSave").hidden = true;
  $("#spOpen").textContent = "Choose the zip…";
  if (!document.querySelector("#mSpotify.on")) { closeModals(); openModal("#mSpotify"); }
  if (!file) return;
  if (file.size > 25 * 1024 * 1024) return spError("That file is too large for a Spotify account data export.");
  $("#spOpen").disabled = true; $("#spOpen").textContent = "Reading…";
  try {
    const d = await api("/api/convert/preview", { name: file.name, data: await fileBase64(file) });
    $("#spList").innerHTML = d.playlists.map((p, i) =>
      `<label><input type="checkbox" data-i="${i}" data-songs="${Number(p.songs) || 0}" ${p.songs ? "checked" : "disabled"}>` +
      `<span>${esc(p.name)}</span><span class="n">${plural(p.songs, "song")}${p.skipped ? ` · ${p.skipped} left out` : ""}</span></label>`).join("");
    $("#spHow").hidden = true; $("#spPick").hidden = false; $("#spSave").hidden = false;
    $("#spOpen").textContent = "Choose another file…";
    spCount();
  } catch (e) { spError(e.message); $("#spOpen").textContent = "Choose the zip…"; }
  finally { $("#spOpen").disabled = false; }
}
$("#pSpotify").onclick = () => openSpotify();
$("#spOpen").onclick = () => $("#spFile").click();
$("#spFile").onchange = e => { const f = e.target.files[0]; e.target.value = ""; if (f) openSpotify(f); };
$("#spList").addEventListener("change", spCount);
$("#spAll").onclick = () => { document.querySelectorAll("#spList input:not(:disabled)").forEach(b => b.checked = true); spCount(); };
$("#spNone").onclick = () => { document.querySelectorAll("#spList input").forEach(b => b.checked = false); spCount(); };
$("#spSave").onclick = async () => {
  const indexes = [...document.querySelectorAll("#spList input:checked")].map(b => +b.dataset.i);
  $("#spSave").disabled = true;
  try {
    const r = await api("/api/convert/save", { indexes });
    setState(r); closeModals();
    const more = r.written.length > 1 ? ` Opened ${S.list.name}; the others are under Change.` : "";
    toast(`Created ${plural(r.written.length, "song list")}.${more}`, "ok", null, 8000);
  } catch (e) { spError(e.message); }
  finally { $("#spSave").disabled = false; }
};
$("#openFileBtn").onclick = () => $("#fileInput").click();
$("#fileInput").onchange = e => { uploadFile(e.target.files[0]); e.target.value = ""; };
$("#openFolderBtn").onclick = () => api("/api/open-folder", {}).catch(fail);

// Song list
function countLines(txt) {
  return txt.split(/\r?\n/).filter(l => { l = l.trim(); return l && !l.startsWith("#") && /\s[-–—]\s/.test(l); }).length;
}
async function openList(fresh) {
  try {
    const d = await api("/api/list");
    const editable = d.editable || fresh;
    $("#lPath").textContent = fresh || !S.list.path ? "a new list (songs.txt)" : d.path;
    $("#lText").value = fresh ? "" : d.text; $("#lText").readOnly = !editable;
    $("#lSave").disabled = !editable;
    $("#lSave").dataset.fresh = fresh ? "1" : "";
    $("#lCount").textContent = !editable ? `This ${d.type || "file"} can't be edited here: change it where it comes from, then open it again.`
                                         : plural(countLines($("#lText").value), "valid line");
    openModal("#mList");
  } catch (e) { fail(e); }
}
$("#lText").addEventListener("input", e => { $("#lCount").textContent = plural(countLines(e.target.value), "valid line"); });
$("#lSave").onclick = async () => {
  const fresh = !!$("#lSave").dataset.fresh;
  try {
    const body = { text: $("#lText").value };
    if (fresh) body.new = true;
    setState(await api("/api/list", body)); closeModals(); toast("List saved.", "ok", null, 2000);
  }
  catch (e) { fail(e); }
};
$("#editListBtn").onclick = () => openList(!S.list.path);

// Sign in / unlock / sign out
function openSignIn() {
  const a = S.account || {};
  const needPass = !a.keychain && !a.passphrase_known;
  $("#aPassBox").hidden = needPass ? false : true;
  $("#aNote").textContent = !a.keychain
    ? (a.passphrase_known ? "It will be saved encrypted with the passphrase you already use."
                          : "Only the cookie and account headers are kept, encrypted with your passphrase.")
    : "Only the cookie and account headers are kept, in your system keychain. Nothing is stored in this page.";
  const found = a.browsers || [];
  $("#bSection").hidden = !found.length;
  $("#pasteSection").open = !found.length;
  $("#bList").innerHTML = found.map(b => `<button class="btn" data-browser="${esc(b.id)}">Use my ${esc(b.label)} sign-in</button>`).join("");
  $("#bAccounts").hidden = true; $("#bErr").hidden = true;
  openModal("#mAuth");
}
function signedIn() {
  closeModals(); clearErrorToasts();
  const a = S.account;
  if (S.resumeKind) {
    const kind = S.resumeKind; S.resumeKind = null;
    toast(`Signed in${a.name ? " as " + a.name : ""}.`, "ok", { label: "Resume", fn: () => startJob(kind) }, 15000);
  } else toast(`Signed in${a.name ? " as " + a.name : ""}.`, "ok");
}
async function browserSignIn(browser, authuser) {
  $("#bErr").hidden = true;
  const buttons = document.querySelectorAll("#bList button, #bAccountList button");
  buttons.forEach(b => b.disabled = true);
  try {
    const body = { browser };
    if (authuser !== undefined) body.authuser = authuser;
    const r = await api("/api/login/browser", body);
    if (r.choose) {
      $("#bAccountList").innerHTML = r.choose.map(c =>
        `<button class="btn" data-browser="${esc(browser)}" data-authuser="${esc(c.authuser)}">${esc(c.name || "Account " + (+c.authuser + 1))}${c.handle ? ` <span class="muted small">${esc(c.handle)}</span>` : ""}</button>`).join("");
      $("#bAccounts").hidden = false;
      return;
    }
    setState(r);
    signedIn();
  } catch (e) {
    $("#bErr").textContent = e.message || String(e); $("#bErr").hidden = false;
  } finally { buttons.forEach(b => b.disabled = false); }
}
["#bList", "#bAccountList"].forEach(sel => $(sel).addEventListener("click", e => {
  const b = e.target.closest("[data-browser]"); if (!b) return;
  browserSignIn(b.dataset.browser, b.dataset.authuser);
}));
$("#signInBtn").onclick = openSignIn;
$("#aShow").onchange = e => $("#aText").classList.toggle("show", e.target.checked);
$("#aPaste").onclick = async () => {
  try { $("#aText").value = await navigator.clipboard.readText(); }
  catch (_) { $("#aText").focus(); toast("Press Ctrl+V to paste.", "info", null, 2500); }
};
$("#aSave").onclick = async () => {
  const needPass = !$("#aPassBox").hidden;
  const pass = $("#aPass").value;
  const min = (S.account && S.account.min_passphrase) || 10;
  const showError = msg => { $("#aErr").textContent = msg; $("#aErr").hidden = false; };
  $("#aErr").hidden = true;
  if (!$("#aText").value.trim()) return showError("Paste the request headers first.");
  if (needPass && pass.length < min) return showError(`The passphrase must be at least ${min} characters.`);
  if (needPass && pass !== $("#aPass2").value) return showError("The passphrases do not match.");
  $("#aSave").disabled = true; $("#aSave").textContent = "Checking with YouTube Music…";
  try {
    setState(await api("/api/login", { headers: $("#aText").value, passphrase: needPass ? pass : "" }));
    signedIn();
  } catch (e) { showError(e.message || String(e)); }
  finally { $("#aSave").disabled = false; $("#aSave").textContent = "Sign in"; }
};

function openUnlock() { openModal("#mUnlock"); }
$("#unlockBtn").onclick = openUnlock;
async function unlock() {
  $("#uSave").disabled = true;
  try { S.account = await api("/api/unlock", { passphrase: $("#uPass").value }); renderAccount(); signedIn(); }
  catch (e) { $("#uPass").value = ""; fail(e); }
  finally { $("#uSave").disabled = false; }
}
$("#uSave").onclick = unlock;
$("#uPass").addEventListener("keydown", e => { if (e.key === "Enter") unlock(); });

$("#checkBtn").onclick = async () => {
  $("#checkBtn").disabled = true;
  try {
    S.account = await api("/api/account/check", {});
    renderAccount();
    toast(`YouTube Music accepts the sign-in${S.account.name ? " (" + S.account.name + ")" : ""}.`, "ok");
  } catch (e) { fail(e); }
  finally { $("#checkBtn").disabled = false; }
};
$("#signOutBtn").onclick = async () => {
  const viaBrowser = S.account.stored === "browser";
  if (!confirm(viaBrowser
      ? "Stop using your browser's YouTube Music sign-in?\n\nNothing is stored, so nothing else is deleted: you stay signed in in the browser."
      : "Delete the stored YouTube Music sign-in from this computer?\n\n" +
        "To also end the session itself, sign out of YouTube in the browser you copied it from.")) return;
  try { S.account = await api("/api/logout", {}); renderAccount(); renderEmpty(); toast("Signed out.", "ok"); }
  catch (e) { fail(e); }
};

$("#exportBtn").onclick = async () => {
  try { const d = await api("/api/export", {}); toast(`Links exported to ${d.path}`, "ok"); } catch (e) { fail(e); }
};
$("#helpBtn").onclick = () => openModal("#mHelp");
["#optReview", "#optWorkers", "#plPrivacy"].forEach(s => $(s).addEventListener("change", () => api("/api/prefs", {
  include_review: $("#optReview").checked, workers: +$("#optWorkers").value, privacy: $("#plPrivacy").value,
}).catch(() => {})));

// Drag & drop of a song list
let dragDepth = 0, innerDrag = false;
const hideDrop = () => { dragDepth = 0; $("#drop").classList.remove("on"); };
// Dragging a cover picture inside the page is not a file drop (Firefox says it is)
document.addEventListener("dragstart", () => { innerDrag = true; });
document.addEventListener("dragend", () => { innerDrag = false; hideDrop(); });
window.addEventListener("dragenter", e => {
  if (!innerDrag && e.dataTransfer && e.dataTransfer.types.includes("Files")) { dragDepth++; $("#drop").classList.add("on"); }
});
window.addEventListener("dragleave", () => { if (--dragDepth <= 0) hideDrop(); });
window.addEventListener("dragover", e => e.preventDefault());
$("#drop").addEventListener("click", hideDrop);
window.addEventListener("drop", async e => {
  e.preventDefault(); hideDrop();
  if (innerDrag) { innerDrag = false; return; }
  uploadFile(e.dataTransfer.files[0]);
});

// =====================================================================
// Keyboard
// =====================================================================
document.addEventListener("keydown", e => {
  const tag = (e.target.tagName || "").toLowerCase();
  const typing = tag === "input" || tag === "textarea" || tag === "select" || e.target.isContentEditable;
  if (e.key === "Escape") {
    if ($("#drop").classList.contains("on")) return hideDrop();
    if (document.querySelector(".modal.on")) return closeModals();
    if (typing) return e.target.blur();
    if (S.multi.size) { S.multi.clear(); renderTable(true); renderBulk(); return; }
    if (S.drawer) return closeDrawer();
    return;
  }
  if (typing || e.altKey || e.ctrlKey || e.metaKey || document.querySelector(".modal.on")) return;
  const digit = /^(?:Digit|Numpad)([1-9])$/.exec(e.code);
  if (digit && S.drawer && S.detail && S.detail.key === S.sel) {
    const i = +digit[1] - 1, c = S.detail.alternatives[i];
    if (c) { e.preventDefault(); e.shiftKey ? play(c.video_id) : useCand(i); }
    return;
  }
  const move = d => {
    const key = S.sel ? neighbour(d) : (S.view[0] && S.view[0].key);
    if (key) select(key, S.drawer);
  };
  switch (e.key.toLowerCase()) {
    case "j": case "arrowdown": e.preventDefault(); move(1); break;
    case "k": case "arrowup": e.preventDefault(); move(-1); break;
    case "enter": if (S.sel) { e.preventDefault(); select(S.sel, true); } break;
    case "/": e.preventDefault(); $("#q").focus(); $("#q").select(); break;
    case "?": openModal("#mHelp"); break;
    case "l": $("#logp").open = !$("#logp").open; break;
    case "n": {
      const from = S.view.findIndex(r => r.key === S.sel);
      const next = S.view.slice(from + 1).find(FILTERS.doubtful) || S.rows.find(FILTERS.doubtful);
      if (next) {
        if (!S.view.includes(next)) { S.filter = "doubtful"; computeView(); renderChips(); }
        select(next.key, true);
      } else toast("Nothing to review.");
      break;
    }
    case "a": if (S.drawer) $("#dAccept").click(); break;
    case "x": if (S.drawer) $("#dReject").click(); break;
    case "r": if (S.drawer) $("#dReset").click(); break;
    case "s": if (S.drawer) { e.preventDefault(); $("#dQuery").focus(); $("#dQuery").select(); } break;
    case "p": if (S.drawer && S.detail && S.detail.match && S.detail.match.video_id) play(S.detail.match.video_id); break;
  }
});

window.addEventListener("beforeunload", e => { if (S.job.running) { e.preventDefault(); e.returnValue = ""; } });

if (location.protocol === "file:") {
  // Opened straight from the folder: the page only works through the importer.
  const box = document.createElement("div");
  box.className = "standalone";
  box.innerHTML = "<h2>This page is the importer's interface</h2>" +
    "<p>It only works when the importer serves it. Start it with:</p>" +
    "<pre>ytmusic-import</pre><p>(or <code>python ytmusic_import.py</code> in the project folder) and open the link it prints.</p>";
  resizeObserver.disconnect();
  document.body.replaceChildren(box);
} else {
  connect();
}
