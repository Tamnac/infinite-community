#!/usr/bin/env python3
"""Scrape the community brush catalog (infinitestudio.art) into SQLite.

The app's Community brush browser reads three endpoints on the site:

    users/listBrushes.php             GET  the whole catalog in one JSON response
    users/<loc>                       GET  the brush file (.prbr)
    users/fetch_brush.php?loc=<loc>   GET  the 512x128 preview PNG

`loc` is the relative path in each catalog row. A .prbr is a stored zip holding
properties.json, preview, head and texture. The response is closed once
properties.json and preview are in hand, which skips the head and texture bitmaps
(~96% of the file). properties.json is stored as text and the preview PNG is
converted once to AVIF with avifenc (libavif) and stored in the database, so
nothing is downloaded again per visit and the site never hotlinks the source server.

Catalog gaps are kept as rows: status = 'missing' for the three entries whose file
is gone (the direct path answers 404; download_brush.php wraps the same thing as an
HTTP 200 "Error: File not found."), preview_status = 'none' for the 48 oldest
brushes, whose files contain no preview entry. Like scrape.py, finished rows are
skipped, so a re-run fetches only new brushes.

The brush author is the forum user: the first seven path segments of `loc` are that
user's hex id and the eighth is their numeric id, together the `author_id` scrape.py
stores ('5a165085054c48.33243655'). export.py joins it against posts for names.
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import shutil
import sqlite3
import struct
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
import zlib
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

SITE = "https://www.infinitestudio.art"
UA = "Mozilla/5.0 (X11; Linux x86_64) community-archiver/1.0"

READ_CHUNK = 16384
# the 48 oldest files have no preview entry, so the walk runs to the end of the file
MAX_BODY = 8 << 20
UPLOAD_RE = re.compile(r"^uploadedfile_(\d{9,10})\.prbr$", re.I)
AVIF_ARGS = ["-s", "8", "-q", "70", "-j", "2"]

SCHEMA = """
CREATE TABLE IF NOT EXISTS brushes (
  id             INTEGER PRIMARY KEY,
  name           TEXT NOT NULL,
  loc            TEXT NOT NULL,
  author_id      TEXT,
  filename       TEXT,
  uploaded_at    TEXT,
  bytes          INTEGER,
  status         TEXT,
  props          TEXT,
  preview        BLOB,
  preview_status TEXT,
  scraped_at     TEXT
);
"""


def ensure_columns(conn: sqlite3.Connection) -> None:
    """Add the preview columns to a database created before they existed."""
    columns = {row[1] for row in conn.execute("PRAGMA table_info(brushes)")}
    for name, decl in (("preview", "BLOB"), ("preview_status", "TEXT")):
        if name not in columns:
            conn.execute(f"ALTER TABLE brushes ADD COLUMN {name} {decl}")


# ------------------------------------------------------------------------ http

def http_get(path: str, *, retries: int = 4, timeout: int = 60) -> bytes:
    req = urllib.request.Request(SITE + path, headers={"User-Agent": UA})
    last: Exception | None = None
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            if 400 <= exc.code < 500 and exc.code != 429:
                raise RuntimeError(f"GET {path} -> HTTP {exc.code}") from exc
            last = exc
        except (urllib.error.URLError, http.client.HTTPException, OSError, TimeoutError) as exc:
            last = exc
        time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"GET {path} failed: {last}")


# ------------------------------------------------------------------------- zip

def local_header(buf: bytes, off: int):
    """Parse one local file header, or None while it is still incomplete."""
    if len(buf) < off + 30 or buf[off : off + 4] != b"PK\x03\x04":
        return None
    _, _, _, method, _, _, _, csize, usize, name_len, extra_len = struct.unpack_from(
        "<IHHHHHIIIHH", buf, off
    )
    name_start = off + 30
    data_off = name_start + name_len + extra_len
    if len(buf) < data_off:
        return None
    name = buf[name_start : name_start + name_len].decode("utf-8", "replace")
    return name, method, csize, usize, data_off


def fetch_brush(loc: str) -> tuple[str, str | None, bytes | None, int]:
    """Stream users/<loc> and return (status, properties.json text, preview PNG, file size)."""
    req = urllib.request.Request(f"{SITE}/users/{loc}", headers={"User-Agent": UA})
    try:
        resp = urllib.request.urlopen(req, timeout=60)
    except urllib.error.HTTPError as exc:
        if exc.code in (403, 404, 410):
            return "missing", None, None, 0
        raise
    with resp:
        size = int(resp.headers.get("Content-Length") or 0)
        buf = b""
        props: str | None = None
        preview: bytes | None = None
        off = 0
        while True:
            chunk = resp.read(READ_CHUNK)
            buf += chunk
            while True:
                h = local_header(buf, off)
                if not h:
                    break
                name, method, csize, _, data_off = h
                if len(buf) < data_off + csize:
                    break
                data = buf[data_off : data_off + csize]
                if method == 8:
                    data = zlib.decompress(data, -15)
                if name == "properties.json" and props is None:
                    props = data.decode("utf-8", "replace")
                elif name == "preview" and preview is None:
                    preview = data
                off = data_off + csize
                if props is not None and preview is not None:
                    return "ok", props, preview, size
            if not chunk or len(buf) > MAX_BODY or (buf and buf[:2] != b"PK"):
                break
        if props is None:
            # "Error: File not found." arrives as HTTP 200 text, not a zip
            return "missing", None, None, size
        return "ok", props, preview, size


def encode_avif(png: bytes) -> bytes:
    """Convert a preview PNG to AVIF with avifenc (libavif)."""
    with tempfile.TemporaryDirectory() as tmp:
        src = os.path.join(tmp, "preview.png")
        dst = os.path.join(tmp, "preview.avif")
        with open(src, "wb") as fh:
            fh.write(png)
        subprocess.run(["avifenc", *AVIF_ARGS, src, dst], check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        with open(dst, "rb") as fh:
            return fh.read()


def scrape(db: Path, *, workers: int, delay: float, refresh: bool) -> int:
    conn = sqlite3.connect(db)
    conn.executescript(SCHEMA)
    ensure_columns(conn)
    if not shutil.which("avifenc"):
        raise SystemExit("avifenc not found - install libavif (Ubuntu: libavif-bin, scoop: libavif)")

    catalog = json.loads(http_get("/users/listBrushes.php"))["responseData"]["results"]
    rows = []
    for r in catalog:
        loc = r["url"]
        segs = loc.split("/")
        filename = segs[-1]
        m = UPLOAD_RE.match(filename)
        uploaded = (
            datetime.fromtimestamp(int(m.group(1)), timezone.utc).isoformat(timespec="seconds")
            if m else None
        )
        author = "".join(segs[:7]) + "." + segs[7]
        rows.append((int(r["id"]), r["name"], loc, author, filename, uploaded))
    conn.executemany(
        """INSERT INTO brushes (id, name, loc, author_id, filename, uploaded_at)
           VALUES (?, ?, ?, ?, ?, ?)
           ON CONFLICT(id) DO UPDATE SET
             name = excluded.name, loc = excluded.loc, author_id = excluded.author_id,
             filename = excluded.filename, uploaded_at = excluded.uploaded_at""",
        rows,
    )
    if refresh:
        conn.execute("UPDATE brushes SET status = NULL, props = NULL, bytes = NULL,"
                     " preview = NULL, preview_status = NULL")
    conn.commit()

    todo = conn.execute(
        "SELECT id, loc FROM brushes"
        " WHERE status IS NULL OR (status = 'ok' AND preview_status IS NULL)"
        " ORDER BY id DESC"
    ).fetchall()
    print(f"catalog: {len(rows)} brushes, {len(todo)} to fetch")
    if not todo:
        conn.close()
        return 0

    def task(brush_id: int, loc: str):
        time.sleep(delay)
        for attempt in range(3):
            try:
                status, props, png, size = fetch_brush(loc)
                break
            except (urllib.error.URLError, http.client.HTTPException, OSError, TimeoutError) as exc:
                if attempt == 2:
                    return brush_id, None, exc
                time.sleep(1.5 * (attempt + 1))
        else:
            return brush_id, None, None
        avif = None
        if png is not None:
            try:
                avif = encode_avif(png)
            except (OSError, subprocess.SubprocessError) as exc:
                return brush_id, None, exc
        return brush_id, (status, props, avif, size), None

    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    done = missing = failed = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(task, bid, loc) for bid, loc in todo]
        for fut in as_completed(futures):
            brush_id, result, exc = fut.result()
            if result is not None:
                status, props, avif, size = result
                preview_status = None if status == "missing" else ("ok" if avif else "none")
                conn.execute(
                    """UPDATE brushes SET status = ?, props = ?, bytes = ?, scraped_at = ?,
                              preview = ?, preview_status = ? WHERE id = ?""",
                    (status, props, size, now, avif, preview_status, brush_id),
                )
                missing += status == "missing"
            else:
                failed += 1
                print(f"  {brush_id}: {exc}")
            done += 1
            if done % 200 == 0:
                conn.commit()
                print(f"  {done}/{len(todo)}")
    conn.commit()
    conn.close()
    print(f"fetched {done - failed} (missing {missing}), failed {failed}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", default="community.db", type=Path)
    ap.add_argument("--workers", default=4, type=int, help="parallel requests (default 4)")
    ap.add_argument("--delay", default=0.0, type=float, help="seconds to sleep before each request")
    ap.add_argument("--refresh", action="store_true", help="refetch properties and previews even for stored rows")
    args = ap.parse_args()
    return scrape(args.db, workers=args.workers, delay=args.delay, refresh=args.refresh)


if __name__ == "__main__":
    raise SystemExit(main())
