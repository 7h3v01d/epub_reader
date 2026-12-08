// SPDX-License-Identifier: Apache-2.0
// SPDX-FileCopyrightText: 2026 Leon Priest <github.com/7h3v01d>
"use strict";

const $ = (id) => document.getElementById(id);
const page = $("page");

async function api(method, url, body) {
  const opts = { method, headers: {} };
  if (window.API_TOKEN) opts.headers["X-API-Token"] = window.API_TOKEN;
  if (body !== undefined) {
    opts.headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(body);
  }
  const res = await fetch(url, opts);
  if (!res.ok) throw new Error((await res.json().catch(() => ({}))).detail || res.statusText);
  return res.status === 204 ? null : res.json();
}

function setStatus(text, isError) {
  $("status-text").textContent = text;
  $("status").classList.toggle("error", !!isError);
}

// ---- section rendering ----------------------------------------------------
let shownRevision = -1;
let shownKey = "";

function showSection(section, revision) {
  // Reload the iframe only when the section actually changed (a new revision
  // from the engine), so polling and narration ticks never blank the page.
  if (revision !== undefined && revision === shownRevision && section && section.key === shownKey) {
    return;
  }
  if (revision !== undefined) shownRevision = revision;
  shownKey = section ? section.key : "";
  if (!section) {
    $("empty").style.display = "flex";
    page.removeAttribute("src");
    return;
  }
  $("empty").style.display = "none";
  // Deny-first: book content is sandboxed with allow-same-origin (so the shell
  // can read scroll position and run find) but never allow-scripts — book
  // JavaScript never runs on the web frontend, which shares an origin with the
  // reader control plane.
  page.setAttribute("sandbox", "allow-same-origin");
  const frag = section.fragment ? "#" + encodeURIComponent(section.fragment) : "";
  const parts = section.key.split("/").map(encodeURIComponent).join("/");
  page._highlight = section.highlight || "";
  page._ordinal = section.highlight_ordinal || 0;
  page._prefix = section.highlight_prefix || "";
  page._progress = section.fragment ? 0 : (section.progress || 0);
  page.src = "/resource/" + parts + frag;

  $("prev").disabled = section.is_first;
  $("next").disabled = section.is_last;
  setStatus(`${section.title}  —  ${section.spine_index + 1}/${section.total_sections}`);
}

// Block tags the engine (_BLOCK_TAGS) breaks text on. The renderer must break
// on exactly these so its concatenated text matches the engine's for locating.
const SEARCH_BLOCK_TAGS = {
  P: 1, DIV: 1, BR: 1, LI: 1, TR: 1, H1: 1, H2: 1, H3: 1, H4: 1, H5: 1, H6: 1,
  SECTION: 1, ARTICLE: 1, HEADER: 1, FOOTER: 1, BLOCKQUOTE: 1, PRE: 1, TD: 1,
};
function nearestBlock(node) {
  let el = node.parentNode;
  while (el && el.nodeType === 1) {
    if (SEARCH_BLOCK_TAGS[el.nodeName]) return el;
    el = el.parentNode;
  }
  return null;
}

// Select a match located by the engine's literal locator: the Nth occurrence of
// (prefix + matched) as a plain substring. No regex, no case folding, no \b —
// the engine already decided which occurrence; the frontend just finds that
// exact literal, so engine and browser can't disagree on Unicode word rules.
function highlightLocator(win, matched, prefix, ordinal) {
  const doc = win.document;
  const root = doc.body || doc.documentElement;
  if (!root || !matched) return false;
  const locator = prefix + matched;

  const walker = doc.createTreeWalker(root, NodeFilter.SHOW_ELEMENT | NodeFilter.SHOW_TEXT);
  const nodes = [];
  let text = "";
  let node;
  let lastBlock;
  let first = true;
  while ((node = walker.nextNode())) {
    if (node.nodeType === 1) {                 // element
      if (node.nodeName === "BR") text += "\n"; // <br> has no text node
      continue;
    }
    const parent = node.parentNode;
    if (parent && /^(SCRIPT|STYLE)$/.test(parent.nodeName)) continue;
    const block = nearestBlock(node);
    if (!first && block !== lastBlock) text += "\n";
    first = false;
    nodes.push({ node, start: text.length });
    text += node.nodeValue;
    lastBlock = block;
  }

  let idx = text.indexOf(locator);
  let n = 0;
  while (idx >= 0 && n < ordinal) {
    idx = text.indexOf(locator, idx + 1);
    n++;
  }
  if (idx < 0) return false;
  const matchStart = idx + prefix.length;
  const matchEnd = matchStart + matched.length;

  const locate = (abs) => {
    for (let i = nodes.length - 1; i >= 0; i--) {
      if (abs >= nodes[i].start && abs - nodes[i].start <= nodes[i].node.nodeValue.length) {
        return { node: nodes[i].node, offset: abs - nodes[i].start };
      }
    }
    return null;
  };
  const s = locate(matchStart);
  const e = locate(matchEnd);
  if (!s || !e) return false;
  const range = doc.createRange();
  try {
    range.setStart(s.node, s.offset);
    range.setEnd(e.node, e.offset);
  } catch (_e) { return false; }
  const sel = win.getSelection();
  if (sel) { sel.removeAllRanges(); sel.addRange(range); }
  const rect = range.getBoundingClientRect();
  win.scrollTo(0, (win.scrollY || 0) + rect.top - win.innerHeight / 3);
  return true;
}

page.addEventListener("load", () => {
  let win;
  try { win = page.contentWindow; } catch (_e) { return; }
  if (!win) return;
  // Apply a pending search highlight once the section is in the DOM, using the
  // engine's own semantics (case sensitivity + whole-word) so the Nth match the
  // engine counted is the one revealed — native find() would count differently.
  if (page._highlight) {
    try { highlightLocator(win, page._highlight, page._prefix, page._ordinal); }
    catch (_e) { /* DOM unavailable */ }
    page._highlight = "";
  } else if (page._progress > 0) {
    // Restore reading position: scroll to the stored fraction of the section.
    try {
      const el = win.document.scrollingElement || win.document.documentElement;
      const max = el.scrollHeight - win.innerHeight;
      if (max > 0) el.scrollTop = max * page._progress;
    } catch (_e) { /* cross-origin or detached */ }
  }
  page._progress = 0;
  Narration.onPageLoad();
  // Report scroll fraction back to the session (no book scripting needed).
  win.addEventListener("scroll", debounce(() => {
    try {
      const el = win.document.scrollingElement || win.document.documentElement;
      const max = el.scrollHeight - win.innerHeight;
      const frac = max > 0 ? el.scrollTop / max : 0;
      api("POST", "/api/progress", { progress: Math.max(0, Math.min(1, frac)) });
    } catch (_e) { /* cross-origin or detached */ }
  }, 400));
});

function debounce(fn, ms) {
  let t;
  return (...a) => { clearTimeout(t); t = setTimeout(() => fn(...a), ms); };
}

// ---- state ----------------------------------------------------------------
function applyState(state) {
  if (!state) return;
  if (state.settings) {
    $("theme").value = state.settings.theme;
    $("scale").value = state.settings.font_scale;
  }
  if (state.error) setStatus(state.error, true);
  showSection(state.section, state.revision);
  currentSpine = state.section ? state.section.spine_index : -1;
  $("narr-play").disabled = !state.is_open;
  $("narr-stop").disabled = !state.is_open;
}

async function refreshAll() {
  const state = await api("GET", "/api/state");
  applyState(state);
  if (state.is_open) await loadSidebars();
}

async function loadSidebars() {
  renderToc(await api("GET", "/api/toc"));
  renderBookmarks(await api("GET", "/api/bookmarks"));
}

async function afterOpen(state) {
  applyState(state);
  if (state && state.is_open) await loadSidebars();
}

async function uploadFile(file) {
  if (!file) return;
  if (!/\.epub$/i.test(file.name)) { setStatus("Not an .epub file", true); return; }
  setStatus(`Opening ${file.name} …`);
  try {
    const headers = {};
    if (window.API_TOKEN) headers["X-API-Token"] = window.API_TOKEN;
    const res = await fetch("/api/upload?name=" + encodeURIComponent(file.name), {
      method: "POST",
      headers,
      body: file,
    });
    if (!res.ok) throw new Error((await res.json().catch(() => ({}))).detail || res.statusText);
    await afterOpen(await res.json());
  } catch (e) {
    setStatus(e.message, true);
  }
}

// ---- contents -------------------------------------------------------------
function renderToc(points, depth = 0, into = null) {
  const list = into || (($("toc").innerHTML = ""), $("toc"));
  for (const p of points) {
    const li = document.createElement("li");
    li.textContent = p.label;
    if (depth > 0) li.className = "nested";
    li.onclick = () => act(api("POST", "/api/goto", { key: p.key, fragment: p.fragment }));
    list.appendChild(li);
    if (p.children && p.children.length) renderToc(p.children, depth + 1, list);
  }
}

// ---- search ---------------------------------------------------------------
const runSearch = debounce(async () => {
  const q = $("q").value.trim();
  if (!q) { $("results").innerHTML = ""; $("q-count").textContent = ""; return; }
  const params = new URLSearchParams({ q, case: $("q-case").checked, word: $("q-word").checked });
  const hits = await api("GET", "/api/search?" + params.toString());
  const ul = $("results");
  ul.innerHTML = "";
  for (const h of hits) {
    const li = document.createElement("li");
    const sec = document.createElement("span");
    sec.className = "sec";
    sec.textContent = h.section_title;
    li.appendChild(sec);
    li.appendChild(document.createTextNode(h.snippet.slice(0, h.match_start)));
    const mk = document.createElement("mark");
    mk.textContent = h.snippet.slice(h.match_start, h.match_end);
    li.appendChild(mk);
    li.appendChild(document.createTextNode(h.snippet.slice(h.match_end)));
    li.onclick = () => act(api("POST", "/api/search/goto", { hit: h }));
    ul.appendChild(li);
  }
  $("q-count").textContent = hits.length ? `${hits.length} match${hits.length === 1 ? "" : "es"}` : "No matches";
}, 250);

// ---- bookmarks ------------------------------------------------------------
function renderBookmarks(bookmarks) {
  const ul = $("bookmarks");
  ul.innerHTML = "";
  for (const b of bookmarks) {
    const li = document.createElement("li");
    const label = document.createElement("span");
    label.textContent = b.label || `Section ${b.spine_index + 1}`;
    label.style.cursor = "pointer";
    label.onclick = () => act(api("POST", `/api/bookmarks/${b.id}/goto`));
    const rm = document.createElement("button");
    rm.className = "rm";
    rm.textContent = "✕";
    rm.title = "Remove";
    rm.onclick = async (e) => { e.stopPropagation(); renderBookmarks((await api("DELETE", `/api/bookmarks/${b.id}`)).bookmarks); };
    li.appendChild(label);
    li.appendChild(rm);
    ul.appendChild(li);
  }
}

// ---- helpers --------------------------------------------------------------
async function act(promise) {
  try { applyState(await promise); } catch (e) { setStatus(e.message, true); }
}

async function pushSettings() {
  const body = {
    theme: $("theme").value,
    font_scale: parseFloat($("scale").value) || 1.0,
    allow_scripts: false,     // web frontend never runs book scripts
  };
  await act(api("POST", "/api/settings", body));
}

// ---- wiring ---------------------------------------------------------------
// ---- open: file button + drag-and-drop ------------------------------------
$("open").onclick = () => $("file").click();
$("file").onchange = (e) => {
  const file = e.target.files[0];
  e.target.value = "";                 // allow re-selecting the same file
  uploadFile(file);
};
$("empty").onclick = () => $("file").click();

const dropzone = $("dropzone");
let dragDepth = 0;
const dragHasFiles = (e) =>
  e.dataTransfer && Array.from(e.dataTransfer.types || []).includes("Files");

window.addEventListener("dragenter", (e) => {
  if (!dragHasFiles(e)) return;
  e.preventDefault();
  dragDepth++;
  dropzone.hidden = false;             // overlay sits above the iframe, so it
});                                     // reliably captures the drop
window.addEventListener("dragover", (e) => { if (dragHasFiles(e)) e.preventDefault(); });
window.addEventListener("dragleave", () => {
  dragDepth = Math.max(0, dragDepth - 1);
  if (dragDepth === 0) dropzone.hidden = true;
});
window.addEventListener("drop", (e) => {
  e.preventDefault();                  // never let the browser navigate to the file
  dragDepth = 0;
  dropzone.hidden = true;
  const file = e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files[0];
  if (file) uploadFile(file);
});

// ---- navigation + settings wiring -----------------------------------------
$("prev").onclick = () => act(api("POST", "/api/prev"));
$("next").onclick = () => act(api("POST", "/api/next"));
$("theme").onchange = pushSettings;
$("scale").onchange = pushSettings;
$("q").oninput = runSearch;
$("q-case").onchange = runSearch;
$("q-word").onchange = runSearch;
$("add-bookmark").onclick = async () => renderBookmarks((await api("POST", "/api/bookmarks", { label: "" })).bookmarks);

for (const tab of document.querySelectorAll(".tab")) {
  tab.onclick = () => {
    document.querySelectorAll(".tab").forEach((t) => t.classList.remove("active"));
    document.querySelectorAll(".panel").forEach((p) => p.classList.remove("active"));
    tab.classList.add("active");
    document.querySelector(`.panel[data-panel="${tab.dataset.tab}"]`).classList.add("active");
  };
}

document.addEventListener("keydown", (e) => {
  if (e.target.tagName === "INPUT" || e.target.tagName === "SELECT") return;
  if (e.key === "ArrowRight") $("next").click();
  if (e.key === "ArrowLeft") $("prev").click();
});

// ---- narration --------------------------------------------------------------
// The engine's narrator decides what to read and fetches audio ahead; this
// shell is just the speaker: it plays each clip, highlights the sentence and
// its words in the page, and tells the server when a clip ends.
let currentSpine = -1;

const Narration = (() => {
  const audio = new Audio();
  let st = { state: "idle", generation: -1 };
  let clip = null;          // the clip being played
  let fetchGen = -1;        // generation we're waiting on
  let word = -1;
  let raf = 0;
  let blobUrl = "";
  let advancing = false;    // between "clip ended" and the server's reply

  function frame() {
    try { return { doc: page.contentDocument, win: page.contentWindow }; } catch (_e) { return {}; }
  }
  function hl(op) {
    const { doc, win } = frame();
    if (doc && win && window.__epubNarr) {
      try { return window.__epubNarr(doc, win, op); } catch (_e) { /* page changing */ }
    }
    return false;
  }
  function highlightSentence() {
    if (!clip) return;
    const u = clip.utterance;
    word = -1;
    hl({ action: "sentence", prefix: u.prefix, text: u.text, ordinal: u.locator_ordinal });
  }
  function tick() {
    raf = 0;
    if (!clip || audio.paused) return;
    const t = audio.currentTime;
    let idx = -1;
    for (let i = 0; i < clip.marks.length; i++) { if (clip.marks[i].t <= t) idx = i; else break; }
    if (idx >= 0 && idx !== word) {
      word = idx;
      hl({ action: "word", s: clip.marks[idx].s, e: clip.marks[idx].x });
    }
    raf = requestAnimationFrame(tick);
  }
  function stopAudio() {
    audio.pause();
    if (raf) cancelAnimationFrame(raf);
    raf = 0;
    clip = null;
    if (blobUrl) { URL.revokeObjectURL(blobUrl); blobUrl = ""; }
  }
  async function fetchClip(gen) {
    if (fetchGen === gen) return;
    fetchGen = gen;
    let c;
    try { c = await api("GET", "/api/narration/clip?gen=" + gen); }
    catch (e) { fetchGen = -1; setStatus("Narration: " + e.message, true); return; }
    if (fetchGen !== gen) return;
    fetchGen = -1;
    if (!c || c.stale || c.generation !== st.generation) return;
    stopAudio();
    clip = c;
    if (c.spine_index !== currentSpine) await refreshState();
    highlightSentence();
    if (!c.audio_url) { setTimeout(() => advance(c.generation), 400); return; }
    const headers = {};
    if (window.API_TOKEN) headers["X-API-Token"] = window.API_TOKEN;
    const res = await fetch(c.audio_url, { headers });
    if (!res.ok || clip !== c) return;
    blobUrl = URL.createObjectURL(await res.blob());
    audio.src = blobUrl;
    if (st.state === "playing") play();
  }
  async function play() {
    try {
      await audio.play();
      if (!raf) raf = requestAnimationFrame(tick);
    } catch (_e) {
      // Autoplay rules: a model started narration before this tab was clicked.
      setStatus("Click ▶ to let this tab play the narration", true);
      api("POST", "/api/narration", { action: "pause" }).then(onState).catch(() => {});
    }
  }
  async function advance(gen) {
    if (!clip || clip.generation !== gen) return;
    clip = null;
    advancing = true;
    try {
      const r = await api("POST", "/api/narration/advance", { generation: gen });
      if (r.state) applyState(r.state);
      advancing = false;
      onState({ narration: r.narration });
    } catch (e) { setStatus("Narration: " + e.message, true); }
    finally { advancing = false; }
  }
  audio.addEventListener("ended", () => { if (clip) advance(clip.generation); });
  audio.addEventListener("play", () => { if (!raf) raf = requestAnimationFrame(tick); });

  function onState(payload) {
    if (!payload || !payload.narration || advancing) return;
    st = payload.narration;
    const btn = $("narr-play");
    btn.classList.toggle("on", st.state === "playing");
    btn.innerHTML = st.state === "playing" ? "&#10074;&#10074; Pause" :
                    st.state === "paused" ? "&#9654; Resume" : "&#9654; Read aloud";
    if (st.state === "playing") {
      if (clip && clip.generation === st.generation) { if (audio.paused && audio.src) play(); }
      else if (!clip || clip.generation !== st.generation) { stopAudio(); fetchClip(st.generation); }
      setNarrStatus(`Reading aloud — ${st.voice} · sentence ${st.index + 1}/${st.total}`);
    } else if (st.state === "paused") {
      audio.pause();
      setNarrStatus("Narration paused");
    } else {
      stopAudio();
      fetchGen = -1;
      hl({ action: "clear" });
      setNarrStatus(st.state === "error" ? "Narration stopped: " + st.error : "");
    }
    if (payload.revision !== undefined && payload.revision !== shownRevision) refreshState();
  }
  function setNarrStatus(text) {
    let el = document.querySelector("#status .narr");
    if (!el) { el = document.createElement("span"); el.className = "narr"; $("status").appendChild(el); }
    el.textContent = text;
  }
  async function control(action, extra) {
    try { const r = await api("POST", "/api/narration", Object.assign({ action }, extra || {}));
          if (r.state) applyState(r.state); onState(r); }
    catch (e) { setStatus("Narration: " + e.message, true); }
  }
  function toggle() {
    if (st.state === "playing") control("pause");
    else if (st.state === "paused") { audio.play().catch(() => {}); control("resume"); }
    else { audio.play().catch(() => {}); control("start"); }   // unlocks audio on this click
  }
  return {
    onState, toggle, control,
    onPageLoad() { if (clip) highlightSentence(); },
  };
})();

async function refreshState() {
  try { applyState(await api("GET", "/api/state")); } catch (_e) { /* offline */ }
}

async function pollNarration() {
  try { Narration.onState(await api("GET", "/api/narration")); } catch (_e) { /* server restarting */ }
  setTimeout(pollNarration, 1000);
}

// Voice panel
async function loadVoices() {
  $("v-status").textContent = "Asking the Voice Appliance…";
  try {
    const r = await api("GET", "/api/narration/voices");
    const sel = $("v-voice");
    sel.innerHTML = "";
    for (const v of r.voices) { const o = document.createElement("option"); o.value = o.textContent = v; sel.appendChild(o); }
    sel.value = r.current;
    $("v-status").textContent = `${r.voices.length} voices`;
  } catch (e) { $("v-status").textContent = e.message; }
}
async function pushVoice(changes) {
  try { Narration.onState(await api("POST", "/api/narration/settings", changes)); }
  catch (e) { $("v-status").textContent = e.message; }
}
(async () => {
  try {
    const r = await api("GET", "/api/narration");
    const n = r.narration || {};
    const sel = $("v-voice");
    const o = document.createElement("option"); o.value = o.textContent = n.voice || ""; sel.appendChild(o);
    $("v-speed").value = n.speed || 1;
    $("v-speed-val").textContent = "×" + Number(n.speed || 1).toFixed(2);
    $("v-auto").checked = !!n.auto_advance;
    $("v-words").checked = !!n.word_highlight;
  } catch (_e) { /* narration unavailable */ }
})();
$("v-load").onclick = loadVoices;
$("v-voice").onchange = () => pushVoice({ voice: $("v-voice").value });
$("v-speed").oninput = () => { $("v-speed-val").textContent = "×" + Number($("v-speed").value).toFixed(2); };
$("v-speed").onchange = () => pushVoice({ speed: parseFloat($("v-speed").value) });
$("v-auto").onchange = () => pushVoice({ auto_advance: $("v-auto").checked });
$("v-words").onchange = () => pushVoice({ word_highlight: $("v-words").checked });
$("narr-play").onclick = () => Narration.toggle();
$("narr-stop").onclick = () => Narration.control("stop");
$("narr-back").onclick = () => Narration.control("skip", { delta: -1 });
$("narr-fwd").onclick = () => Narration.control("skip", { delta: 1 });
$("narr-top").onclick = () => { Narration.control("start", { where: "top" }); };
document.addEventListener("keydown", (e) => {
  if (e.target.tagName === "INPUT" || e.target.tagName === "SELECT") return;
  if (e.key === " " && !$("narr-play").disabled) { e.preventDefault(); Narration.toggle(); }
});

// ---- CONNECT panel (same snippets as `epubreader-mcp connect`) ---------------
let snippets = [], snipSel = "url", reveal = false;
async function loadConnect() {
  let j;
  try { j = await api("GET", `/api/connect?reveal=${reveal ? 1 : 0}`); } catch (_e) { return; }
  snippets = j.snippets;
  const st = $("mcp-status");
  st.className = "muted " + (j.running ? "on" : "off");
  st.textContent = j.running ? `● MCP server running · ${j.auth ? "LAN, token required" : "this PC only"} · ${j.profile} profile`
                             : `○ MCP server not running — ${j.error || ""}`;
  $("snip-reveal").hidden = !j.auth;
  $("snip-reveal").textContent = reveal ? "Hide token" : "Show token";
  const tabs = $("snip-tabs");
  tabs.innerHTML = "";
  for (const x of snippets) {
    const b = document.createElement("button");
    b.textContent = x.title; b.dataset.id = x.id; b.setAttribute("role", "tab");
    b.onclick = () => { snipSel = x.id; showSnip(); };
    tabs.appendChild(b);
  }
  showSnip();
}
function showSnip() {
  const x = snippets.find((v) => v.id === snipSel) || snippets[0];
  if (!x) return;
  $("snip-body").textContent = x.body;
  $("snip-note").textContent = x.note;
  document.querySelectorAll("#snip-tabs button").forEach((b) => b.setAttribute("aria-selected", b.dataset.id === x.id));
}
$("snip-reveal").onclick = () => { reveal = !reveal; loadConnect(); };
$("snip-copy").onclick = async () => {
  let text = $("snip-body").textContent;
  if (!reveal && !$("snip-reveal").hidden) {   // copy the real token, not the masked one
    try {
      const j = await api("GET", "/api/connect?reveal=1");
      const x = j.snippets.find((v) => v.id === snipSel); if (x) text = x.body;
    } catch (_e) { /* fall back to what's shown */ }
  }
  try { await navigator.clipboard.writeText(text); setStatus("Copied"); } catch (_e) { setStatus("Copy failed", true); }
};
document.querySelector('.tab[data-tab="ai"]').addEventListener("click", loadConnect);

refreshAll().catch((e) => setStatus(e.message, true));
pollNarration();
