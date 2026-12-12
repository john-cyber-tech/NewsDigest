"""Configuration loading.

Two files drive the app, both resolved relative to the project root unless a path is given:

* ``config.toml``  reader profile, digest thresholds, model settings and the ``[agents]`` section.
* ``feeds.json``   the list of feeds to ingest.

Secrets are never read from these files. Credentials come from the environment, a git-ignored ``.env``
(see :func:`load_env`) or an ``ant auth login`` profile picked up by the Anthropic SDK.
"""
from __future__ import annotations

import json
import os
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
    return s


def load_feeds(path: Path | None = None, include_disabled: bool = False) -> list[Feed]:
    """Read feeds.json. Disabled feeds are dropped unless ``include_disabled`` (used by ``verify --all``)."""
    path = path or ROOT / "feeds.json"
    data = json.loads(path.read_text())
    known = set(Feed.__dataclass_fields__)
    feeds = [Feed(**{k: v for k, v in f.items() if k in known}) for f in data["feeds"]]
    return feeds if include_disabled else [f for f in feeds if f.enabled]
