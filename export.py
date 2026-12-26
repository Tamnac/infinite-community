#!/usr/bin/env python3
"""Export the scraped community database as static JSON for the web viewer.

    python export.py --db community.db --out web/data

Writes:

    meta.json         discussions, counts, crawl time
    posts.json        one compact row per post, used for browsing and title search
    search.json       post and reply plain text, loaded on the first body search
    post/<id>.json    one post with its sanitized body and replies
    brushes.json      one row per community brush (brushes.py)
    preview/<id>.avif the 512x128 brush previews, encoded from the .prbr at scrape time

Scraped post bodies are user generated HTML, so they are sanitized with an
element allowlist before they are written.
"""

from __future__ import annotations

import argparse
import contextlib
import html as html_mod
import json
import math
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
    # allow_nan=False: a few brushes store Infinity/NaN in their properties
    path.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False),
                    encoding="utf-8")


def has_table(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
    ).fetchone() is not None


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
    counts["brushes"] = conn.execute(
        "SELECT COUNT(*) FROM brushes WHERE status = 'ok'"
    ).fetchone()[0] if has_table(conn, "brushes") else 0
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


def source_name(src: dict, custom_key: str, name_key: str) -> str:
    """Which head or texture bitmap a brush uses: a built-in name, 'custom', or 'none'."""
    if src.get(custom_key):
        return "custom"
    value = src.get(name_key)
    return value if isinstance(value, str) and value and value != "-1" else "none"


def rounded(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return round(value, 3)


def brush_settings(props: dict) -> dict:
    head = props.get("head-properties") or {}
    blend = props.get("blend-properties") or {}
    stroke = props.get("stroke-properties") or {}
    return {
        "spacing": rounded(head.get("spacing")),
        "paint": rounded(stroke.get("paint-size")),
        "size_max": rounded(stroke.get("size-maximum")),
        "flow": rounded(blend.get("flow")),
        "smudge": rounded(blend.get("smudge")),
        "strength": rounded(blend.get("strength")),
    }


def brush_features(props: dict) -> list[str]:
    """Filter flags read from the brush's own settings; listed in display order."""
    def block(name: str) -> dict:
        value = props.get(name)
        return value if isinstance(value, dict) else {}

    def number(value: object) -> float:
        return value if isinstance(value, (int, float)) and not isinstance(value, bool) else 0

    jitter, dynamics = block("jitter-properties"), block("dynamics-properties")
    head = block("head-properties")
    src = block("source-properties")
    color = max(number(jitter.get(k)) for k in (
        "color-hue", "color-saturation", "color-brightness", "hue", "saturation", "brightness"))
    texture = src.get("stroke texture")

    def affects(input_name: str, *targets: str) -> bool:
        return any(dynamics.get(f"{input_name} - effects {t}") is True for t in targets)

    # most brushes have tilt-to-size on with this mild default curve, so it doesn't count
    tilt_curve = dynamics.get("tilt profile - size")
    custom_tilt_size = affects("tilt", "size") and tilt_curve != [0, 1, 0.5, 1, 1, 0.75]

    flags = []
    if affects("pressure", "size", "flow"):
        flags.append("pressure")
    if custom_tilt_size or affects("tilt", "flow", "scatter"):
        flags.append("tilt")
    if any(v is True for k, v in dynamics.items() if k.startswith("velocity - effects")):
        flags.append("speed")
    if number(head.get("spacing")) >= 0.5:
        flags.append("stamp")
    if number(jitter.get("scatter")) > 0.05:
        flags.append("scatter")
    if color > 0.05:
        flags.append("color")
    if "bleed-properties" in props:
        flags.append("bleed")
    if "pixel-properties" in props:
        flags.append("pixel")
    if src.get("custom-stroke texture") or (isinstance(texture, str) and texture.startswith("texture_")):
        flags.append("texture")
    return flags


def export_brushes(conn: sqlite3.Connection, out: Path) -> int:
    """One compact row per downloadable brush and its stored AVIF preview."""
    if not has_table(conn, "brushes"):
        return 0
    # Uploaders are forum users: posts.author_id matches the id built from the brush path.
    authors: dict[str, str] = {}
    for r in conn.execute(
        """SELECT author_id, author_name, COUNT(*) AS n FROM posts
           WHERE author_id IS NOT NULL AND COALESCE(author_name, '') != ''
           GROUP BY author_id, author_name ORDER BY n"""
    ):
        authors.setdefault(r["author_id"], r["author_name"])
    preview_dir = out / "preview"
    preview_dir.mkdir(parents=True)
    rows = []
    for r in conn.execute(
        """SELECT id, name, loc, author_id, uploaded_at, bytes, props, preview
           FROM brushes WHERE status = 'ok' ORDER BY id DESC"""
    ):
        props = json.loads(r["props"] or "{}")
        src = props.get("source-properties") or {}
        has_preview = r["preview"] is not None
        if has_preview:
            (preview_dir / f"{r['id']}.avif").write_bytes(r["preview"])
        rows.append({
            "id": r["id"],
            "name": r["name"],
            "loc": r["loc"],
            "pv": 1 if has_preview else 0,
            "at": (r["uploaded_at"] or "")[:10],
            # 649 old files have no timestamp in their name; their author id is the numeric half
            "by": authors.get(r["author_id"]) or (r["author_id"] or "").rpartition(".")[2],
            "bytes": r["bytes"] or 0,
            "parent": props.get("parent"),
            "head": source_name(src, "custom-head", "head"),
            "texture": source_name(src, "custom-stroke texture", "stroke texture"),
            "feats": brush_features(props),
            "settings": brush_settings(props),
        })
    write_json(out / "brushes.json", rows)
    return len(rows)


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
        n_brushes = export_brushes(conn, args.out)
    print(f"exported {n} posts and {n_brushes} brushes to {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
