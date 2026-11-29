const PAGE_SIZE = 50;
const RESULT_LIMIT = 60;
const SNIPPET_RADIUS = 80;

const state = {
  meta: null,
  posts: [],
  byId: new Map(),
  discussions: new Map(),
  searchText: null,
  view: null,
  seq: 0,
};

const el = {
  meta: document.getElementById("meta"),
  sidebar: document.getElementById("sidebar"),
  pane: document.getElementById("pane"),
  form: document.getElementById("search-form"),
  input: document.getElementById("search-input"),
  scope: document.getElementById("search-scope"),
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
  const base = { name: "browse", discussion: null, sort: "recent", q: "", scope: "all", offset: 0, id: null };
  if (parts[0] === "post" && num(parts[1]) !== null) return { ...base, name: "post", id: num(parts[1]) };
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
  state.view = parseHash();
  el.input.value = state.view.name === "search" ? state.view.q : "";
  el.scope.value = state.view.scope;
  renderSidebar();
  if (state.view.name === "search") return renderSearch();
  if (state.view.name === "post") return renderPost();
  return renderList();
}

// ------------------------------------------------------------------ sidebar

function renderSidebar() {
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

function renderList(append = false) {
  const v = state.view;
  if (!append) {
    state.seq++;
    const d = state.discussions.get(v.discussion);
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
      <span id="count" class="sub"></span>
    </div>
    <div id="list"></div>`;
    document.getElementById("sort").onchange = (e) => {
      const base = v.discussion ? `#/d/${v.discussion}` : "#/";
      go(`${base}?sort=${e.target.value}`);
    };
  }

  const matching = state.posts
    .filter((p) => v.discussion === null || p.discussion_id === v.discussion)
    .sort(SORTS[v.sort]);
  const page = matching.slice(v.offset, v.offset + PAGE_SIZE);
  const list = document.getElementById("list");
  list.insertAdjacentHTML("beforeend", page.map(postCard).join(""));
  v.offset += page.length;

  document.getElementById("count").textContent =
    `${v.offset.toLocaleString()} of ${matching.length.toLocaleString()}`;
  if (v.offset < matching.length) {
    list.insertAdjacentHTML("beforeend", '<button id="more">Load more</button>');
    document.getElementById("more").onclick = (e) => {
      e.target.remove();
      renderList(true);
    };
  }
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

// -------------------------------------------------------------------- wiring

el.pane.addEventListener("click", (e) => {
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
  el.meta.textContent = `${state.meta.posts.toLocaleString()} posts · ${state.meta.replies.toLocaleString()} replies · crawled ${scraped}`;
  render();
})();

