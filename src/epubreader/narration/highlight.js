/* SPDX-License-Identifier: Apache-2.0
 * SPDX-FileCopyrightText: 2026 Leon Priest <github.com/7h3v01d>
 *
 * Narration follow-along highlight, shared by the desktop and web readers.
 *
 * __epubNarr(doc, win, op) where op is one of
 *   {action:"sentence", prefix, text, ordinal}  highlight a sentence (literal locator)
 *   {action:"word", s, e}                         highlight chars s..e inside it
 *   {action:"clear"}
 *
 * The sentence is found exactly the way search hits are: the ordinal-th
 * occurrence of prefix+text in the document's visible text, as a plain
 * substring (no regex, no case folding), so the engine and the page always
 * agree on which sentence is meant. Uses the CSS Custom Highlight API (no DOM
 * changes); falls back to the selection where it's missing. Book scripts are
 * never needed — this runs as the app, not as the book.
 */
(function (root) {
  if (root.__epubNarr) return;
  var BLOCK = {P:1,DIV:1,BR:1,LI:1,TR:1,H1:1,H2:1,H3:1,H4:1,H5:1,H6:1,SECTION:1,ARTICLE:1,
               HEADER:1,FOOTER:1,BLOCKQUOTE:1,PRE:1,TD:1};
  var CSS_TEXT =
    "::highlight(epub-narr-sentence){background-color:rgba(47,214,195,.16);}" +
    "::highlight(epub-narr-word){background-color:rgba(255,180,84,.55);color:inherit;}";

  function blockOf(n) {
    var e = n.parentNode;
    while (e && e.nodeType === 1) { if (BLOCK[e.nodeName.toUpperCase()]) return e; e = e.parentNode; }
    return null;
  }
  function index(doc) {
    var body = doc.body || doc.documentElement;
    if (doc.__epubNarrIdx && doc.__epubNarrIdx.root === body) return doc.__epubNarrIdx;
    var w = doc.createTreeWalker(body, 5 /* SHOW_ELEMENT|SHOW_TEXT */), nodes = [], text = "", n, lb, first = true;
    while ((n = w.nextNode())) {
      if (n.nodeType === 1) { if (n.nodeName.toUpperCase() === "BR") text += "\n"; continue; }
      var pe = n.parentNode;
      if (pe && /^(SCRIPT|STYLE)$/i.test(pe.nodeName)) continue;
      var b = blockOf(n);
      if (!first && b !== lb) text += "\n";
      first = false;
      nodes.push({node: n, start: text.length});
      text += n.nodeValue;
      lb = b;
    }
    doc.__epubNarrIdx = {root: body, nodes: nodes, text: text};
    return doc.__epubNarrIdx;
  }
  function locate(idx, a) {
    var nodes = idx.nodes;
    for (var i = nodes.length - 1; i >= 0; i--) {
      var st = nodes[i].start;
      if (a >= st && a - st <= nodes[i].node.nodeValue.length) return {node: nodes[i].node, offset: a - st};
    }
    return null;
  }
  function makeRange(doc, idx, a, b) {
    var s = locate(idx, a), e = locate(idx, b);
    if (!s || !e) return null;
    var r = doc.createRange();
    try { r.setStart(s.node, s.offset); r.setEnd(e.node, e.offset); } catch (_e) { return null; }
    return r;
  }
  function ensureStyle(doc) {
    if (doc.getElementById("epub-narr-style")) return;
    var st = doc.createElement("style");
    st.id = "epub-narr-style";
    st.textContent = CSS_TEXT;
    (doc.head || doc.documentElement).appendChild(st);
  }
  function paint(doc, win, name, range) {
    var reg = win.CSS && win.CSS.highlights;
    if (reg && win.Highlight) {
      ensureStyle(doc);
      if (range) reg.set(name, new win.Highlight(range)); else reg.delete(name);
      return true;
    }
    if (name === "epub-narr-word" || !range) {
      var sel = win.getSelection && win.getSelection();
      if (sel) { sel.removeAllRanges(); if (range) sel.addRange(range); }
    }
    return false;
  }
  function keepVisible(win, range) {
    var rect = range.getBoundingClientRect(), h = win.innerHeight || 0;
    if (rect.top < h * 0.12 || rect.bottom > h * 0.85) {
      win.scrollTo(0, (win.scrollY || 0) + rect.top - h * 0.3);
    }
  }

  root.__epubNarr = function (doc, win, op) {
    if (!doc || !op) return false;
    var state = doc.__epubNarrState || (doc.__epubNarrState = {start: -1});
    if (op.action === "clear") {
      paint(doc, win, "epub-narr-sentence", null);
      paint(doc, win, "epub-narr-word", null);
      state.start = -1;
      return true;
    }
    var idx = index(doc);
    if (op.action === "sentence") {
      var loc = (op.prefix || "") + op.text, i = idx.text.indexOf(loc), k = 0;
      while (i >= 0 && k < (op.ordinal || 0)) { i = idx.text.indexOf(loc, i + 1); k++; }
      if (i < 0) { state.start = -1; return false; }
      state.start = i + (op.prefix || "").length;
      var r = makeRange(doc, idx, state.start, state.start + op.text.length);
      if (!r) return false;
      paint(doc, win, "epub-narr-sentence", r);
      paint(doc, win, "epub-narr-word", null);
      keepVisible(win, r);
      return true;
    }
    if (op.action === "word") {
      if (state.start < 0) return false;
      var wr = makeRange(doc, idx, state.start + op.s, state.start + op.e);
      if (!wr) return false;
      paint(doc, win, "epub-narr-word", wr);
      return true;
    }
    return false;
  };
})(typeof window !== "undefined" ? window : this);
