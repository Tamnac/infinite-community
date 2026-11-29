#!/usr/bin/env python3
"""Scrape the Infinite Studio community forum (infinitestudio.art) into SQLite.

The forum is a PHP app that renders its lists and detail views client side from
three JSON endpoints:

    scripts/fetch_posts.php    POST limit, start, discussion -> post cards
    scripts/fetch_post.php     POST post                  -> single post
    scripts/fetch_replies.php  POST limit, start, post    -> replies

The crawl is resumable: posts and replies carry a *_fetched flag, so re-running
only fetches what is still missing. Only public discussions are crawled.
"""

from __future__ import annotations

import argparse
import html as html_mod
import http.client
import json
import queue
import re
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path

SITE = "https://www.infinitestudio.art"
UA = "Mozilla/5.0 (X11; Linux x86_64) community-archiver/1.0"

LIST_BATCH = 500
REPLY_BATCH = 500

# discussion id -> (community, name, description); beta feedback (-1) is private
DISCUSSIONS = {
    1: ("Infinite Painter", "Ideas & Suggestions", "Offer ideas, features, and suggestions"),
    2: ("Infinite Painter", "Help & Support", "Ask for help or report an issue"),
    3: ("Infinite Painter", "Inspiration", "Share artwork, workflows, and stories"),
    4: ("Infinite Painter", "Release Notes", "List of changes for public versions"),
    11: ("Infinite Design", "Ideas & Suggestions", "Offer ideas, features, and suggestions"),
    12: ("Infinite Design", "Help & Support", "Ask for help or report an issue"),
    13: ("Infinite Design", "Inspiration", "Share artwork, workflows, and stories"),
    14: ("Infinite Design", "Release Notes", "List of changes for public versions"),
    21: ("Website", "Ideas & Suggestions", "Offer ideas, features, and suggestions"),
    22: ("Website", "Help & Support", "Ask for help or report an issue"),
    24: ("Website", "Release Notes", "List of changes to the website"),
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS discussions (
  id          INTEGER PRIMARY KEY,
  community   TEXT NOT NULL,
  name        TEXT NOT NULL,
  description TEXT
);

CREATE TABLE IF NOT EXISTS posts (
  id              INTEGER PRIMARY KEY,
  discussion_id   INTEGER NOT NULL REFERENCES discussions(id),
  subject         TEXT,
  content_html    TEXT,
  content_text    TEXT,
  author_name     TEXT,
  author_id       TEXT,
  time_ago        TEXT,
  age_seconds     INTEGER,
  posted_at       TEXT,
  status          TEXT,
  status_kind     TEXT,
  loves           INTEGER DEFAULT 0,
  reply_count     INTEGER DEFAULT 0,
  detail_fetched  INTEGER NOT NULL DEFAULT 0,
  replies_fetched INTEGER NOT NULL DEFAULT 0,
  scraped_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS replies (
  id           INTEGER PRIMARY KEY,
  post_id      INTEGER NOT NULL REFERENCES posts(id),
  content_html TEXT,
  content_text TEXT,
  author_name  TEXT,
  author_id    TEXT,
  time_ago     TEXT,
  age_seconds  INTEGER,
  posted_at    TEXT,
  loves        INTEGER DEFAULT 0,
  scraped_at   TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_posts_discussion ON posts(discussion_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_replies_post ON replies(post_id, id);
"""

FTS_SCHEMA = """
DROP TABLE IF EXISTS posts_fts;
DROP TABLE IF EXISTS replies_fts;
CREATE VIRTUAL TABLE posts_fts USING fts5(
  subject, body, tokenize="unicode61 remove_diacritics 2"
);
CREATE VIRTUAL TABLE replies_fts USING fts5(
  body, tokenize="unicode61 remove_diacritics 2"
);
"""


# --------------------------------------------------------------------------- http

def http_post(path: str, data: dict, *, retries: int = 4, timeout: int = 30) -> str:
    body = urllib.parse.urlencode(data).encode()
    req = urllib.request.Request(
        SITE + path,
        data=body,
        headers={
            "User-Agent": UA,
            "X-Requested-With": "XMLHttpRequest",
            "Content-Type": "application/x-www-form-urlencoded",
            "Referer": SITE + "/community.php",
        },
    )
    last: Exception | None = None
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            if 400 <= exc.code < 500 and exc.code != 429:
                raise RuntimeError(f"POST {path} {data} -> HTTP {exc.code}") from exc
            last = exc
        except (urllib.error.URLError, http.client.HTTPException, OSError, TimeoutError) as exc:
            last = exc
        time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"POST {path} {data} failed: {last}")


def post_json(path: str, data: dict) -> object:
    """POST and decode. An empty body means the page is past the end of the list."""
    for attempt in range(3):
        raw = http_post(path, data).strip()
        if not raw:
            return None
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            if attempt == 2:
                raise
            time.sleep(1.5 * (attempt + 1))
    return None


# ----------------------------------------------------------------------- parsing

AUTHOR_RE = re.compile(r"<h5[^>]*>(.*?)</h5>", re.S)
PROFILE_RE = re.compile(r"openProfile\('([^']+)'\)")
TIME_RE = re.compile(r'<p class="card-subtext notranslate">([^<]*)')
TAG_RE = re.compile(r'<span class="post_tag ([^"]*)">([^<]*)</span>')
LIST_TITLE_RE = re.compile(r'<div class="card-title">(.*?)<p class="card-subtext', re.S)
COMMENTS_RE = re.compile(r'<div class="card-comments-text">(\d+)</div>')
QL_EDITOR_MARKER = '<div class="card-content ql-editor">'

AGE_UNITS = {
    "s": 1, "sec": 1, "secs": 1, "second": 1, "seconds": 1,
    "m": 60, "min": 60, "mins": 60, "minute": 60, "minutes": 60,
    "h": 3600, "hr": 3600, "hour": 3600, "hours": 3600,
    "d": 86400, "day": 86400, "days": 86400,
    "w": 604800, "week": 604800, "weeks": 604800,
    "mo": 2592000, "month": 2592000, "months": 2592000,
    "y": 31536000, "yr": 31536000, "year": 31536000, "years": 31536000,
}
AGE_RE = re.compile(r"^(\d+)\s*([a-z]+)$")


def text_of(fragment: str) -> str:
    return html_mod.unescape(re.sub(r"<[^>]+>", "", fragment)).strip()


def parse_age(time_ago: str | None) -> int | None:
    """Turn the site's relative stamps ('15h', '37w', '4y') into seconds."""
    if not time_ago:
        return None
    text = time_ago.strip().lower()
    if "now" in text or "moment" in text:
        return 0
    m = AGE_RE.match(text)
    if not m:
        return None
    unit = AGE_UNITS.get(m.group(2))
    return None if unit is None else int(m.group(1)) * unit


def extract_balanced_div(source: str, marker: str) -> str | None:
    """Return the contents of the div opened by `marker`, respecting nesting."""
    start = source.find(marker)
    if start < 0:
        return None
    depth = 0
    i = start
    while i < len(source):
        if source.startswith("<div", i):
            depth += 1
            i += 4
        elif source.startswith("</div>", i):
            depth -= 1
            if depth == 0:
                return source[start + len(marker) : i]
            i += 6
        else:
            i += 1
    return None


def parse_card(card_html: str) -> dict:
    """Pull author / relative time / status tag out of a post or reply card."""
    out: dict = {}
    m = AUTHOR_RE.search(card_html)
    out["author_name"] = text_of(m.group(1)) if m else None
    m = PROFILE_RE.search(card_html)
    out["author_id"] = m.group(1) if m else None
    m = TIME_RE.search(card_html)
    out["time_ago"] = text_of(m.group(1)) if m else None
    m = TAG_RE.search(card_html)
    out["status"] = text_of(m.group(2)) if m else None
    out["status_kind"] = m.group(1) if m else None
    return out


class TextExtractor(HTMLParser):
    """Convert Quill HTML to plain text, keeping block/paragraph breaks."""

    BLOCK = {
        "p", "div", "br", "li", "ul", "ol", "blockquote", "pre", "tr",
        "h1", "h2", "h3", "h4", "h5", "h6", "table",
    }
    SKIP = {"script", "style", "head"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.skip_depth = 0

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self.skip_depth += 1
        elif tag in self.BLOCK:
            self.parts.append("\n")
        elif tag == "td":
            self.parts.append("\t")

    def handle_endtag(self, tag):
        if tag in self.SKIP and self.skip_depth:
            self.skip_depth -= 1
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_startendtag(self, tag, attrs):
        if tag in self.BLOCK:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.skip_depth:
            self.parts.append(data)


def html_to_text(source: str | None) -> str | None:
    if source is None:
        return None
    p = TextExtractor()
    p.feed(source)
    text = "".join(p.parts).replace("\xa0", " ")
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


# ------------------------------------------------------------------------ crawl

class Scraper:
    def __init__(self, conn: sqlite3.Connection, workers: int, delay: float):
        self.conn = conn
        self.workers = max(1, workers)
        self.delay = delay
        self.now = datetime.now(timezone.utc).replace(microsecond=0)
        self.lock = threading.Lock()
        self.ages: dict[str, int] = {}

    # -- helpers ----------------------------------------------------------

    def age_fields(self, time_ago: str | None) -> tuple[int | None, str | None]:
        seconds = parse_age(time_ago)
        if time_ago:
            with self.lock:
                self.ages[time_ago] = seconds
        if seconds is None:
            return None, None
        stamp = (self.now - timedelta(seconds=seconds)).isoformat(timespec="seconds")
        return seconds, stamp

    def worker_post(self, path: str, data: dict) -> object:
        if self.delay:
            time.sleep(self.delay)
        return post_json(path, data)

    # -- stage 1: listings -------------------------------------------------

    def crawl_listing(self, discussion: int) -> int:
        start = 0
        found = 0
        scraped_at = self.now.isoformat(timespec="seconds")
        while True:
            payload = self.worker_post("/scripts/fetch_posts.php", {
                "limit": LIST_BATCH, "start": start, "discussion": discussion,
            })
            if payload is None:
                if start == 0:
                    raise RuntimeError(f"empty listing response for discussion {discussion}")
                return found
            if not isinstance(payload, dict):
                raise RuntimeError(f"unexpected listing payload for discussion {discussion}")
            if not payload.get("access", True):
                print(f"  discussion {discussion} is private, skipping", flush=True)
                return 0
            items = payload.get("posts") or []
            for item in items:
                card = item.get("html") or ""
                m = LIST_TITLE_RE.search(card)
                subject = text_of(m.group(1)) if m else None
                m = COMMENTS_RE.search(card)
                reply_count = int(m.group(1)) if m else 0
                info = parse_card(card)
                age, posted_at = self.age_fields(info["time_ago"])
                self.conn.execute(
                    """
                    INSERT INTO posts (id, discussion_id, subject, author_id, time_ago,
                                       age_seconds, posted_at, status, status_kind,
                                       reply_count, scraped_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                      discussion_id  = excluded.discussion_id,
                      reply_count    = excluded.reply_count,
                      scraped_at     = excluded.scraped_at,
                      status         = COALESCE(excluded.status, posts.status),
                      status_kind    = COALESCE(excluded.status_kind, posts.status_kind),
                      -- keep whatever the detail page told us, it is more precise
                      subject     = CASE WHEN posts.detail_fetched = 0 THEN excluded.subject     ELSE posts.subject     END,
                      time_ago    = CASE WHEN posts.detail_fetched = 0 THEN excluded.time_ago    ELSE posts.time_ago    END,
                      age_seconds = CASE WHEN posts.detail_fetched = 0 THEN excluded.age_seconds ELSE posts.age_seconds END,
                      posted_at   = CASE WHEN posts.detail_fetched = 0 THEN excluded.posted_at   ELSE posts.posted_at   END,
                      -- a changed reply count means replies are missing
                      replies_fetched = CASE WHEN excluded.reply_count <> posts.reply_count
                                             THEN 0 ELSE posts.replies_fetched END
                    """,
                    (int(item["id"]), discussion, subject, info["author_id"],
                     info["time_ago"], age, posted_at, info["status"],
                     info["status_kind"], reply_count, scraped_at),
                )
            self.conn.commit()
            found += len(items)
            print(f"  discussion {discussion}: listed {found}", flush=True)
            start += len(items)
            if not items or len(items) < LIST_BATCH:
                return found

    # -- stage 2: post bodies ---------------------------------------------

    def fetch_post_detail(self, post_id: int) -> dict:
        payload = self.worker_post("/scripts/fetch_post.php", {"post": post_id})
        if not isinstance(payload, dict):
            raise RuntimeError(f"unexpected post payload for {post_id}")
        card = payload.get("html") or ""
        info = parse_card(card) if card else {}
        content = payload.get("content") or extract_balanced_div(card, QL_EDITOR_MARKER)
        age, posted_at = self.age_fields(info.get("time_ago"))
        return {
            "subject": payload.get("subject") or None,
            "content_html": content,
            "content_text": html_to_text(content),
            "author_name": info.get("author_name"),
            "author_id": info.get("author_id"),
            "time_ago": info.get("time_ago"),
            "age_seconds": age,
            "posted_at": posted_at,
            "loves": int(payload.get("loves") or 0),
        }

    def store_detail(self, post_id: int, d: dict) -> None:
        self.conn.execute(
            """
            UPDATE posts SET
              subject       = COALESCE(?, subject),
              content_html  = ?,
              content_text  = ?,
              author_name   = COALESCE(?, author_name),
              author_id     = COALESCE(?, author_id),
              time_ago      = COALESCE(?, time_ago),
              age_seconds   = COALESCE(?, age_seconds),
              posted_at     = COALESCE(?, posted_at),
              loves         = ?,
              detail_fetched = 1
            WHERE id = ?
            """,
            (d.get("subject"), d.get("content_html"), d.get("content_text"),
             d.get("author_name"), d.get("author_id"), d.get("time_ago"),
             d.get("age_seconds"), d.get("posted_at"), d.get("loves", 0), post_id),
        )

    # -- stage 3: replies --------------------------------------------------

    def fetch_replies(self, post_id: int) -> list[dict]:
        out: list[dict] = []
        start = 0
        while True:
            payload = self.worker_post("/scripts/fetch_replies.php", {
                "limit": REPLY_BATCH, "start": start, "post": post_id,
            })
            if not payload:
                return out
            if not isinstance(payload, list):
                payload = [payload]
            for item in payload:
                card = item.get("html") or ""
                info = parse_card(card) if card else {}
                content = item.get("content") or extract_balanced_div(card, QL_EDITOR_MARKER)
                age, posted_at = self.age_fields(info.get("time_ago"))
                out.append({
                    "id": int(item["id"]),
                    "content_html": content,
                    "content_text": html_to_text(content),
                    "author_name": info.get("author_name"),
                    "author_id": info.get("author_id"),
                    "time_ago": info.get("time_ago"),
                    "age_seconds": age,
                    "posted_at": posted_at,
                    "loves": int(item.get("loves") or 0),
                })
            start += len(payload)
            if len(payload) < REPLY_BATCH:
                return out

    def store_replies(self, post_id: int, replies: list[dict]) -> None:
        scraped_at = self.now.isoformat(timespec="seconds")
        self.conn.execute("DELETE FROM replies WHERE post_id = ?", (post_id,))
        self.conn.executemany(
            """
            INSERT OR REPLACE INTO replies (id, post_id, content_html, content_text,
              author_name, author_id, time_ago, age_seconds, posted_at, loves, scraped_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [(r["id"], post_id, r["content_html"], r["content_text"], r["author_name"],
              r["author_id"], r["time_ago"], r["age_seconds"], r["posted_at"],
              r["loves"], scraped_at) for r in replies],
        )
        self.conn.execute("UPDATE posts SET replies_fetched = 1 WHERE id = ?", (post_id,))

    # -- drivers -----------------------------------------------------------

    def run_pool(self, jobs: list[int], fetch, store, label: str,
                 chunk: int = 2000, commit_every: int = 250) -> None:
        total = len(jobs)
        if not total:
            print(f"{label}: nothing to do", flush=True)
            return
        done = 0
        failed = 0
        started = time.time()
        for offset in range(0, total, chunk):
            batch = jobs[offset : offset + chunk]
            with ThreadPoolExecutor(max_workers=self.workers) as pool:
                futures = {pool.submit(fetch, job): job for job in batch}
                for future in as_completed(futures):
                    job = futures[future]
                    try:
                        store(job, future.result())
                    except Exception as exc:  # keep going, the job stays pending
                        failed += 1
                        print(f"  ! {label} {job}: {exc}", flush=True)
                    done += 1
                    if done % commit_every == 0:
                        self.conn.commit()
            self.conn.commit()
            rate = done / max(time.time() - started, 1e-6)
            print(f"{label}: {done}/{total} ({rate:.1f}/s, {failed} failed)", flush=True)

    def run(self, discussions: list[int], max_posts: int | None, refresh: bool = False) -> None:
        if refresh:
            self.conn.execute("UPDATE posts SET detail_fetched = 0, replies_fetched = 0")
        for disc in discussions:
            self.conn.execute(
                """INSERT INTO discussions (id, community, name, description) VALUES (?, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET community = excluded.community,
                     name = excluded.name, description = excluded.description""",
                (disc, *DISCUSSIONS[disc]),
            )
            self.conn.commit()
            try:
                self.crawl_listing(disc)
            except Exception as exc:
                self.conn.rollback()
                print(f"  ! listing discussion {disc} failed: {exc}", flush=True)
        self.conn.commit()

        sql = "SELECT id FROM posts WHERE detail_fetched = 0 ORDER BY id DESC"
        params: list = []
        if max_posts:
            sql += " LIMIT ?"
            params = [max_posts]
        pending = [r[0] for r in self.conn.execute(sql, params).fetchall()]

        self.run_pool(pending, self.fetch_post_detail, self.store_detail, "posts")

        rows = self.conn.execute(
            "SELECT id, reply_count FROM posts WHERE replies_fetched = 0"
        ).fetchall()
        todo, empty = [], []
        for post_id, reply_count in rows:
            (todo if (reply_count or 0) > 0 else empty).append(post_id)
        if empty:
            # reply count dropped to zero: drop any replies we still have
            self.conn.executemany("DELETE FROM replies WHERE post_id = ?", [(i,) for i in empty])
            self.conn.executemany(
                "UPDATE posts SET replies_fetched = 1 WHERE id = ?", [(i,) for i in empty]
            )
            self.conn.commit()
        self.run_pool(todo, self.fetch_replies, self.store_replies, "replies")
        left = self.conn.execute(
            "SELECT COUNT(*) FROM posts WHERE replies_fetched = 0"
        ).fetchone()[0]
        if left:
            print(f"{left} post(s) still missing replies, re-run to retry", flush=True)

        stamps = ", ".join(
            f"{k or '(none)'}={v if v is not None else 'unparsed'}"
            for k, v in sorted(self.ages.items(), key=lambda kv: kv[1] if kv[1] is not None else -1)
        )
        print(f"relative time stamps seen: {stamps[:1500]}", flush=True)


def rebuild_index(conn: sqlite3.Connection) -> None:
    conn.executescript(FTS_SCHEMA)
    conn.execute("INSERT INTO posts_fts(rowid, subject, body) "
                 "SELECT id, COALESCE(subject, ''), COALESCE(content_text, '') FROM posts")
    conn.execute("INSERT INTO replies_fts(rowid, body) "
                 "SELECT id, COALESCE(content_text, '') FROM replies")
    conn.execute("INSERT INTO posts_fts(posts_fts) VALUES ('optimize')")
    conn.execute("INSERT INTO replies_fts(replies_fts) VALUES ('optimize')")
    conn.commit()


def connect(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.executescript("PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL;" + SCHEMA)
    add_missing_columns(conn, "posts", {"status": "TEXT", "status_kind": "TEXT"})
    conn.commit()
    return conn


def add_missing_columns(conn: sqlite3.Connection, table: str, columns: dict[str, str]) -> None:
    """Keep databases from earlier runs usable after a schema change."""
    have = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
    for name, decl in columns.items():
        if name not in have:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", default="community.db", type=Path)
    ap.add_argument("--workers", default=4, type=int, help="parallel requests (default 4)")
    ap.add_argument("--delay", default=0.0, type=float, help="seconds to sleep before each request")
    ap.add_argument("--discussions", default="all", help="comma separated ids, or 'all'")
    ap.add_argument("--max-posts", type=int, help="only fetch bodies for this many posts (testing)")
    ap.add_argument("--no-index", action="store_true", help="skip rebuilding the full text index")
    ap.add_argument("--refresh", action="store_true",
                    help="re-fetch every post body and reply set, not just the missing ones")
    args = ap.parse_args()

    if args.discussions == "all":
        discussions = sorted(DISCUSSIONS)
    else:
        discussions = [int(x) for x in args.discussions.split(",") if x.strip()]
        unknown = [d for d in discussions if d not in DISCUSSIONS]
        if unknown:
            print(f"unknown discussion ids: {unknown}", file=sys.stderr)
            return 2

    conn = connect(args.db)
    started = time.time()
    scraper = Scraper(conn, args.workers, args.delay)
    try:
        scraper.run(discussions, args.max_posts, args.refresh)
        if not args.no_index:
            print("building full text index...", flush=True)
            rebuild_index(conn)
    finally:
        conn.close()

    print(f"done in {time.time() - started:.0f}s -> {args.db}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
