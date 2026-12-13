"""Command line entry point. `python -m newsdigest run` builds a briefing on demand.

Commands:
    run          fetch -> summarise -> research/write/verify -> publish (the daily and on-demand command)
    render       rebuild from stored summaries without fetching (weekly roll-ups); never marks items delivered
    verify       check every feed URL parses (feed health, not the fact check)
    topics       list the configured buckets and topics and validate them
    reclassify   re-summarise stored items after bucket edits
    mark-read, retry-failed, stats, export-opml   housekeeping

`run` and `render` accept ``--focus`` (topics from config.toml) and ``--format linkedin``. This module only wires
the stages together; the publish rule lives here: an agentic result is written to ``latest*`` and its items are
marked delivered only when the verifier approved it.

Exit codes:
    0  success (or nothing to do)
    1  `verify` found at least one broken feed
    2  invalid option combination, unknown --focus topic or a config problem (buckets/topics)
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
from .config import OTHER, ROOT, ConfigError, load_env, load_feeds, load_settings, validate
from .focus import Focus, resolve

log = logging.getLogger("newsdigest")


def _common(args):
    """Load and validate settings and feeds; apply --only (feed name, category or source_type) and --focus.

    Returns (settings, feeds, focus). ``feeds`` is what this run fetches; ``focus`` is None without --focus.
    Raises ConfigError (exit 2) for an inconsistent config or an unknown topic.
    """
    settings = load_settings(Path(args.config) if args.config else None)
    all_feeds = load_feeds(Path(args.feeds) if args.feeds else None, include_disabled=True)
    validate(settings, all_feeds)
    feeds = [f for f in all_feeds if f.enabled]
    if getattr(args, "only", None):
        wanted = [w.lower() for w in args.only]
        feeds = [f for f in feeds if any(w in f.name.lower() or w == f.category or w == f.source_type for w in wanted)]
    focus = resolve(settings, getattr(args, "focus", None))
    if focus:
        feeds = focus.feeds_to_fetch(feeds)
    return settings, feeds, focus


def _write_digest(rows, settings, when: datetime, focus: Focus | None, brief=None, checked: int = 0) -> tuple[Path, Path]:
    """render.write_outputs with this config's buckets and the run's focus."""
    return render.write_outputs(rows, settings.output_dir, when, settings.min_relevance, settings.top_n,
                                brief=brief, checked=checked, buckets=settings.buckets, focus=focus)


def _produce(fmt: str, rows, conn, settings, when: datetime, focus: Focus | None = None):
    """Researcher -> controller -> verifier. Returns (exit_code, (md_or_txt, html) | None, outcome | None)."""
    # Imported here so commands that never call the API (verify, stats, ...) start fast and work without the SDK.
    import anthropic
    from . import agents, linkedin
    try:
        o = agents.produce(fmt, rows, conn, settings, when, focus=focus)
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
        return 0, _write_digest(rows, settings, when, focus), None
    report = agents.write_report(o, settings.output_dir, when)
    if not o.approved:
        rej = settings.output_dir / "rejected" / f"{fmt}{'-' + focus.slug if focus else ''}-{when:%Y-%m-%d-%H%M}.txt"
        rej.parent.mkdir(parents=True, exist_ok=True)
        rej.write_text(agents.draft_text(fmt, o.draft) + "\n")
        bad = len(agents.failed_claims(o.final_check))
        print(f"NOT APPROVED: the verifier still found {bad} unsupported claim(s) after {o.rounds} draft(s). "
              f"Nothing was published.\n  rejected draft: {rej}\n  report:         {report}")
        return 3, None, o
    checked = len(o.final_check.claims)
    if fmt == "linkedin":
        paths = linkedin.write_outputs(o.draft, o.entries, settings.output_dir, when, checked, focus=focus)
    else:
        paths = _write_digest(rows, settings, when, focus, brief=o.draft, checked=checked)
    print(f"Approved: {checked} claim(s) checked, all supported ({o.rounds} draft(s)). Report: {report}")
    return 0, paths, o


def cmd_run(args) -> int:
    """`run`: fetch -> summarise -> research/write/verify -> publish. The main on-demand and scheduled command."""
    if args.format == "linkedin" and args.no_llm:
        log.error("--format linkedin needs the API; drop --no-llm")
        return 2
    settings, feeds, focus = _common(args)
    conn = db.connect(settings.database)
    run_id = db.start_run(conn, args.trigger + (f" focus={focus.slug}" if focus else ""))
    # Stage 1: ingestion (no API calls). A focused run fetches only its topics' feeds.
    log.info("Fetching %d feeds%s", len(feeds), f" for focus {focus.label}" if focus else "")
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
    if focus:
        # Stored items from any feed can match a topic by bucket or tag, not only the feeds fetched above.
        rows = focus.select(rows)
        log.info("focus %s: %d undelivered item(s) match", focus.label, len(rows))
    when = datetime.now().astimezone()
    if args.no_llm:
        code, paths, outcome = 0, _write_digest(rows, settings, when, focus), None
    else:
        code, paths, outcome = _produce(args.format, rows, conn, settings, when, focus)
    # Only an approved digest marks items delivered; LinkedIn drafts never do, so the next digest still has them.
    # In a focused run only the focus's items are marked, so everything else still reaches the full digest.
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
    settings, _, focus = _common(args)
    conn = db.connect(settings.database)
    rows = db.undelivered(conn) if not args.last_days else conn.execute(
        "SELECT * FROM items WHERE status='summarized' AND date(summarized_at) >= date('now', ?) "
        "ORDER BY relevance DESC", (f"-{int(args.last_days)} days",)).fetchall()
    if focus:
        rows = focus.select(rows)
    when = datetime.now().astimezone()
    code, paths, _ = _produce(args.format, rows, conn, settings, when, focus)
    if paths:
        print(f"Output: {paths[0]}\n        {paths[1]}")
    return code


def cmd_mark_read(args) -> int:
    """`mark-read`: set read_at for the given ids, or every delivered item with --all."""
    settings, _, _ = _common(args)
    conn = db.connect(settings.database)
    n = db.mark_read(conn, None if args.all else args.ids)
    print(f"marked {n} item(s) read")
    return 0


def cmd_retry(args) -> int:
    """`retry-failed`: re-queue items whose summary failed."""
    settings, _, _ = _common(args)
    print(f"{db.retry_failed(db.connect(settings.database))} failed item(s) re-queued")
    return 0


def cmd_stats(args) -> int:
    """`stats`: counts by status and source type, unread count and the last run."""
    settings, _, _ = _common(args)
    conn = db.connect(settings.database)
    for row in conn.execute("SELECT status, source_type, COUNT(*) n FROM items GROUP BY 1,2 ORDER BY 1,2"):
        print(f"{row['status']:<11} {row['source_type']:<9} {row['n']}")
    unread = conn.execute("SELECT COUNT(*) FROM items WHERE delivered_at IS NOT NULL AND read_at IS NULL").fetchone()[0]
    print(f"delivered but unread: {unread}")
    last = conn.execute("SELECT * FROM runs ORDER BY id DESC LIMIT 1").fetchone()
    if last:
        print(f"last run: {last['started_at']} ({last['trigger']}) new={last['new_items']} summarised={last['summarized']} failed={last['failed']}")
    return 0


def cmd_topics(args) -> int:
    """`topics`: show the configured buckets and topics (and check them) so you know what --focus accepts."""
    settings, _, _ = _common(args)
    feeds = load_feeds(Path(args.feeds) if args.feeds else None)
    print("Buckets (briefing sections, in order):")
    described = {b.name: b for b in settings.buckets}
    for name in settings.bucket_names():
        b = described.get(name)
        print(f"  {name:<30} {b.colour if b else '':<8} {b.description if b else 'catch-all, always last'}")
    if not settings.topics:
        print("\nNo topics yet. Add [topics.<key>] tables to config.toml to use --focus.")
        return 0
    print("\nTopics (use with --focus; combine several for their union):")
    for key, t in settings.topics.items():
        print(f"\n  {key}: {t.label}")
        sources = [f for f in feeds if f.category in t.categories or f.name in t.feeds]
        if t.categories or t.feeds:
            print(f"    fetches:   {len(sources)} feed(s): {', '.join(f.name for f in sources) or '(none enabled)'}")
        else:
            print("    fetches:   every feed (this topic names no categories or feeds)")
        if t.buckets:
            print(f"    buckets:   {', '.join(t.buckets)}")
        if t.tags:
            print(f"    tags:      {', '.join(t.tags)}")
        for i in t.interests:
            print(f"    interest:  {i}")
    print("\nExample: python -m newsdigest run --focus " + " ".join(list(settings.topics)[:2]))
    return 0


def cmd_reclassify(args) -> int:
    """`reclassify`: re-summarise stored items whose bucket no longer exists (or all with --all), after editing buckets."""
    settings, _, _ = _common(args)
    conn = db.connect(settings.database)
    if args.last_days:
        rows = conn.execute("SELECT * FROM items WHERE status='summarized' AND date(summarized_at) >= date('now', ?)",
                            (f"-{int(args.last_days)} days",)).fetchall()
    else:
        rows = db.undelivered(conn)
    names = set(settings.bucket_names()) - {OTHER}
    if not args.all:
        rows = [r for r in rows if r["bucket"] not in names]
    if args.limit:
        rows = rows[: args.limit]
    print(f"{len(rows)} item(s) to re-summarise ({'all in scope' if args.all else 'bucket missing or Other'})")
    if args.dry_run or not rows:
        return 0
    from .summarize import resummarize
    ok, failed = resummarize(conn, settings, rows)
    print(f"re-summarised {ok}, kept old summary for {failed}")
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
    r.add_argument("--focus", nargs="+", metavar="TOPIC",
                   help="focus on one or more topics from config.toml (see `topics`), e.g. --focus cyber regulatory")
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
    rd.add_argument("--focus", nargs="+", metavar="TOPIC", help="only items for these topics (see `topics`)")
    rd.set_defaults(func=cmd_render, only=None)

    m = sub.add_parser("mark-read", help="mark items read")
    m.add_argument("ids", nargs="*")
    m.add_argument("--all", action="store_true", help="mark every delivered item read")
    m.set_defaults(func=cmd_mark_read, only=None)

    sub.add_parser("retry-failed", help="re-queue items whose summary failed").set_defaults(func=cmd_retry, only=None)
    sub.add_parser("stats", help="show database counts and last run").set_defaults(func=cmd_stats, only=None)
    sub.add_parser("topics", help="list buckets and topics (what --focus accepts) and check the config").set_defaults(
        func=cmd_topics, only=None)
    rc = sub.add_parser("reclassify", help="re-summarise items whose bucket no longer exists (after editing [[buckets]])")
    rc.add_argument("--last-days", type=int, help="items summarised in the last N days, delivered or not (default: undelivered)")
    rc.add_argument("--all", action="store_true", help="re-summarise every item in scope, not just unknown/Other buckets")
    rc.add_argument("--limit", type=int, help="at most N items (one API call each)")
    rc.add_argument("--dry-run", action="store_true", help="only count the items; no API calls")
    rc.set_defaults(func=cmd_reclassify, only=None)
    o = sub.add_parser("export-opml", help="write feeds.json as OPML")
    o.add_argument("--out", default=str(ROOT / "feeds.opml"))
    o.set_defaults(func=cmd_opml)

    args = p.parse_args(argv)
    load_env()  # before any SDK client is created, so a key in .env is visible to it
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, format="%(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("trafilatura").setLevel(logging.ERROR)
    try:
        return args.func(args)
    except ConfigError as e:
        log.error("%s", e)
        return 2


if __name__ == "__main__":
    sys.exit(main())
