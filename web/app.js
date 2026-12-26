const PAGE_SIZE = 50;
const RESULT_LIMIT = 60;
const SNIPPET_RADIUS = 80;

const state = {
  meta: null,
  posts: [],
  byId: new Map(),
  discussions: new Map(),
  searchText: null,
  brushes: null,
  facets: null,
  authorNames: new Map(),
  view: null,
  seq: 0,
  metaLine: "",
};

const el = {
  meta: document.getElementById("meta"),
  sidebar: document.getElementById("side-nav"),
  pane: document.getElementById("pane"),
  form: document.getElementById("search-form"),
  input: document.getElementById("search-input"),
  scope: document.getElementById("search-scope"),
  brushForm: document.getElementById("brush-form"),
  brushInput: document.getElementById("brush-input"),
  navToggle: document.getElementById("nav-toggle"),
  navBadge: document.getElementById("nav-badge"),
  scrim: document.getElementById("scrim"),
  themeToggle: document.getElementById("theme-toggle"),
  featDialog: document.getElementById("feat-dialog"),
  dlDialog: document.getElementById("dl-dialog"),
  dlContinue: document.getElementById("dl-continue"),
  dlCancel: document.getElementById("dl-cancel"),
  dlSkip: document.getElementById("dl-skip"),
};

const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) =>
  ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

const jsonCache = new Map();

function loadJson(path) {
  if (!jsonCache.has(path)) {
    const request = fetch(path).then((res) => {
      if (!res.ok) throw new Error(`${path}: ${res.status} ${res.statusText}`);
      return res.json();
    });
    request.catch(() => jsonCache.delete(path));
    jsonCache.set(path, request);
  }
  return jsonCache.get(path);
}

// Rows in posts.json omit empty fields and the discussion names; fill them in once on load.
function indexPosts(posts) {
  for (const p of posts) {
    const d = state.discussions.get(p.discussion_id);
    p.community = d.community;
    p.discussion = d.name;
    p.reply_count ??= 0;
    p.loves ??= 0;
    state.byId.set(p.id, p);
  }
  state.posts = posts;
}

const SORTS = {
  recent: (a, b) => b.id - a.id,
  oldest: (a, b) => a.id - b.id,
  loves: (a, b) => b.loves - a.loves || b.id - a.id,
  replies: (a, b) => b.reply_count - a.reply_count || b.id - a.id,
};

const when = (p) =>
  [p.time_ago, p.posted_at ? `~${p.posted_at.slice(0, 10)}` : ""].filter(Boolean).join(" · ");

const statusPill = (p) => p.status
  ? `<span class="pill ${esc(p.status_kind || "")}">${esc(p.status)}</span>`
  : "";

const originalUrl = (id) => `${state.meta.site}/post.php?post=${id}`;

const replyCount = (p) => `${p.reply_count} ${p.reply_count === 1 ? "reply" : "replies"}`;

// Posts are stored without images, so an image-only body has nothing to show.
function bodyHtml(o, mediaNote) {
  if (!o.text_empty) return o.content_html || "";
  const note = o.has_media ? mediaNote : "No body stored.";
  return `<p class="empty">${esc(note)}</p>`;
}

function snippetLine(html) {
  return html
    ? `<p class="excerpt snip">${html}</p>`
    : '<p class="excerpt muted">no text content</p>';
}

const WORD_CHAR = String.raw`[\p{L}\p{N}_]`;
const WORD_CHAR_RE = new RegExp(`^${WORD_CHAR}$`, "u");
const isWordChar = (ch) => ch !== undefined && WORD_CHAR_RE.test(ch);

// A query is split on whitespace into terms that must all match as substrings.
// "quoted text" is one literal term. Whitespace at the start or end of the query
// makes the first or last bare word match from or to a word boundary, so "gif " skips "gift".
function parseTerms(q) {
  const terms = [...q.matchAll(/"([^"]*)"|(\S+)/g)]
    .filter((m) => (m[1] ?? m[2]) !== "")
    .map((m) => ({ text: (m[1] ?? m[2]).toLowerCase(), bare: m[2] !== undefined,
                   wordStart: false, wordEnd: false }));
  if (terms.length) {
    terms[0].wordStart = terms[0].bare && /^\s/.test(q);
    terms.at(-1).wordEnd = terms.at(-1).bare && /\s$/.test(q);
  }
  return terms;
}

function findTerm(lower, term, from = 0) {
  for (let i = lower.indexOf(term.text, from); i !== -1; i = lower.indexOf(term.text, i + 1)) {
    if (term.wordStart && isWordChar(lower[i - 1])) continue;
    if (term.wordEnd && isWordChar(lower[i + term.text.length])) continue;
    return i;
  }
  return -1;
}

// Returns the earliest match as { index, length } when every term is present, otherwise null.
function matchTerms(lower, terms) {
  let first = null;
  for (const term of terms) {
    const index = findTerm(lower, term);
    if (index === -1) return null;
    if (!first || index < first.index) first = { index, length: term.text.length };
  }
  return first;
}

function highlight(text, terms) {
  if (!terms.length) return esc(text);
  const alternatives = [...terms].sort((a, b) => b.text.length - a.text.length).map((t) =>
    (t.wordStart ? `(?<!${WORD_CHAR})` : "") +
    t.text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&") +
    (t.wordEnd ? `(?!${WORD_CHAR})` : ""));
  const pattern = new RegExp(`(${alternatives.join("|")})`, "giu");
  return text
    .split(pattern)
    .map((part, i) => (i % 2 ? `<span class="hl">${esc(part)}</span>` : esc(part)))
    .join("");
}

function snippetAround(text, match, terms) {
  const start = Math.max(0, match.index - SNIPPET_RADIUS);
  const end = Math.min(text.length, match.index + match.length + SNIPPET_RADIUS);
  const piece = text.slice(start, end).replace(/\s+/g, " ");
  return (start > 0 ? "… " : "") + highlight(piece, terms) + (end < text.length ? " …" : "");
}

// ------------------------------------------------------------------ routing

function parseHash() {
  const raw = location.hash.replace(/^#\/?/, "");
  const [path, query] = raw.split("?");
  const params = new URLSearchParams(query || "");
  const parts = path.split("/").filter(Boolean);
  const num = (v) => (Number.isFinite(Number(v)) && v !== null && v !== "" ? Number(v) : null);
  const page = Math.max(1, Math.floor(num(params.get("page")) || 1));
  const base = { name: "browse", discussion: null, sort: "recent", q: "", scope: "all", page, id: null };
  if (parts[0] === "post" && num(parts[1]) !== null) return { ...base, name: "post", id: num(parts[1]) };
  if (parts[0] === "brushes") {
    const date = (key) => (/^\d{4}-\d{2}-\d{2}$/.test(params.get(key)) ? params.get(key) : "");
    const year = /^\d{4}$/.test(params.get("year")) ? params.get("year") : "";
    const requested = (params.get("feat") || "").split(",");
    return { ...base, name: "brushes", q: params.get("q") || "", by: params.get("by") || "",
             feats: FEATURES.map(([key]) => key).filter((key) => requested.includes(key)), from: date("from") || (year && `${year}-01-01`),
             to: date("to") || (year && `${year}-12-31`), sort: params.get("sort") || "newest" };
  }
  if (parts[0] === "search") {
    return { ...base, name: "search", q: params.get("q") || "", discussion: num(params.get("d")),
             scope: params.get("in") === "title" ? "title" : "all" };
  }
  const sort = params.get("sort");
  return { ...base, discussion: parts[0] === "d" ? num(parts[1]) : null,
           sort: sort in SORTS ? sort : "recent" };
}

function go(hash) {
  if (location.hash === hash) render();
  else location.hash = hash;
}

function render() {
  const previous = state.view?.name;
  state.view = parseHash();
  const brushes = state.view.name === "brushes";
  // keep the drawer open while picking several brush filters
  if (!(brushes && previous === "brushes")) setNavOpen(false);
  document.body.classList.toggle("brushes", brushes);
  el.input.value = state.view.name === "search" ? state.view.q : "";
  el.scope.value = state.view.scope;
  el.brushInput.value = brushes ? state.view.q : "";
  el.meta.textContent = brushes
    ? `${(state.meta.brushes || 0).toLocaleString()} brushes`
    : state.metaLine;
  renderSidebar();
  if (state.view.name === "search") return renderSearch();
  if (state.view.name === "post") return renderPost();
  if (state.view.name === "brushes") return renderBrushes();
  return renderList();
}

// ------------------------------------------------------------------ sidebar

function renderSidebar() {
  if (state.view.name === "brushes") {
    // once loaded, drawBrushes replaces the filters itself and needs the focused one still there
    if (!state.brushes) el.sidebar.innerHTML = "";
    return;
  }
  const communities = new Map();
  for (const d of state.meta.discussions) {
    if (!communities.has(d.community)) communities.set(d.community, []);
    communities.get(d.community).push(d);
  }
  let html = `<a class="nav-item${state.view.name === "browse" && !state.view.discussion ? " active" : ""}" href="#/">
      <span>All discussions</span><span class="count">${state.meta.posts.toLocaleString()}</span></a>`;
  for (const [name, list] of communities) {
    html += `<h3>${esc(name)}</h3>`;
    for (const d of list) {
      const active = state.view.discussion === d.id ? " active" : "";
      html += `<a class="nav-item${active}" href="#/d/${d.id}">
        <span>${esc(d.name)}</span><span class="count">${d.post_count.toLocaleString()}</span></a>`;
    }
  }
  el.sidebar.innerHTML = html;
}

// -------------------------------------------------------------------- posts

function postCard(p) {
  return `<div class="post" data-post="${p.id}">
    <h4>${esc(p.subject || "(no subject)")}</h4>
    <div class="byline">
      <span>${esc(p.author_name || "unknown")}</span>
      <span>·</span><span>${esc(when(p))}</span>
      <span class="pill">${replyCount(p)}</span>
      ${p.loves ? `<span class="pill">+${p.loves}</span>` : ""}
      ${statusPill(p)}
      ${state.view.discussion ? "" : `<span class="pill">${esc(p.community)} / ${esc(p.discussion)}</span>`}
    </div>
    ${p.excerpt
      ? `<p class="excerpt">${esc(p.excerpt)}</p>`
      : '<p class="excerpt muted">no text content</p>'}
  </div>`;
}

function listHash(view, patch) {
  const merged = { discussion: view.discussion, sort: view.sort, page: 1, ...patch };
  const params = new URLSearchParams();
  if (merged.sort !== "recent") params.set("sort", merged.sort);
  if (merged.page > 1) params.set("page", merged.page);
  const query = params.toString();
  return `#/${merged.discussion ? `d/${merged.discussion}` : ""}${query ? `?${query}` : ""}`;
}

function paginate(items, view) {
  const pages = Math.max(1, Math.ceil(items.length / PAGE_SIZE));
  const page = Math.min(view.page, pages);
  const start = (page - 1) * PAGE_SIZE;
  return { items: items.slice(start, start + PAGE_SIZE), page, pages, start };
}

function pager(page, pages, hashFor, position) {
  if (pages <= 1) return "";
  const step = (n, label) => n < 1 || n > pages
    ? `<span class="btn disabled">${label}</span>`
    : `<a class="btn" href="${hashFor(n)}">${label}</a>`;
  return `<nav class="pager ${position}" aria-label="Pages">${step(page - 1, "← Prev")}
    <span class="sub">Page ${page.toLocaleString()} of ${pages.toLocaleString()}</span>${step(page + 1, "Next →")}</nav>`;
}

function renderList() {
  const v = state.view;
  state.seq++;
  const d = state.discussions.get(v.discussion);
  const matching = state.posts
    .filter((p) => v.discussion === null || p.discussion_id === v.discussion)
    .sort(SORTS[v.sort]);
  const { items, page, pages, start } = paginate(matching, v);
  const hashFor = (n) => listHash(v, { page: n });
  el.pane.innerHTML = `<div class="pane-head">
      <h2>${d ? esc(`${d.community} / ${d.name}`) : "All discussions"}</h2>
      <span class="sub">${d ? esc(d.description || "") : "every public post in the archive"}</span>
    </div>
    <div class="controls">
      <label class="sub">Sort
        <select id="sort">
          ${Object.keys(SORTS).map((s) =>
            `<option value="${s}"${s === v.sort ? " selected" : ""}>${s}</option>`).join("")}
        </select>
      </label>
      <span class="sub">${rangeLabel(start, items.length, matching.length)}</span>
    </div>
    ${pager(page, pages, hashFor, "top")}
    <div id="list">${items.map(postCard).join("")}</div>
    ${pager(page, pages, hashFor, "bottom")}`;
  document.getElementById("sort").onchange = (e) => go(listHash(v, { sort: e.target.value }));
}

function rangeLabel(start, count, total, noun = "") {
  const range = count ? `${(start + 1).toLocaleString()}–${(start + count).toLocaleString()}` : "0";
  return `${range} of ${total.toLocaleString()}${noun}`;
}

async function renderPost() {
  const seq = ++state.seq;
  el.pane.innerHTML = '<div class="empty">Loading…</div>';
  try {
    const detail = await loadJson(`data/post/${state.view.id}.json`);
    if (seq !== state.seq) return;
    const p = { ...state.byId.get(state.view.id), ...detail };
    el.pane.innerHTML = `<div class="pane-head"><a href="#/" data-back>← back</a>
        <span class="sub">${esc(p.community)} / ${esc(p.discussion)} ·
          <a href="${esc(originalUrl(p.id))}" target="_blank" rel="noopener noreferrer">view original</a></span></div>
      <div class="article">
        <h2>${esc(p.subject || "(no subject)")}</h2>
        <div class="byline sub">
          <span>${esc(p.author_name || "unknown")}</span><span>·</span><span>${esc(when(p))}</span>
          <span class="pill">${replyCount(p)}</span>
          ${p.loves ? `<span class="pill">+${p.loves}</span>` : ""}
          ${statusPill(p)}
        </div>
        <div class="body">${bodyHtml(p, "This post only contains images or video, which this archive does not store.")}</div>
      </div>
      <div id="replies">${p.replies.map(replyCard).join("")}</div>`;
  } catch (err) {
    if (seq !== state.seq) return;
    el.pane.innerHTML = `<div class="error">${esc(err.message)}</div>`;
  }
}

function replyCard(r) {
  return `<div class="reply">
    <div class="byline"><b>${esc(r.author_name || "unknown")}</b> · ${esc(when(r))}
      ${r.loves ? `<span class="pill">+${r.loves}</span>` : ""}</div>
    <div class="body">${bodyHtml(r, "Image-only reply, not stored in this archive.")}</div>
  </div>`;
}

// ------------------------------------------------------------------- search

// Lowercasing once on load keeps each search to a plain indexOf per text.
function lowercased({ posts, replies }) {
  for (const row of [...posts, ...replies]) row.push(row.at(-1).toLowerCase());
  return { posts, replies };
}

function matchPosts(terms, scope, discussion) {
  if (!terms.length) return { posts: [], replies: [] };
  const inScope = (p) => discussion === null || p.discussion_id === discussion;
  const hits = new Map();
  for (const p of state.posts) {
    if (inScope(p) && matchTerms((p.subject || "").toLowerCase(), terms)) {
      hits.set(p.id, { post: p, titleHit: true, snippet: "" });
    }
  }
  const replies = [];
  if (scope === "all") {
    for (const [id, text, lower] of state.searchText.posts) {
      const p = state.byId.get(id);
      const match = matchTerms(lower, terms);
      if (!match || !inScope(p)) continue;
      const hit = hits.get(id) || { post: p, titleHit: false };
      hit.snippet = snippetAround(text, match, terms);
      hits.set(id, hit);
    }
    for (const [id, postId, text, lower] of state.searchText.replies) {
      const p = state.byId.get(postId);
      const match = matchTerms(lower, terms);
      if (!match || !inScope(p)) continue;
      replies.push({ id, post: p, snippet: snippetAround(text, match, terms) });
    }
  }
  const posts = [...hits.values()].sort((a, b) => b.titleHit - a.titleHit || b.post.id - a.post.id);
  return { posts, replies };
}

async function renderSearch() {
  const v = state.view;
  const seq = ++state.seq;
  v.terms = parseTerms(v.q);
  const d = state.discussions.get(v.discussion);
  el.pane.innerHTML = `<div class="pane-head"><h2>Results for “${esc(v.q)}”</h2>
      <span class="sub">${v.scope === "title" ? "titles only" : "titles and bodies"}${
        d ? ` · in ${esc(d.community)} / ${esc(d.name)}` : ""}
        · <a href="#/search?q=${encodeURIComponent(v.q)}&in=${v.scope}">search everywhere</a></span>
    </div>
    <div id="results" class="empty">Searching…</div>`;
  const results = document.getElementById("results");
  try {
    if (v.scope === "all" && !state.searchText) state.searchText = lowercased(await loadJson("data/search.json"));
    if (seq !== state.seq) return;
    const { posts, replies } = matchPosts(v.terms, v.scope, v.discussion);
    if (!posts.length && !replies.length) {
      results.textContent = "No matches.";
      return;
    }
    const truncated = posts.length > RESULT_LIMIT || replies.length > RESULT_LIMIT;
    results.className = "";
    results.innerHTML = `
      <div class="pane-head"><span class="sub">${posts.length.toLocaleString()} post(s)${
        v.scope === "all" ? `, ${replies.length.toLocaleString()} reply match(es)` : ""}${
        truncated ? `, showing the first ${RESULT_LIMIT} of each` : ""}</span></div>
      ${posts.slice(0, RESULT_LIMIT).map(searchPost).join("")}
      ${replies.length ? '<h3 class="sub">Reply matches</h3>' : ""}
      ${replies.slice(0, RESULT_LIMIT).map(searchReply).join("")}`;
  } catch (err) {
    if (seq !== state.seq) return;
    results.innerHTML = `<div class="error">${esc(err.message)}</div>`;
  }
}

const archivedLink = (p) => `<a href="#/post/${p.id}">archived copy</a>`;

function searchPost({ post: p, snippet }) {
  return `<div class="post" data-original="${esc(originalUrl(p.id))}">
    <h4>${p.subject ? highlight(p.subject, state.view.terms) : "(no subject)"}</h4>
    <div class="byline">
      <span>${esc(p.author_name || "unknown")}</span><span>·</span><span>${esc(when(p))}</span>
      <span class="pill">${esc(p.community)} / ${esc(p.discussion)}</span>
      <span class="pill">${replyCount(p)}</span>
      ${statusPill(p)}
      ${archivedLink(p)}
    </div>
    ${state.view.scope === "all" ? snippetLine(snippet) : ""}
  </div>`;
}

function searchReply({ post: p, snippet }) {
  return `<div class="post" data-original="${esc(originalUrl(p.id))}">
    <h4 class="sub">re: ${esc(p.subject || "(no subject)")}</h4>
    <div class="byline">
      <span class="pill">${esc(p.community)} / ${esc(p.discussion)}</span>
      ${archivedLink(p)}
    </div>
    ${snippetLine(snippet)}
  </div>`;
}

// ------------------------------------------------------------------- brushes

const BRUSH_SORTS = {
  newest: (a, b) => b.id - a.id,
  oldest: (a, b) => a.id - b.id,
  name: (a, b) => a._lower.localeCompare(b._lower) || b.id - a.id,
  biggest: (a, b) => b.bytes - a.bytes || b.id - a.id,
};

const headLabel = (v) =>
  v === "custom" ? "custom image" : v === "none" ? "default" : v.replace(/^head_/, "").replace(/_/g, " ");

const texLabel = (v) =>
  v === "custom" ? "custom image" : v === "none" ? "none" : v.replace(/^texture_/, "texture ").replace(/_/g, " ");

// Flags computed by export.py from each brush's own settings; these replace the
// head and texture selects, which were 73% and 61% empty buckets.
const FEATURES = [
  ["pressure", "Pressure-sensitive", "Pen pressure changes the size or flow."],
  ["tilt", "Tilt-sensitive", "Pen tilt changes the flow, scatter or size. The common default size curve is not counted."],
  ["speed", "Speed-sensitive", "A speed-based (velocity) effect is switched on, so the stroke changes with drawing speed."],
  ["stamp", "Stamp / pattern", "Widely spaced stamps (spacing 0.5 or more)."],
  ["scatter", "Scatter", "Strokes are scattered around the path (scatter jitter above 0.05)."],
  ["color", "Color variation", "Hue, saturation or brightness vary along the stroke (jitter above 0.05)."],
  ["bleed", "Bleed", "Has bleed settings."],
  ["pixel", "Pixel grid", "Has pixel-grid settings."],
  ["texture", "Texture", "Uses a stroke texture, either a custom image or one of the built-in textures."],
];

const featLabel = (v) => (FEATURES.find(([key]) => key === v) || [v, v])[1];

// .prbr downloads link to infinitestudio.art; previews are stored with the archive
const brushFile = (b) => `${state.meta.site}/users/${b.loc}`;
const brushPreview = (b) => `data/preview/${b.id}.avif`;

function indexBrushes(list) {
  const authors = new Map(), feats = new Map();
  let first = "", last = "";
  const bump = (map, key) => map.set(key, (map.get(key) || 0) + 1);
  for (const b of list) {
    b._lower = b.name.toLowerCase();
    b._uid = b.loc.split("/")[7];
    if (b.by) state.authorNames.set(b._uid, b.by);
    bump(authors, b._uid);
    if (b.at && (!first || b.at < first)) first = b.at;
    if (b.at > last) last = b.at;
    for (const f of b.feats || []) bump(feats, f);
  }
  const byCount = (map) => [...map].sort((a, b) => b[1] - a[1] || String(a[0]).localeCompare(String(b[0])));
  state.facets = {
    authors: byCount(authors),
    first,
    last,
    feats,
  };
  state.brushes = list;
}

function brushHash(view, patch) {
  const merged = { q: view.q, by: view.by, feats: view.feats, from: view.from, to: view.to,
                   sort: view.sort, page: 1, ...patch };
  const params = new URLSearchParams();
  for (const key of ["q", "by", "from", "to"]) if (merged[key]) params.set(key, merged[key]);
  if (merged.feats?.length) params.set("feat", merged.feats.join(","));
  if (merged.sort && merged.sort !== "newest") params.set("sort", merged.sort);
  if (merged.page > 1) params.set("page", merged.page);
  const query = params.toString();
  return `#/brushes${query ? `?${query}` : ""}`;
}

function matchesBrush(b, v, terms) {
  if (v.by && b._uid !== v.by) return false;
  if (!v.feats.every((f) => (b.feats || []).includes(f))) return false;
  if ((v.from || v.to) && (!b.at || b.at < v.from || (v.to && b.at > v.to))) return false;
  return !terms.length || !!matchTerms(b._lower, terms);
}

function selectOptions(anyLabel, values, current, label) {
  return `<option value="">${esc(anyLabel)}</option>` + values.map(([key, count]) =>
    `<option value="${esc(key)}"${String(key) === String(current) ? " selected" : ""}>${
      esc(label(key))} (${count.toLocaleString()})</option>`).join("");
}

const DOWNLOAD_ICON = '<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" ' +
  'stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
  '<path d="M12 4v11M7 10.5l5 5 5-5M5 20h14"/></svg>';

function brushCard(b, terms) {
  const name = terms.length ? highlight(b.name, terms) : esc(b.name);
  const pills = [];
  if (b.head && b.head !== "none") pills.push(`<span class="pill">head: ${esc(headLabel(b.head))}</span>`);
  if (b.texture && b.texture !== "none") pills.push(`<span class="pill">texture: ${esc(texLabel(b.texture))}</span>`);
  for (const f of b.feats || []) pills.push(`<span class="pill">${esc(featLabel(f).toLowerCase())}</span>`);
  const s = b.settings || {};
  const numbers = [["spacing", s.spacing], ["flow", s.flow], ["smudge", s.smudge], ["strength", s.strength]]
    .filter(([, value]) => typeof value === "number")
    .map(([label, value]) => `${label} ${value}`).join(" · ");
  return `<div class="brush">
    <div class="brush-thumb${b.pv ? "" : " noimg"}">${
      b.pv ? `<img loading="lazy" alt="" src="${brushPreview(b)}">` : ""}</div>
    <div class="brush-body">
      <div class="brush-head">
        <h4>${name}</h4>
        <div class="byline">
          <span>${esc(b.by || "unknown")}</span><span>·</span><span>${esc(b.at || "undated")}</span>
        </div>
      </div>
      ${pills.length ? `<div class="tags">${pills.join("")}</div>` : ""}
      ${numbers ? `<div class="byline brush-num">${esc(numbers)}</div>` : ""}
    </div>
    <a class="brush-dl" href="${esc(brushFile(b))}" target="_blank" rel="noopener"
       title="Download .prbr from infinitestudio.art">${DOWNLOAD_ICON}<span>Download</span></a>
  </div>`;
}

// each filter is [patch that removes it, label]
function activeFilters(v) {
  const range = [v.from && `from ${v.from}`, v.to && `to ${v.to}`].filter(Boolean).join(" ");
  return [
    v.by && [{ by: "" }, state.authorNames.get(v.by) || v.by],
    ...v.feats.map((f) => [{ feats: v.feats.filter((other) => other !== f) }, featLabel(f)]),
    range && [{ from: "", to: "" }, range],
  ].filter(Boolean);
}

function renderBrushFilters(v) {
  const featureChecks = FEATURES
    .filter(([key]) => state.facets.feats.has(key))
    .map(([key, label]) => `<label class="check">
      <input type="checkbox" id="brush-feat-${key}" value="${key}"${v.feats.includes(key) ? " checked" : ""}>
      ${esc(label)} (${state.facets.feats.get(key).toLocaleString()})</label>`)
    .join("");
  const focused = document.activeElement?.id;
  const active = activeFilters(v);
  const range = `min="${state.facets.first}" max="${state.facets.last}"`;
  el.sidebar.innerHTML = `<h3>Filters</h3>
    <div class="side-filters">
      <div class="field">
        <label for="brush-by">Uploader</label>
        <select id="brush-by">${selectOptions("Any uploader", state.facets.authors, v.by, (k) => state.authorNames.get(k) || k)}</select>
      </div>
      <div class="field">
        <div class="field-head">
          <span id="brush-feats-label">Features</span>
          <button type="button" class="info" id="feat-info" aria-label="About brush features">i</button>
        </div>
        <div id="brush-feats" class="checks" role="group" aria-labelledby="brush-feats-label">${featureChecks}</div>
      </div>
      <div class="field">
        <label for="brush-from">Uploaded</label>
        <div class="date-range">
          <input type="date" id="brush-from" aria-label="Uploaded from" ${range} value="${v.from}"${v.to ? ` max="${v.to}"` : ""}>
          <input type="date" id="brush-to" aria-label="Uploaded to" ${range} value="${v.to}"${v.from ? ` min="${v.from}"` : ""}>
        </div>
      </div>
      ${active.length ? `<a href="${brushHash(v, { by: "", feats: [], from: "", to: "" })}">Clear filters</a>` : ""}
    </div>`;
  for (const [id, key] of [["brush-by", "by"], ["brush-from", "from"], ["brush-to", "to"]]) {
    document.getElementById(id).addEventListener("change",
      (e) => go(brushHash(v, { [key]: e.target.value })));
  }
  document.getElementById("brush-feats").addEventListener("change", (e) => {
    const feats = [...e.currentTarget.querySelectorAll(":checked")].map((box) => box.value);
    go(brushHash(v, { feats }));
  });
  if (focused) document.getElementById(focused)?.focus();
  document.getElementById("feat-info").addEventListener("click", () => el.featDialog.showModal());
  el.navBadge.textContent = active.length;
  el.navBadge.hidden = !active.length;
}

function filterChips(v) {
  const chips = activeFilters(v).map(([patch, label]) =>
    `<a class="chip" href="${brushHash(v, patch)}" aria-label="Remove filter ${esc(label)}">${esc(label)} <span aria-hidden="true">×</span></a>`);
  return chips.length ? `<div class="chips">${chips.join("")}</div>` : "";
}

function drawBrushes() {
  const v = state.view;
  state.seq++;
  const terms = parseTerms(v.q);
  const matching = state.brushes
    .filter((b) => matchesBrush(b, v, terms))
    .sort(BRUSH_SORTS[v.sort] || BRUSH_SORTS.newest);
  const { items, page, pages, start } = paginate(matching, v);
  const hashFor = (n) => brushHash(v, { page: n });
  renderBrushFilters(v);
  el.pane.innerHTML = `<div class="pane-head">
      <a class="back" href="#/">← Forum</a>
      <h2>Community brushes</h2>
      <span class="sub">uploaded by app users · downloads come from infinitestudio.art</span>
    </div>
    <div class="controls">
      <select id="brush-sort" aria-label="Sort">${Object.keys(BRUSH_SORTS).map((s) =>
        `<option value="${s}"${s === v.sort ? " selected" : ""}>${s}</option>`).join("")}</select>
      <span class="sub">${rangeLabel(start, items.length, matching.length, " brushes")}</span>
    </div>
    ${filterChips(v)}
    ${pager(page, pages, hashFor, "top")}
    <div id="list">${items.length ? items.map((b) => brushCard(b, terms)).join("")
      : '<p class="empty">No brushes match.</p>'}</div>
    ${pager(page, pages, hashFor, "bottom")}`;
  document.getElementById("brush-sort").addEventListener("change",
    (e) => go(brushHash(v, { sort: e.target.value })));
  // previews for the oldest brushes do not exist; capture=true catches img errors on the list
  document.getElementById("list").addEventListener("error", (e) => {
    if (e.target.tagName === "IMG") e.target.parentElement.classList.add("noimg");
  }, true);
}

async function renderBrushes() {
  const seq = ++state.seq;
  if (!state.brushes) {
    el.pane.innerHTML = '<div class="empty">Loading…</div>';
    try {
      indexBrushes(await loadJson("data/brushes.json"));
    } catch (err) {
      if (seq === state.seq) el.pane.innerHTML = `<div class="error">${esc(err.message)}</div>`;
      return;
    }
    if (seq !== state.seq) return;
  }
  drawBrushes();
}

// -------------------------------------------------------------------- wiring

// the brush files live on infinitestudio.art, which some browsers show as text instead of saving
const SKIP_DL_NOTICE = "skipDownloadNotice";

function skipDownloadNotice() {
  try { return localStorage.getItem(SKIP_DL_NOTICE) === "1"; } catch { return false; }
}

el.dlContinue.addEventListener("click", () => {
  try {
    if (el.dlSkip.checked) localStorage.setItem(SKIP_DL_NOTICE, "1");
  } catch {}
  el.dlDialog.close();
});
document.getElementById("feat-list").innerHTML = FEATURES.map(([, label, hint]) =>
  `<dt>${esc(label)}</dt><dd>${esc(hint)}</dd>`).join("");

el.dlCancel.addEventListener("click", () => el.dlDialog.close());

el.pane.addEventListener("click", (e) => {
  if (e.target.closest(".pager a")) window.scrollTo(0, 0);
  const dl = e.target.closest(".brush-dl");
  if (dl && !skipDownloadNotice()) {
    e.preventDefault();
    el.dlContinue.href = dl.href;
    el.dlSkip.checked = false;
    el.dlDialog.showModal();
    return;
  }
  if (e.target.closest("[data-back]")) {
    e.preventDefault();
    if (history.length > 1) history.back();
    else go("#/");
    return;
  }
  if (e.target.closest("a")) return;
  const card = e.target.closest(".post");
  if (!card) return;
  if (card.dataset.original) window.open(card.dataset.original, "_blank", "noopener");
  else go(`#/post/${card.dataset.post}`);
});

el.form.addEventListener("submit", (e) => {
  e.preventDefault();
  const q = el.input.value;
  if (q.trim()) go(`#/search?q=${encodeURIComponent(q)}&in=${el.scope.value}`);
  else go("#/");
});

// changing the scope re-runs an open search
el.scope.addEventListener("change", () => {
  if (state.view.name === "search") el.form.requestSubmit();
});

el.brushForm.addEventListener("submit", (e) => {
  e.preventDefault();
  go(brushHash(state.view, { q: el.brushInput.value.trim() }));
});

// the search field's clear button empties the box without submitting
el.brushInput.addEventListener("input", () => {
  if (state.view.name === "brushes" && !el.brushInput.value && state.view.q) {
    go(brushHash(state.view, { q: "" }));
  }
});

function setNavOpen(open) {
  document.body.classList.toggle("nav-open", open);
  el.navToggle.setAttribute("aria-expanded", open);
}

el.navToggle.addEventListener("click", () => setNavOpen(!document.body.classList.contains("nav-open")));
el.scrim.addEventListener("click", () => setNavOpen(false));
el.sidebar.addEventListener("click", (e) => { if (e.target.closest("a")) setNavOpen(false); });
document.addEventListener("keydown", (e) => { if (e.key === "Escape") setNavOpen(false); });

// ------------------------------------------------------------------- theme

// no stored choice means the page follows the system setting
const THEMES = ["system", "light", "dark"];

function currentTheme() {
  const t = document.documentElement.dataset.theme;
  return THEMES.includes(t) ? t : "system";
}

function showTheme(theme) {
  const root = document.documentElement;
  if (theme === "system") delete root.dataset.theme;
  else root.dataset.theme = theme;
  const label = `Theme: ${theme}. Click to change.`;
  el.themeToggle.title = label;
  el.themeToggle.setAttribute("aria-label", label);
}

el.themeToggle.addEventListener("click", () => {
  const next = THEMES[(THEMES.indexOf(currentTheme()) + 1) % THEMES.length];
  showTheme(next);
  try {
    if (next === "system") localStorage.removeItem("theme");
    else localStorage.setItem("theme", next);
  } catch {}
});

showTheme(currentTheme());

window.addEventListener("hashchange", render);

(async function start() {
  try {
    state.meta = await loadJson("data/meta.json");
    state.discussions = new Map(state.meta.discussions.map((d) => [d.id, d]));
    indexPosts(await loadJson("data/posts.json"));
  } catch (err) {
    el.pane.innerHTML = `<div class="error">Could not load the archive: ${esc(err.message)}</div>`;
    return;
  }
  const scraped = state.meta.scraped_at ? state.meta.scraped_at.slice(0, 10) : "?";
  state.metaLine = `${state.meta.posts.toLocaleString()} posts · ${state.meta.replies.toLocaleString()} replies · crawled ${scraped}`;
  render();
})();

