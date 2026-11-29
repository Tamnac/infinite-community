#!/usr/bin/env python3
"""Export the scraped community database as static JSON for the web viewer.

    python export.py --db community.db --out web/data

Writes:

    meta.json         discussions, counts, crawl time
    posts.json        one compact row per post, used for browsing and title search
    search.json       post and reply plain text, loaded on the first body search
    post/<id>.json    one post with its sanitized body and replies

Scraped post bodies are user generated HTML, so they are sanitized with an
element allowlist before they are written.
"""

from __future__ import annotations

import argparse
import contextlib
import html as html_mod
import json
import re
import shutil
import sqlite3
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin

SITE = "https://www.infinitestudio.art"

ALLOWED_TAGS = {
    "p", "br", "hr", "strong", "b", "em", "i", "u", "s", "del", "ins",
    "ul", "ol", "li", "a", "blockquote", "code", "pre", "span", "div",
    "h1", "h2", "h3", "h4", "h5", "h6", "sub", "sup",
    "table", "thead", "tbody", "tr", "td", "th",
}
VOID_TAGS = {"br", "hr"}
DROP_CONTENT = {
    "script", "style", "iframe", "svg", "video", "audio", "object",
    "template", "noscript", "head", "form", "select", "textarea", "button",
    "canvas", "math", "applet",
}


class Sanitizer(HTMLParser):
    """Keep a small set of formatting elements, drop everything else."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.suppress = 0
        self.open: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in DROP_CONTENT:
            self.suppress += 1
            return
        if self.suppress or tag not in ALLOWED_TAGS:
            return
        if tag in VOID_TAGS:
            self.out.append(f"<{tag}>")
            return
        self.out.append(f"<{tag}{self.render_attrs(tag, attrs)}>")
        self.open.append(tag)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if tag in DROP_CONTENT:
            self.suppress = max(0, self.suppress - 1)
            return
        if self.suppress or tag in VOID_TAGS or tag not in self.open:
            return
        # close everything left open inside this element so the result is balanced
        while self.open:
            current = self.open.pop()
            self.out.append(f"</{current}>")
            if current == tag:
                return

    def handle_data(self, data):
        if not self.suppress:
            self.out.append(html_mod.escape(data, quote=False))

    def finish(self) -> str:
        while self.open:
            self.out.append(f"</{self.open.pop()}>")
        return "".join(self.out)

    @staticmethod
    def render_attrs(tag: str, attrs) -> str:
        if tag != "a":
            return ""
        href = next((v for k, v in attrs if k == "href" and v), None)
        if not href:
            return ""
        href = urljoin(SITE + "/", href)
        if not href.lower().startswith(("http://", "https://", "mailto:")):
            return ""
        return f' href="{html_mod.escape(href, quote=True)}" target="_blank" rel="noopener noreferrer"'


def sanitize(source: str | None) -> str:
    if not source:
        return ""
    p = Sanitizer()
    p.feed(source)
    p.close()
    return p.finish()


MEDIA_RE = re.compile(r"<(?:img|iframe|video|audio)\b", re.I)


def has_media(source: str | None) -> bool:
    """True if the post referenced an image or video, even though we drop them."""
    return bool(MEDIA_RE.search(source or ""))


def is_text_empty(clean_html: str) -> bool:
    """True when sanitized markup has no visible text left (image-only post)."""
    return not html_mod.unescape(re.sub(r"<[^>]+>", "", clean_html)).strip()


POST_COLUMNS = ("id", "discussion_id", "subject", "author_name", "time_ago", "posted_at",
                "status", "status_kind", "loves", "reply_count")


def write_json(path: Path, payload: object) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")


def export_meta(conn: sqlite3.Connection, out: Path) -> None:
    discussions = [dict(r) for r in conn.execute(
        """
        SELECT d.id, d.community, d.name, d.description, COUNT(p.id) AS post_count
        FROM discussions d LEFT JOIN posts p ON p.discussion_id = d.id
        GROUP BY d.id ORDER BY d.community, d.id
        """
    )]
    counts = dict(conn.execute(
        """SELECT (SELECT COUNT(*) FROM posts) AS posts,
                  (SELECT COUNT(*) FROM replies) AS replies,
                  (SELECT MAX(scraped_at) FROM posts) AS scraped_at"""
    ).fetchone())
    write_json(out / "meta.json", {"site": SITE, "discussions": discussions, **counts})


def export_post_index(conn: sqlite3.Connection, out: Path) -> None:
    """Posts sorted newest first; rows drop empty fields to keep the file small."""
    rows = []
    for r in conn.execute(
        f"""SELECT {', '.join(POST_COLUMNS)}, SUBSTR(COALESCE(content_text, ''), 1, 240) AS excerpt
            FROM posts ORDER BY id DESC"""
    ):
        rows.append({k: r[k] for k in r.keys() if r[k] not in (None, "", 0) or k == "id"})
    write_json(out / "posts.json", rows)


def export_search_text(conn: sqlite3.Connection, out: Path) -> None:
    posts = [[r["id"], r["content_text"] or ""] for r in conn.execute(
        "SELECT id, content_text FROM posts WHERE content_text != '' ORDER BY id DESC")]
    replies = [[r["id"], r["post_id"], r["content_text"] or ""] for r in conn.execute(
        "SELECT id, post_id, content_text FROM replies WHERE content_text != '' ORDER BY id DESC")]
    write_json(out / "search.json", {"posts": posts, "replies": replies})


def render_body(row: dict) -> dict:
    raw = row.pop("content_html") or ""
    row["content_html"] = sanitize(raw)
    row["has_media"] = has_media(raw)
    row["text_empty"] = is_text_empty(row["content_html"])
    return row


def export_posts(conn: sqlite3.Connection, out: Path) -> int:
    replies_by_post: dict[int, list[dict]] = {}
    for r in conn.execute(
        """SELECT id, post_id, content_html, author_name, time_ago, posted_at, loves
           FROM replies ORDER BY id"""
    ):
        reply = render_body(dict(r))
        replies_by_post.setdefault(reply.pop("post_id"), []).append(reply)

    directory = out / "post"
    directory.mkdir(parents=True)
    count = 0
    for r in conn.execute("SELECT id, content_html FROM posts"):
        post = render_body(dict(r))
        post["replies"] = replies_by_post.get(post["id"], [])
        write_json(directory / f"{post['id']}.json", post)
        count += 1
    return count


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", default="community.db", type=Path)
    ap.add_argument("--out", default=Path("web/data"), type=Path)
    args = ap.parse_args()

    if not args.db.exists():
        raise SystemExit(f"database {args.db} not found - run scrape.py first")

    if args.out.exists():
        shutil.rmtree(args.out)
    args.out.mkdir(parents=True)

    with contextlib.closing(sqlite3.connect(args.db)) as conn:
        conn.row_factory = sqlite3.Row
        export_meta(conn, args.out)
        export_post_index(conn, args.out)
        export_search_text(conn, args.out)
        n = export_posts(conn, args.out)
    print(f"exported {n} posts to {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
