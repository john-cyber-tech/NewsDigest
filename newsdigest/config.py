"""Configuration loading.

Two files drive the app, both resolved relative to the project root unless a path is given:

* ``config.toml``  reader profile, digest thresholds, model settings, the ``[agents]`` section, the briefing's
  ``[[buckets]]`` (sections) and named ``[topics.<key>]`` used by ``--focus``.
* ``feeds.json``   the list of feeds to ingest.

:func:`validate` checks buckets and topics against each other and against feeds.json, so a typo stops the run
with a clear message instead of silently producing an empty briefing.

Secrets are never read from these files. Credentials come from the environment, a git-ignored ``.env``
(see :func:`load_env`) or an ``ant auth login`` profile picked up by the Anthropic SDK.
"""
from __future__ import annotations

import json
import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

# Project root (the folder holding config.toml, feeds.json and output/).
ROOT = Path(__file__).resolve().parent.parent


@dataclass
class Feed:
    """One entry from feeds.json. Unknown keys in the JSON are ignored by :func:`load_feeds`."""

    name: str
    url: str
    source_type: str = "article"  # article | podcast | advisory
    category: str = ""
    jurisdiction: str = ""
    enabled: bool = True
    verified: str = ""            # date the URL was last checked by hand; informational only


class ConfigError(ValueError):
    """config.toml or feeds.json is inconsistent (unknown bucket, category or feed in a topic, duplicates, ...)."""


# Name of the catch-all bucket. It is always offered to the model and always rendered last.
OTHER = "Other"


@dataclass
class Bucket:
    """One section of the briefing. The model picks exactly one bucket per item, guided by ``description``."""

    name: str
    description: str = ""
    colour: str = ""  # CSS hex colour for the card border; a default is picked when empty


@dataclass
class Topic:
    """A named focus (``--focus <key>``).

    ``categories`` and ``feeds`` name whole sources: they are fetched on a focused run and every item from them is
    included. ``buckets`` and ``tags`` pull in matching items from any source already in the database.
    ``interests`` steer the researcher and writer during a focused run and are added to relevance scoring.
    """

    key: str
    label: str = ""
    categories: list[str] = field(default_factory=list)
    feeds: list[str] = field(default_factory=list)
    buckets: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    interests: list[str] = field(default_factory=list)


# Used when config.toml has no [[buckets]] (and in tests): the original four sections.
DEFAULT_BUCKETS = [
    Bucket("Regulatory Action Required",
           "New rules, consultations and their deadlines, supervisory letters, Dear CEO letters, enforcement that "
           "creates work for a bank.", "#b3261e"),
    Bucket("Competitor / Peer Move",
           "A named bank or fintech migrating core systems, launching digital products, signing vendor/fintech "
           "partnerships, restructuring tech programmes.", "#7a4cc2"),
    Bucket("Delivery & Tech Pattern",
           "Operating model shifts, agile/governance practice, architecture and legacy-modernisation lessons, "
           "AI tooling for delivery.", "#0b5c4a"),
    Bucket("Cyber & Security",
           "Threats, vulnerabilities, breaches, fraud campaigns and security advisories.", "#b86e00"),
]
# Colours handed out, in order, to buckets that don't set one.
PALETTE = ["#b3261e", "#7a4cc2", "#0b5c4a", "#b86e00", "#1f5fa8", "#a3366f", "#4d7c0f", "#8a5a00"]
TOPIC_KEY = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
HEX = re.compile(r"^#[0-9a-fA-F]{6}$")


@dataclass
class Settings:
    """All runtime settings. Defaults here apply when config.toml omits a key or doesn't exist (e.g. in tests)."""

    # [profile]: who the briefing is for; drives relevance scoring and every prompt
    role: str = ""
    jurisdictions: list[str] = field(default_factory=list)
    interests: list[str] = field(default_factory=list)
    # [digest]: ingestion window and what makes it into the briefing
    lookback_days: int = 3
    max_items_per_feed: int = 15
    min_relevance: int = 4
    top_n: int = 40
    output_dir: Path = ROOT / "output"
    database: Path = ROOT / "newsdigest.db"
    # [llm]: shared model settings for every Claude call
    model: str = "claude-opus-5-5"
    effort: str = "low"            # per-item summaries; agents have their own effort below
    max_article_chars: int = 30000
    fallbacks: bool = True         # server-side refusal fallback (beta) on every request
    # Agentic stage (researcher -> controller/writer -> verifier)
    research_effort: str = "low"
    writer_effort: str = "medium"
    verifier_effort: str = "medium"
    max_revisions: int = 2         # rewrites allowed after a failed fact check before the run is rejected
    max_agent_turns: int = 20      # tool-use turns per agent before it is told to submit what it has
    web_tools: bool = True         # server-side web_search / web_fetch for the researcher and verifier
    # [[buckets]] and [topics.*]
    buckets: list[Bucket] = field(default_factory=lambda: list(DEFAULT_BUCKETS))
    topics: dict[str, Topic] = field(default_factory=dict)

    def bucket_names(self) -> list[str]:
        """Bucket names in display order, with "Other" always last (and present exactly once)."""
        return list(dict.fromkeys(b.name for b in self.buckets if b.name != OTHER)) + [OTHER]

    def all_interests(self) -> list[str]:
        """Profile interests followed by every topic's interests, de-duplicated, in a stable order.

        Relevance is scored once per item against this list, so an item that only matters to one topic still
        scores well enough to show up when that topic is in focus.
        """
        seen: dict[str, None] = {}
        for i in self.interests + [i for t in self.topics.values() for i in t.interests]:
            seen.setdefault(i.strip(), None)
        return [i for i in seen if i]

    def tag_vocabulary(self) -> list[str]:
        """Every tag named by a topic, de-duplicated; offered to the summariser as preferred tags."""
        return list(dict.fromkeys(t.lower() for topic in self.topics.values() for t in topic.tags))


def _resolve(p: str, base: Path) -> Path:
    """Expand ``~`` and make a relative path absolute against ``base`` (the config file's folder)."""
    path = Path(p).expanduser()
    return path if path.is_absolute() else base / path


def load_env(path: Path | None = None) -> None:
    """Copy KEY=VALUE lines from .env into os.environ. Variables already set win; blank values are skipped
    so an empty placeholder doesn't hide `ant auth login` credentials."""
    path = path or ROOT / ".env"
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.removeprefix("export ").split("=", 1)
        key, value = key.strip(), value.strip().strip("'\"")
        if value and key not in os.environ:
            os.environ[key] = value


def load_settings(path: Path | None = None) -> Settings:
    """Read config.toml into :class:`Settings`. A missing file yields the defaults."""
    path = path or ROOT / "config.toml"
    if not path.exists():
        return Settings()
    raw = tomllib.loads(path.read_text())
    prof, dig, llm = raw.get("profile", {}), raw.get("digest", {}), raw.get("llm", {})
    ag = raw.get("agents", {})
    base = path.parent
    s = Settings(
        role=prof.get("role", ""),
        jurisdictions=prof.get("jurisdictions", []),
        interests=prof.get("interests", []),
        lookback_days=dig.get("lookback_days", 3),
        max_items_per_feed=dig.get("max_items_per_feed", 15),
        min_relevance=dig.get("min_relevance", 4),
        top_n=dig.get("top_n", 40),
        output_dir=_resolve(dig.get("output_dir", "output"), base),
        database=_resolve(dig.get("database", "newsdigest.db"), base),
        model=llm.get("model", "claude-opus-5-5"),
        effort=llm.get("effort", "low"),
        max_article_chars=llm.get("max_article_chars", 30000),
        fallbacks=llm.get("fallbacks", True),
        research_effort=ag.get("research_effort", "low"),
        writer_effort=ag.get("writer_effort", "medium"),
        verifier_effort=ag.get("verifier_effort", "medium"),
        max_revisions=ag.get("max_revisions", 2),
        max_agent_turns=ag.get("max_agent_turns", 20),
        web_tools=ag.get("web_tools", True),
    )
    if "buckets" in raw:
        s.buckets = _buckets(raw["buckets"])
    s.topics = _topics(raw.get("topics", {}))
    return s


def _buckets(raw: list) -> list[Bucket]:
    """Parse [[buckets]]; colours default from PALETTE in order. Validation happens in :func:`validate`."""
    if not isinstance(raw, list):
        raise ConfigError("buckets must be an array of tables: [[buckets]] name = ... description = ...")
    out = []
    for n, b in enumerate(raw):
        if not isinstance(b, dict) or not str(b.get("name", "")).strip():
            raise ConfigError(f"bucket #{n + 1} has no name")
        out.append(Bucket(str(b["name"]).strip(), str(b.get("description", "")).strip(),
                          str(b.get("colour") or b.get("color") or "").strip() or PALETTE[n % len(PALETTE)]))
    return out


def _topics(raw: dict) -> dict[str, Topic]:
    """Parse [topics.<key>] tables into :class:`Topic` objects keyed by their lower-case key."""
    out = {}
    for key, t in raw.items():
        if not isinstance(t, dict):
            raise ConfigError(f"topics.{key} must be a table")
        known = set(Topic.__dataclass_fields__) - {"key"}
        unknown = set(t) - known
        if unknown:
            raise ConfigError(f"topics.{key}: unknown setting(s) {', '.join(sorted(unknown))}; "
                              f"allowed: {', '.join(sorted(known))}")
        out[key.lower()] = Topic(key=key.lower(), **{k: t[k] for k in known if k in t})
        if not out[key.lower()].label:
            out[key.lower()].label = key.capitalize()
    return out


def validate(s: Settings, feeds: list[Feed]) -> None:
    """Check buckets and topics. Raises :class:`ConfigError` listing every problem found.

    ``feeds`` should include disabled feeds, so a topic can name a category whose feeds are all switched off.
    """
    problems = []
    names = [b.name for b in s.buckets]
    for dup in sorted({n for n in names if names.count(n) > 1}):
        problems.append(f"bucket {dup!r} is defined more than once")
    for b in s.buckets:
        if b.colour and not HEX.match(b.colour):
            problems.append(f"bucket {b.name!r}: colour must look like #1a2b3c, got {b.colour!r}")
    if not [n for n in names if n != OTHER]:
        problems.append("define at least one bucket besides Other")
    bucket_set = set(s.bucket_names())
    categories = {f.category for f in feeds if f.category}
    feed_names = {f.name for f in feeds}
    for key, t in s.topics.items():
        if not TOPIC_KEY.match(key):
            problems.append(f"topics.{key}: key must be lower-case letters, digits, - or _ (it is used in file names)")
        for field_name in ("categories", "feeds", "buckets", "tags", "interests"):
            v = getattr(t, field_name)
            if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
                problems.append(f"topics.{key}.{field_name} must be a list of strings")
        if problems and problems[-1].startswith(f"topics.{key}."):
            continue
        if not (t.categories or t.feeds or t.buckets or t.tags):
            problems.append(f"topics.{key}: set at least one of categories, feeds, buckets or tags")
        for c in t.categories:
            if c not in categories:
                problems.append(f"topics.{key}: no feed has category {c!r} (known: {', '.join(sorted(categories))})")
        for f in t.feeds:
            if f not in feed_names:
                problems.append(f"topics.{key}: no feed named {f!r} in feeds.json")
        for b in t.buckets:
            if b not in bucket_set:
                problems.append(f"topics.{key}: no bucket named {b!r} (known: {', '.join(s.bucket_names())})")
    if problems:
        raise ConfigError("config problems:\n  - " + "\n  - ".join(problems))


def load_feeds(path: Path | None = None, include_disabled: bool = False) -> list[Feed]:
    """Read feeds.json. Disabled feeds are dropped unless ``include_disabled`` (used by ``verify --all``)."""
    path = path or ROOT / "feeds.json"
    data = json.loads(path.read_text())
    known = set(Feed.__dataclass_fields__)
    feeds = [Feed(**{k: v for k, v in f.items() if k in known}) for f in data["feeds"]]
    return feeds if include_disabled else [f for f in feeds if f.enabled]
