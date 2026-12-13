"""LinkedIn post output files.

The post itself is researched, written and fact-checked in agents.py; this module only defines its schema and
writes the approved draft to disk as plain text and as an HTML page with a copy button.

Drafts only: nothing here (or anywhere in the app) posts to LinkedIn, and drafting never marks items delivered.
"""
from __future__ import annotations

import shutil
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from pydantic import BaseModel, Field

from .render import CSS, Entry, _e

if TYPE_CHECKING:  # type hints only
    from .focus import Focus


class LinkedInPost(BaseModel):
    """Structured output of the controller in LinkedIn mode. Field descriptions are sent to the model."""

    post: str = Field(description="Post body as plain text with blank lines between short paragraphs; no hashtags, no links")
    hashtags: list[str] = Field(description="3-5 hashtags without the # sign, e.g. DORA, OperationalResilience")


def to_text(post: LinkedInPost) -> str:
    """Post body followed by a blank line and the hashtags, ready to paste."""
    return post.post.strip() + "\n\n" + " ".join(f"#{h}" for h in post.hashtags) + "\n"


# Copy button: Clipboard API, with a select-and-copy fallback for browsers that block it on file:// pages.
JS = """
document.getElementById('copy').addEventListener('click',async e=>{
 const t=document.getElementById('post');try{await navigator.clipboard.writeText(t.value)}catch{t.select();document.execCommand('copy')}
 e.target.textContent='Copied';setTimeout(()=>e.target.textContent='Copy post',1500);});
"""

EXTRA_CSS = """
textarea{width:100%;min-height:360px;font:inherit;color:var(--fg);background:var(--card);border:1px solid var(--line);border-radius:8px;padding:14px}
.bar{display:flex;gap:12px;align-items:center;margin:8px 0 0}.bar .meta{margin:0}
button#copy{border:1px solid var(--fg);background:var(--fg);color:var(--bg);border-radius:999px;padding:6px 16px;font:inherit;cursor:pointer}
"""


def to_html(post: LinkedInPost, entries: list[Entry], when: datetime, checked: int = 0, focus_label: str = "") -> str:
    """HTML page with the editable post, word/character count, verification note and the source links."""
    text = to_text(post)
    title = f"LinkedIn draft{': ' + focus_label if focus_label else ''}, {when:%A %d %B %Y}"
    sources = "".join(f'<li><a href="{_e(e.url)}" target="_blank" rel="noopener">{_e(e.title)}</a> '
                      f'<span class="meta">({_e(e.feed)}, {e.s["relevance"]}/10)</span></li>' for e in entries)
    body = (f"<h1>{_e(title)}</h1>"
            f'<p class="sub">Draft only. Review and edit before posting. Generated {when:%H:%M}.'
            + (f' Fact-checked by an independent verifier: {checked} claims, all supported by a source.' if checked else '') + '</p>'
            f'<textarea id="post" aria-label="Post text">{_e(text)}</textarea>'
            f'<div class="bar"><button id="copy">Copy post</button><span class="meta">{len(text.split())} words · {len(text)} characters</span></div>'
            f"<h2>Sources</h2><ul>{sources}</ul>")
    return (f'<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            f"<title>{_e(title)}</title><style>{CSS}{EXTRA_CSS}</style></head><body><main>{body}</main><script>{JS}</script></body></html>")


def write_outputs(post: LinkedInPost, entries: list[Entry], out_dir: Path, when: datetime, checked: int = 0,
                  focus: Focus | None = None) -> tuple[Path, Path]:
    """Write linkedin-<date>.txt/.html (time suffix on a second run that day) and latest-linkedin.*.

    A focused run writes linkedin-<focus>-<date>.* and latest-linkedin-<focus>.* instead.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    prefix = f"linkedin-{focus.slug}" if focus else "linkedin"
    latest = f"latest-linkedin-{focus.slug}" if focus else "latest-linkedin"
    stem = f"{prefix}-{when:%Y-%m-%d}"
    if (out_dir / f"{stem}.txt").exists():
        stem = f"{prefix}-{when:%Y-%m-%d-%H%M}"
    txt, ht = out_dir / f"{stem}.txt", out_dir / f"{stem}.html"
    txt.write_text(to_text(post))
    ht.write_text(to_html(post, entries, when, checked, focus.label if focus else ""))
    shutil.copyfile(txt, out_dir / f"{latest}.txt")
    shutil.copyfile(ht, out_dir / f"{latest}.html")
    return txt, ht
