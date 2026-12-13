"""Focused runs: narrow a briefing to one or more named topics from config.toml (``--focus cyber regulatory``).

A :class:`Focus` is the union of the chosen topics. It decides three things, each kept separate so it can be
tested without the rest of the pipeline:

* which feeds a focused ``run`` fetches and summarises (:meth:`Focus.feeds_to_fetch`);
* which stored items go into the briefing (:meth:`Focus.select`);
* the focus note the researcher and writer get in their user turn (:meth:`Focus.prompt`).

Relevance scores are not recomputed: each item keeps the score it got against the full interest list, so a
focused run filters what is already known and costs no extra API calls beyond summarising new items.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

from .config import ConfigError, Feed, Settings


def norm_tag(tag: str) -> str:
    """Lower-case and drop everything but letters and digits, so "ISO 20022" matches "iso20022"."""
    return re.sub(r"[^a-z0-9]", "", tag.lower())


def _words(tag: str) -> list[str]:
    """Tag split into lower-case words, with a trailing plural "s" dropped so "payment" matches "payments"."""
    return [w[:-1] if len(w) > 3 and w.endswith("s") else w for w in re.findall(r"[a-z0-9]+", tag.lower())]


def tag_matches(wanted: str, tag: str) -> bool:
    """True if an item tag matches a topic tag.

    Matches when the two are the same ignoring case, spaces and hyphens ("iso-20022" = "iso20022"), or when the
    topic tag's words appear as whole words in the item tag ("fraud" matches "payment-fraud", "instant-payments"
    matches "sepa instant payments"). Whole words only, so "ai" doesn't match "email" or "sepa" "separation".
    """
    if norm_tag(wanted) and norm_tag(wanted) == norm_tag(tag):
        return True
    w, t = _words(wanted), _words(tag)
    return bool(w) and any(t[i:i + len(w)] == w for i in range(len(t) - len(w) + 1))


@dataclass
class Focus:
    """The union of one or more topics, ready to filter feeds and items."""

    keys: list[str]
    label: str
    categories: set[str] = field(default_factory=set)
    feeds: set[str] = field(default_factory=set)
    buckets: set[str] = field(default_factory=set)
    tags: list[str] = field(default_factory=list)
    interests: list[str] = field(default_factory=list)
    fetch_all: bool = False  # a chosen topic names no sources (tags/buckets only), so every feed is fetched

    @property
    def slug(self) -> str:
        """File-name part for this focus, e.g. ``cyber`` or ``cyber-regulatory``."""
        return "-".join(self.keys)

    def feeds_to_fetch(self, feeds: list[Feed]) -> list[Feed]:
        """Feeds a focused run fetches: the topics' categories and named feeds, or all of them if any topic has none."""
        if self.fetch_all:
            return feeds
        return [f for f in feeds if f.category in self.categories or f.name in self.feeds]

    def matches(self, row) -> bool:
        """True if a stored item belongs in this focus: its source, its bucket or one of its tags."""
        if row["category"] in self.categories or row["feed_name"] in self.feeds:
            return True
        s = json.loads(row["summary_json"] or "{}")
        if s.get("bucket") in self.buckets:
            return True
        return any(tag_matches(w, t) for w in self.tags for t in s.get("tags", []))

    def select(self, rows) -> list:
        """The rows that match, in their original order."""
        return [r for r in rows if self.matches(r)]

    def prompt(self) -> str:
        """Focus note for the researcher's and writer's user turns (never the cached system prompts)."""
        lines = [f"This is a focused briefing on: {self.label}. Cover only this focus; leave out items that don't serve it."]
        if self.interests:
            lines += ["What the reader wants from this focus:", *(f"- {i}" for i in self.interests)]
        return "\n".join(lines)


def resolve(s: Settings, keys: list[str] | None) -> Focus | None:
    """Combine the named topics into one :class:`Focus`. None when no keys are given.

    Raises :class:`ConfigError` for an unknown key, listing the topics that exist.
    """
    if not keys:
        return None
    keys = list(dict.fromkeys(k.lower() for k in keys))
    unknown = [k for k in keys if k not in s.topics]
    if unknown:
        known = ", ".join(sorted(s.topics)) or "(none: add [topics.<key>] tables to config.toml)"
        raise ConfigError(f"unknown topic(s): {', '.join(unknown)}. Known topics: {known}")
    topics = [s.topics[k] for k in keys]
    f = Focus(keys=keys, label=" + ".join(t.label for t in topics))
    for t in topics:
        f.categories |= set(t.categories)
        f.feeds |= set(t.feeds)
        f.buckets |= set(t.buckets)
        f.tags += [x for x in t.tags if x not in f.tags]
        f.interests += [x for x in t.interests if x not in f.interests]
        f.fetch_all = f.fetch_all or not (t.categories or t.feeds)
    return f
