"""Command line entry point. `python -m newsdigest run` builds a briefing on demand.

Exit codes:
    0  success (or nothing to do)
    1  `verify` found at least one broken feed
    2  invalid option combination
    3  agentic stage failed or the verifier rejected the draft; nothing was published
"""
from __future__ import annotations

import argparse
import logging
import os
import sys
import webbrowser
from datetime import datetime
from pathlib import Path
from xml.sax.saxutils import quoteattr

from . import db, fetch, render
from .config import ROOT, load_env, load_feeds, load_settings

log = logging.getLogger("newsdigest")


def _common(args):
    """Load settings and feeds, applying the --only filter (matches feed name, category or source_type)."""
    settings = load_settings(Path(args.config) if args.config else None)
    feeds = load_feeds(Path(args.feeds) if args.feeds else None)
    if args.only:
        wanted = [w.lower() for w in args.only]
        feeds = [f for f in feeds if any(w in f.name.lower() or w == f.category or w == f.source_type for w in wanted)]
    return settings, feeds


def _produce(fmt, rows, conn, settings, when):
    """Researcher -> controller -> verifier. Returns (exit_code, (md_or_txt, html) | None, outcome | None)."""
    # Imported here so commands that never call the API (verify, stats, ...) start fast and work without the SDK.
    import anthropic
    from . import agents, linkedin
    try:
        o = agents.produce(fmt, rows, conn, settings, when)
    except anthropic.AuthenticationError:
        raise
    except (agents.AgentError, anthropic.APIError) as e:
        log.error("agentic stage failed, nothing published: %s", e)
        return 3, None, None
    if o is None:
        if fmt == "linkedin":
            print("Nothing relevant enough for a LinkedIn post.")
            return 0, None, None
        # Nothing above min_relevance: no written brief, so nothing to verify; render the cards as before.
        return 0, render.write_outputs(rows, settings.output_dir, when, settings.min_relevance, settings.top_n), None
    report = agents.write_report(o, settings.output_dir, when)
    if not o.approved:
        rej = settings.output_dir / "rejected" / f"{fmt}-{when:%Y-%m-%d-%H%M}.txt"
        rej.parent.mkdir(parents=True, exist_ok=True)
        rej.write_text(agents.draft_text(fmt, o.draft) + "\n")
        bad = len(agents.failed_claims(o.final_check))
        print(f"NOT APPROVED: the verifier still found {bad} unsupported claim(s) after {o.rounds} draft(s). "
              f"Nothing was published.\n  rejected draft: {rej}\n  report:         {report}")
        return 3, None, o
    checked = len(o.final_check.claims)
    if fmt == "linkedin":
        paths = linkedin.write_outputs(o.draft, o.entries, settings.output_dir, when, checked)
    else:
        paths = render.write_outputs(rows, settings.output_dir, when, settings.min_relevance, settings.top_n,
                                     brief=o.draft, checked=checked)
    print(f"Approved: {checked} claim(s) checked, all supported ({o.rounds} draft(s)). Report: {report}")
    return 0, paths, o


def cmd_run(args) -> int:
    """`run`: fetch -> summarise -> research/write/verify -> publish. The main on-demand and scheduled command."""
    if args.format == "linkedin" and args.no_llm:
        log.error("--format linkedin needs the API; drop --no-llm")
        return 2
    settings, feeds = _common(args)
    conn = db.connect(settings.database)
    run_id = db.start_run(conn, args.trigger)
    # Stage 1: ingestion (no API calls).
    log.info("Fetching %d feeds", len(feeds))
    results = fetch.ingest(feeds, settings, conn, fetch_articles=not args.no_article_fetch)
    new = sum(r.new for r in results)
    for r in results:
        if r.error:
            log.warning("feed failed: %s: %s", r.feed.name, r.error)
    log.info("%d new items", new)

    # Stage 2: per-item summaries.
    ok = failed = 0
    if args.no_llm:
        log.info("--no-llm: skipping summarisation; new items stay queued for the next run")
    else:
        from .summarize import summarize_pending
        if not (os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN") or os.environ.get("ANTHROPIC_PROFILE")):
            log.info("ANTHROPIC_API_KEY not set; relying on `ant auth login` credentials if present")
        ok, failed = summarize_pending(conn, settings, limit=args.limit)
        log.info("summarised %d, failed %d", ok, failed)

    # Stage 3: agentic research / write / verify, then publish only if approved.
    rows = db.undelivered(conn)
    when = datetime.now().astimezone()
    if args.no_llm:
        code, paths, outcome = 0, render.write_outputs(rows, settings.output_dir, when, settings.min_relevance, settings.top_n), None
    else:
        code, paths, outcome = _produce(args.format, rows, conn, settings, when)
    # Only an approved digest marks items delivered; LinkedIn drafts never do, so the next digest still has them.
    if paths and args.format == "digest" and not args.keep_undelivered:
        db.mark_delivered(conn, [r["id"] for r in rows])
    db.finish_run(conn, run_id, new_items=new, summarized=ok, failed=failed, format=args.format,
                  approved=None if outcome is None else int(outcome.approved),
                  output_md=str(paths[0]) if paths else None, output_html=str(paths[1]) if paths else None)
    if paths:
        label = "LinkedIn draft:" if args.format == "linkedin" else "Briefing:"
        print(f"{label} {paths[0]}\n{' ' * len(label)} {paths[1]}")
        if args.open:
            webbrowser.open(paths[1].resolve().as_uri())
    return code


def cmd_verify(args) -> int:
    """`verify`: check every feed URL parses (this checks feeds; fact checking is the agentic verifier)."""
    feeds = load_feeds(Path(args.feeds) if args.feeds else None, include_disabled=args.all)
    bad = 0
    for r in fetch.verify(feeds):
        mark = "OK  " if r["ok"] else "FAIL"
        bad += not r["ok"]
        print(f"{mark} {r['name']:<42} items={r['items']:<3} newest={r['newest']:<10} {r['note']}")
    return 1 if bad else 0


def cmd_render(args) -> int:
    """`render`: rebuild from stored summaries (no fetching), still through the research/write/verify stage.

    Unlike `run`, it never marks items delivered, so it is safe for weekly roll-ups and re-renders.
    """
    settings, _ = _common(args)
    conn = db.connect(settings.database)
    rows = db.undelivered(conn) if not args.last_days else conn.execute(
        "SELECT * FROM items WHERE status='summarized' AND date(summarized_at) >= date('now', ?) "
        "ORDER BY relevance DESC", (f"-{int(args.last_days)} days",)).fetchall()
    when = datetime.now().astimezone()
    code, paths, _ = _produce(args.format, rows, conn, settings, when)
    if paths:
        print(f"Output: {paths[0]}\n        {paths[1]}")
    return code


def cmd_mark_read(args) -> int:
    """`mark-read`: set read_at for the given ids, or every delivered item with --all."""
    settings, _ = _common(args)
    conn = db.connect(settings.database)
    n = db.mark_read(conn, None if args.all else args.ids)
    print(f"marked {n} item(s) read")
    return 0


def cmd_retry(args) -> int:
    """`retry-failed`: re-queue items whose summary failed."""
    settings, _ = _common(args)
    print(f"{db.retry_failed(db.connect(settings.database))} failed item(s) re-queued")
    return 0


def cmd_stats(args) -> int:
    """`stats`: counts by status and source type, unread count and the last run."""
    settings, _ = _common(args)
    conn = db.connect(settings.database)
    for row in conn.execute("SELECT status, source_type, COUNT(*) n FROM items GROUP BY 1,2 ORDER BY 1,2"):
        print(f"{row['status']:<11} {row['source_type']:<9} {row['n']}")
    unread = conn.execute("SELECT COUNT(*) FROM items WHERE delivered_at IS NOT NULL AND read_at IS NULL").fetchone()[0]
    print(f"delivered but unread: {unread}")
    last = conn.execute("SELECT * FROM runs ORDER BY id DESC LIMIT 1").fetchone()
    if last:
        print(f"last run: {last['started_at']} ({last['trigger']}) new={last['new_items']} summarised={last['summarized']} failed={last['failed']}")
    return 0


def cmd_opml(args) -> int:
    """`export-opml`: write feeds.json as OPML grouped by category (feeds.opml is generated; don't edit it)."""
    feeds = load_feeds(Path(args.feeds) if args.feeds else None)
    groups: dict[str, list] = {}
    for f in feeds:
        groups.setdefault(f.category or "other", []).append(f)
    lines = ['<?xml version="1.0" encoding="UTF-8"?>', '<opml version="2.0">', "<head><title>NewsDigest feeds</title></head>", "<body>"]
    for cat, fs in groups.items():
        lines.append(f"  <outline text={quoteattr(cat)}>")
        lines += [f"    <outline type=\"rss\" text={quoteattr(f.name)} xmlUrl={quoteattr(f.url)} category={quoteattr(f.source_type)}/>" for f in fs]
        lines.append("  </outline>")
    lines += ["</body>", "</opml>"]
    out = Path(args.out)
    out.write_text("\n".join(lines) + "\n")
    print(f"wrote {out}")
    return 0


def main(argv=None) -> int:
    """Parse arguments, load .env, configure logging and dispatch to the chosen subcommand."""
    p = argparse.ArgumentParser(prog="newsdigest", description="Banking news, podcast and advisory digest builder")
    p.add_argument("--config", help="path to config.toml")
    p.add_argument("--feeds", help="path to feeds.json")
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("run", help="fetch, summarise, then research -> write -> verify a briefing now")
    r.add_argument("--only", nargs="+", help="limit to feeds whose name/category/source_type matches (e.g. cyber, podcast, 'Central Bank')")
    r.add_argument("--limit", type=int, help="summarise at most N items this run")
    r.add_argument("--no-llm", action="store_true", help="fetch and store only; no API calls (renders item cards without a written brief)")
    r.add_argument("--no-article-fetch", action="store_true", help="use feed text only; don't download article pages")
    r.add_argument("--keep-undelivered", action="store_true", help="don't mark items as delivered (preview run)")
    r.add_argument("--trigger", default="manual", help="label recorded for this run (manual, schedule, ...)")
    r.add_argument("--open", action="store_true", help="open the HTML briefing in a browser when done")
    r.add_argument("--format", choices=["digest", "linkedin"], default="digest",
                   help="digest (default) or a LinkedIn post draft from the top items; drafts never mark items delivered")
    r.set_defaults(func=cmd_run)

    v = sub.add_parser("verify", help="check every feed URL resolves and parses")
    v.add_argument("--all", action="store_true", help="include disabled feeds")
    v.set_defaults(func=cmd_verify, only=None)

    rd = sub.add_parser("render", help="rebuild the briefing from stored summaries (no fetching)")
    rd.add_argument("--last-days", type=int, help="include everything summarised in the last N days")
    rd.add_argument("--format", choices=["digest", "linkedin"], default="digest", help="digest (default) or a LinkedIn post draft")
    rd.set_defaults(func=cmd_render, only=None)

    m = sub.add_parser("mark-read", help="mark items read")
    m.add_argument("ids", nargs="*")
    m.add_argument("--all", action="store_true", help="mark every delivered item read")
    m.set_defaults(func=cmd_mark_read, only=None)

    sub.add_parser("retry-failed", help="re-queue items whose summary failed").set_defaults(func=cmd_retry, only=None)
    sub.add_parser("stats", help="show database counts and last run").set_defaults(func=cmd_stats, only=None)
    o = sub.add_parser("export-opml", help="write feeds.json as OPML")
    o.add_argument("--out", default=str(ROOT / "feeds.opml"))
    o.set_defaults(func=cmd_opml)

    args = p.parse_args(argv)
    load_env()  # before any SDK client is created, so a key in .env is visible to it
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, format="%(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("trafilatura").setLevel(logging.ERROR)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
