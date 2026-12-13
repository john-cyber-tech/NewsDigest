"""Ingestion: pull feeds, extract clean text, store new items.

For each enabled feed (in parallel):
1. Download and parse the feed with httpx + feedparser.
2. Skip entries already in the database (by canonical URL).
3. Store entries older than ``lookback_days`` as ``skipped`` so they are never reconsidered.
4. For ``article`` feeds, download the page and extract the main text with trafilatura; keep the feed's own text
   if that fails or is longer. Podcasts and advisories use the feed's show notes / description only.

No LLM calls happen here. Feed errors are reported per feed and never stop the run.
"""
from __future__ import annotations

import html
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from time import mktime

import feedparser
import httpx

from . import db
from .config import Feed, Settings

log = logging.getLogger(__name__)

# Some publishers block unknown clients; identify as a browser-compatible personal reader.
USER_AGENT = "Mozilla/5.0 (compatible; NewsDigest/0.1; personal RSS reader)"
TIMEOUT = httpx.Timeout(20.0, connect=10.0)


@dataclass
class FeedResult:
    """Outcome of ingesting one feed, used for logging and the run counts."""

    feed: Feed
    new: int = 0
    skipped_old: int = 0
    error: str | None = None


def _client() -> httpx.Client:
    """HTTP client for feeds and article pages (plain httpx; the Anthropic SDK uses its own httpx2 client)."""
    return httpx.Client(headers={"User-Agent": USER_AGENT}, timeout=TIMEOUT, follow_redirects=True)


def html_to_text(raw: str) -> str:
    """Convert feed HTML (summaries, show notes) to plain text.

    Uses trafilatura when it can find a text body; otherwise falls back to a regex strip that drops scripts and
    styles, keeps paragraph breaks and unescapes entities. Returns "" for empty input.
    """
    if not raw:
        return ""
    try:
        import trafilatura
        txt = trafilatura.extract(f"<html><body>{raw}</body></html>", include_links=False, favor_recall=True)
        if txt:
            return txt.strip()
    except Exception:  # noqa: BLE001 - fall back to regex strip
        pass
    txt = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", raw, flags=re.S | re.I)
    txt = re.sub(r"<br\s*/?>|</p>|</li>", "\n", txt, flags=re.I)
    txt = re.sub(r"<[^>]+>", " ", txt)
    txt = html.unescape(txt)
    return re.sub(r"[ \t]+", " ", re.sub(r"\n\s*\n+", "\n\n", txt)).strip()


def extract_article(client: httpx.Client, url: str) -> str:
    """Download the article page and strip nav/ads with trafilatura. Raises on HTTP errors."""
    import trafilatura
    r = client.get(url)
    r.raise_for_status()
    text = trafilatura.extract(r.text, url=url, include_comments=False, include_tables=True, favor_precision=True)
    return (text or "").strip()


def entry_published(entry) -> datetime | None:
    """Best available publish date of a feed entry, in UTC, or None if the feed gives none."""
    for key in ("published_parsed", "updated_parsed", "created_parsed"):
        t = entry.get(key)
        if t:
            return datetime.fromtimestamp(mktime(t), tz=timezone.utc)
    return None


def entry_body(entry) -> str:
    """Plain text of an entry: full ``content`` if the feed provides it, otherwise summary/description."""
    parts = []
    for c in entry.get("content", []) or []:
        parts.append(c.get("value", ""))
    if not parts:
        parts.append(entry.get("summary", "") or entry.get("description", ""))
    return html_to_text("\n".join(parts))


def fetch_feed(feed: Feed) -> feedparser.FeedParserDict:
    """Download and parse one feed. Raises if the URL fails or returns something that isn't a feed."""
    with _client() as c:
        r = c.get(feed.url)
        r.raise_for_status()
        parsed = feedparser.parse(r.content)
    if parsed.bozo and not parsed.entries:
        raise ValueError(f"not a feed: {parsed.get('bozo_exception')}")
    return parsed


def _collect(feed: Feed, settings: Settings, conn, fetch_articles: bool) -> FeedResult:
    """Ingest one feed into the database. Runs inside a worker thread with its own connection."""
    res = FeedResult(feed)
    try:
        parsed = fetch_feed(feed)
    except Exception as e:  # noqa: BLE001
        res.error = f"{type(e).__name__}: {e}"
        return res

    cutoff = datetime.now(timezone.utc) - timedelta(days=settings.lookback_days)
    entries = parsed.entries[: settings.max_items_per_feed]
    with _client() as client:
        for e in entries:
            link = e.get("link") or e.get("id")
            if not link or db.seen(conn, link):
                continue
            published = entry_published(e)
            if published and published < cutoff:
                # Remember it so we never reconsider it, but don't summarise.
                db.insert_item(conn, url=link, title=e.get("title", "(untitled)"), feed=feed,
                               published_at=published.isoformat(), content=None, status="skipped")
                res.skipped_old += 1
                continue
            body = entry_body(e)
            if feed.source_type == "article" and fetch_articles:
                try:
                    full = extract_article(client, link)
                    if len(full) > len(body):
                        body = full
                except Exception as ex:  # noqa: BLE001 - keep the feed summary
                    log.info("article fetch failed for %s: %s", link, ex)
            iid = db.insert_item(
                conn, url=link, title=html.unescape(e.get("title", "(untitled)")).strip(), feed=feed,
                published_at=(published or datetime.now(timezone.utc)).isoformat(), content=body,
            )
            if iid:
                res.new += 1
    return res


def ingest(feeds: list[Feed], settings: Settings, conn, fetch_articles: bool = True, workers: int = 6) -> list[FeedResult]:
    """Ingest all feeds in parallel and return one :class:`FeedResult` per feed.

    ``conn`` is accepted for interface symmetry with the other stages but each worker opens its own connection,
    because sqlite3 connections must not be shared across threads.
    """
    # Network in parallel; SQLite writes are serialised by giving each worker its own connection.
    def run(feed: Feed) -> FeedResult:
        """Worker: ingest one feed with a private connection, always closed afterwards."""
        c = db.connect(settings.database)
        try:
            return _collect(feed, settings, c, fetch_articles)
        finally:
            c.close()

    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(run, feeds))


def verify(feeds: list[Feed]) -> list[dict]:
    """Check each feed URL resolves and parses; report item count and newest item date.

    A feed whose newest item is over 45 days old is flagged STALE: it parses but has probably moved or stopped.
    """
    def check(f: Feed) -> dict:
        """Worker: one row of the verify report; any failure becomes ok=False with the error as the note."""
        try:
            p = fetch_feed(f)
            dates = [d for d in (entry_published(e) for e in p.entries) if d]
            newest = max(dates).date().isoformat() if dates else "?"
            stale = dates and (datetime.now(timezone.utc) - max(dates)).days > 45
            return {"name": f.name, "url": f.url, "ok": True, "items": len(p.entries),
                    "newest": newest, "note": "STALE (>45 days)" if stale else ""}
        except Exception as e:  # noqa: BLE001
            return {"name": f.name, "url": f.url, "ok": False, "items": 0, "newest": "", "note": f"{type(e).__name__}: {e}"[:160]}
    with ThreadPoolExecutor(max_workers=8) as pool:
        return list(pool.map(check, feeds))
