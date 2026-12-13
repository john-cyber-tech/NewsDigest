"""SQLite storage: dedup by canonical URL, summaries, delivery and read state.

Item lifecycle (``items.status``):

    new ──summarize──► summarized ──render/approve──► delivered_at set ──mark-read──► read_at set
     │                     ▲
     └──error──► failed ───┘ (retry-failed re-queues as new)
    skipped: older than lookback_days on first sight; stored only so it is never reconsidered.

Every write commits immediately. The database runs in WAL mode so the fetch workers (one connection each)
and the main thread can write without blocking each other for long.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
    id             TEXT PRIMARY KEY,           -- sha1 of canonical url
    url            TEXT NOT NULL,
    canonical_url  TEXT NOT NULL UNIQUE,
    title          TEXT NOT NULL,
    feed_name      TEXT NOT NULL,
    source_type    TEXT NOT NULL CHECK (source_type IN ('article','podcast','advisory')),
    category       TEXT,
    jurisdiction   TEXT,
    published_at   TEXT,
    fetched_at     TEXT NOT NULL,
    content        TEXT,                       -- extracted plain text / show notes
    status         TEXT NOT NULL DEFAULT 'new' -- new | summarized | failed | skipped
                   CHECK (status IN ('new','summarized','failed','skipped')),
    error          TEXT,
    summary_json   TEXT,                       -- validated model output
    relevance      INTEGER,
    bucket         TEXT,
    summarized_at  TEXT,
    delivered_at   TEXT,                       -- first included in a briefing
    read_at        TEXT
);
CREATE INDEX IF NOT EXISTS idx_items_status ON items(status);
CREATE INDEX IF NOT EXISTS idx_items_delivered ON items(delivered_at);

CREATE TABLE IF NOT EXISTS runs (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at   TEXT NOT NULL,
    finished_at  TEXT,
    trigger      TEXT,                         -- manual | schedule | ..., plus " focus=<topics>" for focused runs
    new_items    INTEGER DEFAULT 0,
    summarized   INTEGER DEFAULT 0,
    failed       INTEGER DEFAULT 0,
    output_md    TEXT,
    output_html  TEXT
    -- format (digest | linkedin) and approved (0/1, NULL when no agentic stage ran) are added by connect()
);
"""

# Query parameters that only track clicks; removed so the same article from two links dedups to one row.
TRACKING_PARAMS = {"fbclid", "gclid", "mc_cid", "mc_eid", "ref", "cmpid", "ncid"}


def now() -> str:
    """Current UTC time as an ISO-8601 string (second precision); used for every timestamp column."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def canonical_url(url: str) -> str:
    """Normalise a URL for dedup: lowercase scheme/host, no trailing slash or fragment, no tracking params, sorted query."""
    parts = urlsplit(url.strip())
    query = [
        (k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if not k.lower().startswith("utm_") and k.lower() not in TRACKING_PARAMS
    ]
    path = parts.path.rstrip("/") or "/"
    return urlunsplit((parts.scheme.lower() or "https", parts.netloc.lower(), path, urlencode(sorted(query)), ""))


def item_id(canonical: str) -> str:
    """Stable short id for an item: first 16 hex chars of the SHA-1 of its canonical URL."""
    return hashlib.sha1(canonical.encode()).hexdigest()[:16]


def connect(path: Path) -> sqlite3.Connection:
    """Open (creating if needed) the database, apply the schema and any column migrations, and return it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA)
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(runs)")}
    for col, typ in (("format", "TEXT"), ("approved", "INTEGER")):
        if col not in cols:  # databases created before the agentic stage
            conn.execute(f"ALTER TABLE runs ADD COLUMN {col} {typ}")
    conn.commit()
    return conn


def seen(conn: sqlite3.Connection, url: str) -> bool:
    """True if an item with this URL (after canonicalisation) is already stored, whatever its status."""
    return conn.execute("SELECT 1 FROM items WHERE canonical_url = ?", (canonical_url(url),)).fetchone() is not None


def insert_item(conn, *, url, title, feed, published_at, content, status="new") -> str | None:
    """Store a new item. Returns its id, or None if the canonical URL already existed (INSERT OR IGNORE)."""
    canon = canonical_url(url)
    iid = item_id(canon)
    cur = conn.execute(
        """INSERT OR IGNORE INTO items
           (id, url, canonical_url, title, feed_name, source_type, category, jurisdiction,
            published_at, fetched_at, content, status)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
        (iid, url, canon, title, feed.name, feed.source_type, feed.category, feed.jurisdiction,
         published_at, now(), content, status),
    )
    conn.commit()
    return iid if cur.rowcount else None


def pending(conn, limit: int | None = None) -> list[sqlite3.Row]:
    """Items waiting for a summary, newest first, optionally capped (``run --limit``)."""
    sql = "SELECT * FROM items WHERE status = 'new' ORDER BY published_at DESC"
    if limit:
        sql += f" LIMIT {int(limit)}"
    return conn.execute(sql).fetchall()


def save_summary(conn, iid: str, summary: dict) -> None:
    """Store a validated summary; relevance and bucket are copied to columns for sorting and filtering."""
    conn.execute(
        """UPDATE items SET status='summarized', summary_json=?, relevance=?, bucket=?,
           summarized_at=?, error=NULL WHERE id=?""",
        (json.dumps(summary), summary.get("relevance"), summary.get("bucket"), now(), iid),
    )
    conn.commit()


def mark_failed(conn, iid: str, error: str) -> None:
    """Record a per-item failure. The run carries on; ``retry-failed`` re-queues these later."""
    conn.execute("UPDATE items SET status='failed', error=? WHERE id=?", (error[:2000], iid))
    conn.commit()


def undelivered(conn) -> list[sqlite3.Row]:
    """Summarised items not yet in a published briefing: the input to the agentic stage and the renderer."""
    return conn.execute(
        "SELECT * FROM items WHERE status='summarized' AND delivered_at IS NULL "
        "ORDER BY relevance DESC, published_at DESC"
    ).fetchall()


def mark_delivered(conn, ids: list[str]) -> None:
    """Mark items as published. Called only after an approved digest (never for LinkedIn drafts)."""
    ts = now()
    conn.executemany("UPDATE items SET delivered_at=? WHERE id=?", [(ts, i) for i in ids])
    conn.commit()


def mark_read(conn, ids: list[str] | None = None) -> int:
    """Mark the given items read, or every delivered item when ``ids`` is None. Returns rows changed."""
    ts = now()
    if ids is None:
        cur = conn.execute("UPDATE items SET read_at=? WHERE read_at IS NULL AND delivered_at IS NOT NULL", (ts,))
    else:
        cur = conn.executemany("UPDATE items SET read_at=? WHERE id=? AND read_at IS NULL", [(ts, i) for i in ids])
    conn.commit()
    return cur.rowcount


def retry_failed(conn) -> int:
    """Put every failed item back in the queue. Returns how many were re-queued."""
    cur = conn.execute("UPDATE items SET status='new', error=NULL WHERE status='failed'")
    conn.commit()
    return cur.rowcount


def start_run(conn, trigger: str) -> int:
    """Open a ``runs`` row (trigger is e.g. manual or schedule) and return its id."""
    cur = conn.execute("INSERT INTO runs (started_at, trigger) VALUES (?,?)", (now(), trigger))
    conn.commit()
    return cur.lastrowid


def finish_run(conn, run_id: int, **fields) -> None:
    """Close a run, setting finished_at plus any given columns (counts, format, approved, output paths).

    Column names come from our own code, never from user input, so building the SET clause is safe.
    """
    fields["finished_at"] = now()
    cols = ", ".join(f"{k}=?" for k in fields)
    conn.execute(f"UPDATE runs SET {cols} WHERE id=?", (*fields.values(), run_id))
    conn.commit()
