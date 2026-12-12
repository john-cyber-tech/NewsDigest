"""Offline tests: no network, no API calls."""
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime

import feedparser
import pytest

from newsdigest import db, fetch, render
from newsdigest.config import Feed, Settings
from newsdigest.summarize import Summary, summarize_pending


def rss(items):
    """Build an RSS document from (title, link, date, description) tuples."""
    body = "".join(
        f"<item><title>{t}</title><link>{l}</link><pubDate>{format_datetime(d)}</pubDate>"
        f"<description><![CDATA[<p>{desc}</p><script>x()</script>]]></description></item>"
        for t, l, d, desc in items)
    return f'<?xml version="1.0"?><rss version="2.0"><channel><title>T</title>{body}</channel></rss>'


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Two fake feeds (one regulatory with an old item, one podcast) served without network access."""
    now = datetime.now(timezone.utc)
    feeds = {
        "https://reg.example/feed": rss([
            ("EBA consults on DORA RTS", "https://reg.example/a?utm_source=x", now, "Consultation closes 2027-03-01."),
            ("Old notice", "https://reg.example/old", now - timedelta(days=30), "old"),
        ]),
        "https://pod.example/feed": rss([("Ep 1: Ransomware", "https://pod.example/1", now, "Show notes about ransomware.")]),
    }
    monkeypatch.setattr(fetch, "fetch_feed", lambda f: feedparser.parse(feeds[f.url]))
    s = Settings(database=tmp_path / "t.db", output_dir=tmp_path / "out", min_relevance=4)
    fs = [Feed("Reg", "https://reg.example/feed", "advisory", "regulatory"),
          Feed("Pod", "https://pod.example/feed", "podcast", "cyber")]
    return s, fs


class FakeSummarizer:
    """Stands in for the Claude summariser: fixed output, no API calls."""

    def summarize(self, row):
        """Podcasts score 6 in Cyber; everything else scores 9 in Regulatory with a deadline."""
        pod = row["source_type"] == "podcast"
        return Summary(bullets=["b1", "b2"], tags=["dora"], relevance=9 if not pod else 6,
                       bucket="Cyber & Security" if pod else "Regulatory Action Required",
                       relevance_reason="r", jurisdiction="EU", action="" if pod else "Respond",
                       deadline="" if pod else "2027-03-01", listen_if="Listen if you run SOC" if pod else "")


def test_canonical_url_strips_tracking():
    """Tracking params, fragment, trailing slash and host case don't create duplicates."""
    assert db.canonical_url("https://X.com/a/?utm_source=1&b=2#frag") == "https://x.com/a?b=2"


def test_html_to_text_strips_script():
    """Scripts in feed HTML never reach the stored text."""
    assert "x()" not in fetch.html_to_text("<p>Hello</p><script>x()</script>")


def test_end_to_end_dedup_and_render(env):
    """Ingest twice (second run finds nothing new), summarise, render, deliver, mark read."""
    s, feeds = env
    conn = db.connect(s.database)
    r1 = fetch.ingest(feeds, s, conn, fetch_articles=False)
    assert sum(r.new for r in r1) == 2 and sum(r.skipped_old for r in r1) == 1
    # second run: everything already seen
    r2 = fetch.ingest(feeds, s, conn, fetch_articles=False)
    assert sum(r.new for r in r2) == 0

    ok, failed = summarize_pending(conn, s, summarizer=FakeSummarizer())
    assert (ok, failed) == (2, 0)
    rows = db.undelivered(conn)
    md, ht = render.write_outputs(rows, s.output_dir, datetime.now(), s.min_relevance, s.top_n)
    text = md.read_text()
    assert "## Regulatory Action Required" in text and "## Podcasts" in text
    assert "Listen if you run SOC" in text and "2027-03-01" in text
    assert "<script>x()" not in ht.read_text()
    db.mark_delivered(conn, [r["id"] for r in rows])
    assert db.undelivered(conn) == []
    assert db.mark_read(conn) == 2


def test_failures_are_recorded_and_retryable(env):
    """A failing summariser marks items failed without stopping; retry-failed re-queues them."""
    s, feeds = env
    conn = db.connect(s.database)
    fetch.ingest(feeds, s, conn, fetch_articles=False)

    class Boom:
        """Summariser that always fails."""

        def summarize(self, row):
            """Raise, to simulate an API or parsing failure."""
            raise RuntimeError("nope")
    ok, failed = summarize_pending(conn, s, summarizer=Boom())
    assert (ok, failed) == (0, 2)
    assert db.retry_failed(conn) == 2
