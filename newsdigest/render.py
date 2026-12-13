"""Delivery: daily Markdown briefing and a static HTML page.

Layout, top to bottom: the verified editor's brief (when the agentic stage approved one), Must read (8+/10,
non-podcast, top 5), Deadlines spotted, one section per bucket, Podcasts, and "Also seen" (below min_relevance).

Bucket sections, their order and colours come from ``[[buckets]]`` in config.toml ("Other" always last). An item
whose stored bucket no longer exists (after a rename) is shown under "Other" until ``reclassify`` re-buckets it.

A focused run (``--focus``) gets its label in the title and its own files (``digest-<focus>-<date>.*`` and
``latest-<focus>.*``), so it never replaces the main ``latest.*``.

Rendering is deterministic and makes no API calls. The HTML is a single self-contained file (inline CSS and JS,
bucket filter chips, dark mode) so it can be opened from disk, emailed or served by GitHub Pages.
"""
from __future__ import annotations

import html
import json
import re
import shutil
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from .config import DEFAULT_BUCKETS, OTHER, Bucket

if TYPE_CHECKING:  # type hints only; focus.py imports config, and render must stay importable on its own
    from .focus import Focus

TITLE = "Banking Delivery Briefing"


def slug(name: str) -> str:
    """CSS-safe slug for a bucket name, used for colour classes and the filter chips."""
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "bucket"


def order(buckets: list[Bucket] | None) -> list[str]:
    """Bucket names in display order with "Other" last; the built-in defaults when ``buckets`` is None."""
    return [b.name for b in (buckets or DEFAULT_BUCKETS) if b.name != OTHER] + [OTHER]


def bucket_css(buckets: list[Bucket] | None) -> str:
    """One CSS rule per bucket setting the card border colour (``--b``) from config."""
    return "".join(f".b-{slug(b.name)}{{--b:{b.colour}}}" for b in (buckets or DEFAULT_BUCKETS) if b.colour)


def title_for(when: datetime, focus_label: str = "") -> str:
    """Page title, with the focus label when the run was focused."""
    return f"{TITLE}{': ' + focus_label if focus_label else ''}, {when:%A %d %B %Y}"


@dataclass
class Entry:
    """A summarised item as the renderer and the agents see it. ``s`` is the parsed summary JSON."""

    id: str
    title: str
    url: str
    feed: str
    source_type: str
    published: str
    s: dict

    @classmethod
    def from_row(cls, r) -> "Entry":
        """Build from a database row; the publish date is trimmed to YYYY-MM-DD."""
        return cls(r["id"], r["title"], r["url"], r["feed_name"], r["source_type"],
                   (r["published_at"] or "")[:10], json.loads(r["summary_json"]))


def split(rows, min_relevance: int, top_n: int, buckets: list[Bucket] | None = None):
    """Sort rows into the briefing's sections. Returns (must_read, by_bucket, podcasts, deadlines, also_seen).

    ``by_bucket`` is keyed in display order. Items whose bucket is not configured any more go under "Other".
    """
    names = order(buckets)
    entries = [Entry.from_row(r) for r in rows]
    entries.sort(key=lambda e: (e.s["relevance"], e.published), reverse=True)
    main = [e for e in entries if e.s["relevance"] >= min_relevance][:top_n]
    rest = [e for e in entries if e not in main]
    podcasts = [e for e in main if e.source_type == "podcast"]
    articles = [e for e in main if e.source_type != "podcast"]
    by_bucket = {b: [] for b in names}
    for e in articles:
        by_bucket[e.s["bucket"] if e.s["bucket"] in by_bucket else OTHER].append(e)
    must = [e for e in articles if e.s["relevance"] >= 8][:5]
    deadlines = sorted([e for e in main if e.s.get("deadline")], key=lambda e: e.s["deadline"])
    return must, by_bucket, podcasts, deadlines, rest


# ---------------- Markdown ----------------

def to_markdown(rows, when: datetime, min_relevance: int, top_n: int, brief=None, checked: int = 0,
                buckets: list[Bucket] | None = None, focus_label: str = "") -> str:
    """Render the briefing as Markdown.

    ``brief`` is an approved ``agents.DigestBrief`` (or None for a plain render); ``checked`` is how many claims
    the verifier confirmed, shown under the brief. ``buckets`` sets the sections (config order);
    ``focus_label`` names the focus of a ``--focus`` run in the title.
    """
    must, by_bucket, podcasts, deadlines, rest = split(rows, min_relevance, top_n, buckets)
    total = sum(len(v) for v in by_bucket.values()) + len(podcasts)
    L = [f"# {title_for(when, focus_label)}", "",
         f"_{total} items selected from {len(rows)} new. Generated {when:%H:%M}._", ""]
    if not rows:
        L += ["Nothing new since the last briefing.", ""]
        return "\n".join(L)

    if brief is not None:
        L += [f"## {brief.headline}", ""]
        for para in brief.overview:
            L += [para, ""]
        if brief.actions:
            L += ["**Actions**", ""] + [f"- {a}" for a in brief.actions] + [""]
        L += [f"_Fact-checked by an independent verifier: {checked} claims, all supported by a source._", ""]

    if must:
        L += ["## Must read", ""]
        L += [f"- **[{e.title}]({e.url})** ({e.feed}, {e.s['relevance']}/10): {e.s['relevance_reason']}" for e in must]
        L.append("")
    if deadlines:
        L += ["## Deadlines spotted", "", "| Date | Item | Action |", "|---|---|---|"]
        L += [f"| {e.s['deadline']} | [{_md_cell(e.title)}]({e.url}) | {_md_cell(e.s.get('action') or '')} |" for e in deadlines]
        L.append("")

    for bucket, items in by_bucket.items():
        if not items:
            continue
        L += [f"## {bucket} ({len(items)})", ""]
        for e in items:
            L.append(f"### [{e.title}]({e.url})")
            meta = f"{e.feed} · {e.published} · {e.s.get('jurisdiction') or ''} · relevance {e.s['relevance']}/10"
            L.append(f"_{meta}_  ")
            L += [f"- {b}" for b in e.s["bullets"]]
            if e.s.get("action"):
                L.append(f"- **Action:** {e.s['action']}")
            if e.s.get("tags"):
                L.append("  " + " ".join(f"`{t}`" for t in e.s["tags"]))
            L.append("")

    if podcasts:
        L += [f"## Podcasts ({len(podcasts)})", ""]
        for e in podcasts:
            L.append(f"### [{e.title}]({e.url})")
            L.append(f"_{e.feed} · {e.published} · relevance {e.s['relevance']}/10_  ")
            if e.s.get("listen_if"):
                L.append(f"> {e.s['listen_if']}")
                L.append("")
            L += [f"- {b}" for b in e.s["bullets"]]
            L.append("")

    if rest:
        L += [f"## Also seen ({len(rest)})", ""]
        L += [f"- [{e.title}]({e.url}) ({e.feed}, {e.s['relevance']}/10)" for e in rest]
        L.append("")
    return "\n".join(L)


def _md_cell(s: str) -> str:
    """Escape text for a Markdown table cell (pipes and newlines would break the row)."""
    return s.replace("|", "\\|").replace("\n", " ")


# ---------------- HTML ----------------

# Shared stylesheet; linkedin.py reuses it so both pages look alike.
CSS = """
:root{--bg:#fafaf8;--fg:#1d1d1b;--muted:#6b6b66;--line:#e4e2dc;--card:#fff;--accent:#0b5c4a;
--other:#6b6b66}
@media (prefers-color-scheme:dark){:root{--bg:#141413;--fg:#ecebe6;--muted:#9c9a93;--line:#2c2b28;--card:#1c1c1a;--accent:#5fc3a6}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:16px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI",Inter,sans-serif}
main{max-width:860px;margin:0 auto;padding:32px 20px 80px}
h1{font-size:1.7rem;margin:0 0 4px}h2{font-size:1.15rem;margin:36px 0 12px;padding-bottom:6px;border-bottom:1px solid var(--line)}
.sub{color:var(--muted);margin:0 0 20px}
.chips{display:flex;flex-wrap:wrap;gap:8px;margin:16px 0 8px;position:sticky;top:0;background:var(--bg);padding:10px 0;z-index:2}
.chip{border:1px solid var(--line);background:var(--card);color:var(--fg);border-radius:999px;padding:5px 12px;font-size:.85rem;cursor:pointer}
.chip[aria-pressed=true]{background:var(--fg);color:var(--bg);border-color:var(--fg)}
.card{background:var(--card);border:1px solid var(--line);border-left:4px solid var(--b,var(--other));border-radius:8px;padding:14px 16px;margin:0 0 12px}
.card h3{margin:0 0 4px;font-size:1rem;line-height:1.35}.card h3 a{color:inherit;text-decoration:none}.card h3 a:hover{text-decoration:underline}
.meta{color:var(--muted);font-size:.82rem;margin-bottom:6px}.card ul{margin:6px 0 4px;padding-left:20px}
.action{font-size:.9rem;margin-top:6px}.listen{font-style:italic;margin:6px 0}
.tags span{display:inline-block;font-size:.75rem;color:var(--muted);border:1px solid var(--line);border-radius:4px;padding:0 6px;margin:4px 4px 0 0}
.score{float:right;font-weight:600;font-size:.85rem;color:var(--muted)}
.must li{margin-bottom:6px}table{border-collapse:collapse;width:100%;font-size:.9rem}td,th{border-bottom:1px solid var(--line);padding:6px 8px;text-align:left;vertical-align:top}
.also{font-size:.9rem;color:var(--muted)}.also a{color:inherit}
.hidden{display:none}a{color:var(--accent)}
"""

# Bucket filter: clicking a chip shows only that section; clicking it again shows everything.
JS = """
document.querySelectorAll('.chip').forEach(c=>c.addEventListener('click',()=>{
 const on=c.getAttribute('aria-pressed')!=='true';document.querySelectorAll('.chip').forEach(x=>x.setAttribute('aria-pressed','false'));
 c.setAttribute('aria-pressed',on?'true':'false');const f=on?c.dataset.f:null;
 document.querySelectorAll('section[data-b]').forEach(s=>s.classList.toggle('hidden',!!f&&s.dataset.b!==f));}));
"""


def _e(s) -> str:
    """HTML-escape any value (None becomes empty). All feed and model text passes through this before output."""
    return html.escape(str(s or ""), quote=True)


def _card(e: Entry, bucket_slug: str) -> str:
    """HTML card for one item; the id lets Must-read links jump to it."""
    s = e.s
    parts = [f'<article class="card b-{bucket_slug}" id="i-{e.id}">',
             f'<span class="score">{s["relevance"]}/10</span>',
             f'<h3><a href="{_e(e.url)}" target="_blank" rel="noopener">{_e(e.title)}</a></h3>',
             f'<div class="meta">{_e(e.feed)} · {_e(e.published)} · {_e(s.get("jurisdiction"))}</div>']
    if s.get("listen_if"):
        parts.append(f'<div class="listen">{_e(s["listen_if"])}</div>')
    parts.append("<ul>" + "".join(f"<li>{_e(b)}</li>" for b in s["bullets"]) + "</ul>")
    if s.get("action"):
        parts.append(f'<div class="action"><strong>Action:</strong> {_e(s["action"])}</div>')
    if s.get("tags"):
        parts.append('<div class="tags">' + "".join(f"<span>{_e(t)}</span>" for t in s["tags"]) + "</div>")
    parts.append("</article>")
    return "".join(parts)


def to_html(rows, when: datetime, min_relevance: int, top_n: int, brief=None, checked: int = 0,
            buckets: list[Bucket] | None = None, focus_label: str = "") -> str:
    """Render the briefing as one self-contained HTML page. Same sections and arguments as :func:`to_markdown`."""
    must, by_bucket, podcasts, deadlines, rest = split(rows, min_relevance, top_n, buckets)
    total = sum(len(v) for v in by_bucket.values()) + len(podcasts)
    title = title_for(when, focus_label)
    known = set(by_bucket)
    body = [f"<h1>{_e(title)}</h1>",
            f'<p class="sub">{total} items selected from {len(rows)} new · generated {when:%H:%M} · <a href="index.html">archive</a></p>']
    if not rows:
        body.append("<p>Nothing new since the last briefing.</p>")
    else:
        chips = [(b, slug(b), len(items)) for b, items in by_bucket.items() if items]
        if podcasts:
            chips.append(("Podcasts", "podcasts", len(podcasts)))
        body.append('<nav class="chips">' + "".join(
            f'<button class="chip" data-f="{slug}" aria-pressed="false">{_e(name)} · {n}</button>' for name, slug, n in chips) + "</nav>")
        if brief is not None:
            body.append(f'<section class="brief"><h2>{_e(brief.headline)}</h2>' + "".join(f"<p>{_e(p)}</p>" for p in brief.overview)
                        + ("<p><strong>Actions</strong></p><ul>" + "".join(f"<li>{_e(a)}</li>" for a in brief.actions) + "</ul>" if brief.actions else "")
                        + f'<p class="meta">Fact-checked by an independent verifier: {checked} claims, all supported by a source.</p></section>')
        if must:
            body.append('<section><h2>Must read</h2><ul class="must">' + "".join(
                f'<li><a href="#i-{e.id}">{_e(e.title)}</a> <span class="meta">({_e(e.feed)}, {e.s["relevance"]}/10)</span><br>{_e(e.s["relevance_reason"])}</li>'
                for e in must) + "</ul></section>")
        if deadlines:
            body.append("<section><h2>Deadlines spotted</h2><table><tr><th>Date</th><th>Item</th><th>Action</th></tr>" + "".join(
                f'<tr><td>{_e(e.s["deadline"])}</td><td><a href="{_e(e.url)}">{_e(e.title)}</a></td><td>{_e(e.s.get("action"))}</td></tr>'
                for e in deadlines) + "</table></section>")
        for b, items in by_bucket.items():
            if items:
                body.append(f'<section data-b="{slug(b)}"><h2>{_e(b)} ({len(items)})</h2>'
                            + "".join(_card(e, slug(b)) for e in items) + "</section>")
        if podcasts:
            body.append(f'<section data-b="podcasts"><h2>Podcasts ({len(podcasts)})</h2>'
                        + "".join(_card(e, slug(e.s["bucket"] if e.s["bucket"] in known else OTHER)) for e in podcasts)
                        + "</section>")
        if rest:
            body.append(f'<section class="also"><h2>Also seen ({len(rest)})</h2><ul>' + "".join(
                f'<li><a href="{_e(e.url)}">{_e(e.title)}</a> ({_e(e.feed)}, {e.s["relevance"]}/10)</li>' for e in rest) + "</ul></section>")
    return (f'<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            f"<title>{_e(title)}</title><style>{CSS}{bucket_css(buckets)}</style></head><body><main>{''.join(body)}</main>"
            f"<script>{JS}</script></body></html>")


def write_outputs(rows, out_dir: Path, when: datetime, min_relevance: int, top_n: int, brief=None, checked: int = 0,
                  buckets: list[Bucket] | None = None, focus: Focus | None = None) -> tuple[Path, Path]:
    """Write digest-<date>.md/.html, refresh latest.* and the archive index. Returns (md_path, html_path).

    With a ``focus`` (a :class:`newsdigest.focus.Focus`) the files are digest-<focus>-<date>.* and
    latest-<focus>.*, so a focused run never replaces the main latest.*.
    Callers must only pass a ``brief`` that the verifier approved; this function does not check.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    prefix = f"digest-{focus.slug}" if focus else "digest"
    latest = f"latest-{focus.slug}" if focus else "latest"
    label = focus.label if focus else ""
    stem = f"{prefix}-{when:%Y-%m-%d}"
    if (out_dir / f"{stem}.md").exists():  # second on-demand run the same day
        stem = f"{prefix}-{when:%Y-%m-%d-%H%M}"
    md, ht = out_dir / f"{stem}.md", out_dir / f"{stem}.html"
    md.write_text(to_markdown(rows, when, min_relevance, top_n, brief, checked, buckets, label))
    ht.write_text(to_html(rows, when, min_relevance, top_n, brief, checked, buckets, label))
    shutil.copyfile(md, out_dir / f"{latest}.md")
    shutil.copyfile(ht, out_dir / f"{latest}.html")
    write_index(out_dir)
    return md, ht


def write_index(out_dir: Path) -> None:
    """Rebuild output/index.html listing every dated digest, newest first."""
    pages = sorted(out_dir.glob("digest-*.html"), reverse=True)
    items = "".join(f'<li><a href="{p.name}">{p.stem.replace("digest-", "")}</a></li>' for p in pages)
    (out_dir / "index.html").write_text(
        f'<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>Briefing archive</title><style>{CSS}</style></head><body><main><h1>Briefing archive</h1>"
        f'<p class="sub"><a href="latest.html">Latest briefing</a></p><ul>{items}</ul></main></body></html>')
