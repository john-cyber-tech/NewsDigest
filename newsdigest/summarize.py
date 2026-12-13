"""Per-item LLM summarisation with Claude structured outputs, plus the shared request helpers.

Each new item gets one request that returns a validated :class:`Summary` (bullets, bucket, relevance, action,
deadline, ...). The buckets come from config.toml, so the schema and the prompt are built per run. The system
prompt depends only on config (profile, buckets, topics), so it stays byte-identical between items and is served
from the prompt cache; everything item-specific goes in the user turn.

The helpers :func:`create`, :func:`parse_response` and :func:`parse` are used by every other module that calls
Claude, so model, effort and the refusal fallback are configured in exactly one place.
"""
from __future__ import annotations

import logging
from typing import Literal

import anthropic
from pydantic import BaseModel, Field, create_model

from . import db
from .config import OTHER, Settings

log = logging.getLogger(__name__)

class Summary(BaseModel):
    """Structured output for one item. Field descriptions are sent to the model as part of the JSON schema.

    ``bucket`` is a plain string here; :func:`summary_model` narrows it to the configured bucket names so the
    model can only return a bucket that exists.
    """

    bullets: list[str] = Field(description="2-3 short bullets; for podcasts up to 5 key takeaways")
    tags: list[str] = Field(description="3-6 lowercase topic tags, e.g. dora, iso20022, ransomware")
    bucket: str = Field(description="Exactly one of the briefing sections")
    relevance: int = Field(description="1-10 relevance to the reader profile")
    relevance_reason: str = Field(description="One sentence on why it matters (or doesn't) to the reader")
    jurisdiction: str = Field(description="Main jurisdiction: IE, EU, UK, US, Global, ...")
    action: str = Field(description="Concrete action or deadline for the reader, or empty string if none")
    deadline: str = Field(description="ISO date of any consultation/compliance deadline mentioned, or empty string")
    listen_if: str = Field(description="Podcasts only: one line starting 'Listen if ...'; empty string otherwise")


def summary_model(s: Settings) -> type[Summary]:
    """A :class:`Summary` subclass whose ``bucket`` is an enum of the configured bucket names (Other last)."""
    names = tuple(s.bucket_names())
    return create_model("Summary", __base__=Summary,
                        bucket=(Literal[names], Field(description="Exactly one of the briefing sections")))


def system_prompt(s: Settings) -> str:
    """System prompt for per-item summaries. Built from config only, so it is stable across items (prompt caching)."""
    interests = "\n".join(f"- {i}" for i in s.all_interests())
    described = {b.name: b.description for b in s.buckets}
    buckets = "\n".join(f"  * {n}: {described.get(n) or ('nothing above fits.' if n == OTHER else n)}"
                        for n in s.bucket_names())
    vocab = s.tag_vocabulary()
    tags = (f"- tags: 3-6 lowercase topic tags. Use these where they fit, so items can be grouped by topic: "
            f"{', '.join(vocab)}. Add others as needed.\n" if vocab else "")
    return f"""You summarise news for a daily briefing read by a {s.role}.
Jurisdiction focus: {", ".join(s.jurisdictions)}. Items outside these still matter when they show a pattern peers in Ireland/EU will face.

Reader interests:
{interests}

For each item, return:
- bullets: 2-3 crisp bullets of what happened and why it matters for delivery. No filler, no restating the title. For podcasts, give up to 5 key takeaways from the show notes.
{tags}- bucket, choosing exactly one:
{buckets}
- relevance 1-10 against the reader interests: 9-10 must-read (direct mandate for Irish/EU banks, critical actively-exploited vulnerability in common banking tech); 6-8 useful context; 3-5 tangential; 1-2 noise.
- action: what the reader should do (e.g. "Check DORA register-of-information templates against the revised ITS"), or "" if none.
- deadline: an ISO date only if the text states one.
- listen_if: only for podcasts, one line beginning "Listen if" naming who benefits and which segment; "" for articles and advisories.
Base everything on the supplied text only. If the text is too thin to judge, say so in a bullet and score relevance low."""


def _user_message(row, max_chars: int) -> str:
    """User turn for one item, in XML-style tags. Over-long text is cut at ``max_chars`` with a visible marker."""
    content = (row["content"] or "").strip() or "(no body text available; judge from title only)"
    if len(content) > max_chars:
        log.warning("item %s text is %d chars; sending first %d", row["id"], len(content), max_chars)
        content = content[:max_chars] + "\n[... text truncated for length ...]"
    return (
        f"<item>\n<source>{row['feed_name']}</source>\n<source_type>{row['source_type']}</source_type>\n"
        f"<title>{row['title']}</title>\n<url>{row['url']}</url>\n<published>{row['published_at']}</published>\n"
        f"<text>\n{content}\n</text>\n</item>"
    )


# Beta that lets the API re-run a refused request on a fallback model inside the same call.
FALLBACK_BETA = "server-side-fallback-2026-07-01"


def _kwargs(s: Settings, effort: str | None, kwargs: dict) -> dict:
    """Add the configured model and effort to a request. Effort is always explicit (Opus 5.5 defaults to medium)."""
    return dict(model=s.model, output_config={"effort": effort or s.effort}, **kwargs)


def create(client: anthropic.Anthropic, s: Settings, effort: str | None = None, **kwargs):
    """messages.create with the configured model and effort (server-side fallback when enabled); returns the message."""
    kwargs = _kwargs(s, effort, kwargs)
    # Fallbacks need the beta endpoint; with them off we use the GA endpoint and send no beta header.
    if s.fallbacks:
        return client.beta.messages.create(betas=[FALLBACK_BETA], fallbacks="default", **kwargs)
    return client.messages.create(**kwargs)


def parse_response(client: anthropic.Anthropic, s: Settings, effort: str | None = None, **kwargs):
    """messages.parse with the configured model and effort; returns the full response (checked)."""
    kwargs = _kwargs(s, effort, kwargs)
    if s.fallbacks:
        resp = client.beta.messages.parse(betas=[FALLBACK_BETA], fallbacks="default", **kwargs)
    else:
        resp = client.messages.parse(**kwargs)
    # Always check stop_reason before reading output: a refusal or truncation has no usable JSON.
    if resp.stop_reason == "refusal":
        raise RuntimeError("model declined the request")
    if resp.stop_reason == "max_tokens" or resp.parsed_output is None:
        raise RuntimeError(f"no structured output (stop_reason={resp.stop_reason})")
    return resp


def parse(client: anthropic.Anthropic, s: Settings, effort: str | None = None, **kwargs):
    """messages.parse with the configured model and effort; returns the parsed output."""
    return parse_response(client, s, effort, **kwargs).parsed_output


class Summarizer:
    """Summarises one database row at a time. Tests replace it with a fake that has the same ``summarize`` method."""

    def __init__(self, settings: Settings, client: anthropic.Anthropic | None = None):
        """Build the cached system block once; ``client`` lets tests inject a mocked transport."""
        self.s = settings
        self.client = client or anthropic.Anthropic()
        self.system = [{"type": "text", "text": system_prompt(settings), "cache_control": {"type": "ephemeral"}}]
        self.model = summary_model(settings)

    def summarize(self, row) -> Summary:
        """Return a validated summary; relevance is clamped to 1-10 and listen_if cleared for non-podcasts."""
        out: Summary = parse(
            self.client, self.s,
            max_tokens=4000,
            system=self.system,
            output_format=self.model,
            messages=[{"role": "user", "content": _user_message(row, self.s.max_article_chars)}],
        )
        out.relevance = max(1, min(10, out.relevance))
        if row["source_type"] != "podcast":
            out.listen_if = ""
        return out


def summarize_pending(conn, settings: Settings, limit: int | None = None, summarizer=None) -> tuple[int, int]:
    """Summarise every queued item (up to ``limit``). Returns (succeeded, failed).

    Failures are recorded per item and never stop the loop. Only an authentication error aborts, because every
    later request would fail the same way.
    """
    rows = db.pending(conn, limit)
    if not rows:
        return 0, 0
    summ = summarizer or Summarizer(settings)
    ok = failed = 0
    for i, row in enumerate(rows, 1):
        try:
            result = summ.summarize(row)
            db.save_summary(conn, row["id"], result.model_dump())
            ok += 1
            log.info("[%d/%d] %s -> %s (%d)", i, len(rows), row["title"][:70], result.bucket, result.relevance)
        except anthropic.AuthenticationError:
            raise
        except anthropic.APIStatusError as e:
            db.mark_failed(conn, row["id"], f"API {e.status_code}: {e.message}")
            failed += 1
            log.warning("API error on %s: %s", row["id"], e)
        except Exception as e:  # noqa: BLE001
            db.mark_failed(conn, row["id"], f"{type(e).__name__}: {e}")
            failed += 1
            log.warning("failed on %s: %s", row["id"], e)
    return ok, failed


def resummarize(conn, settings: Settings, rows, summarizer=None) -> tuple[int, int]:
    """Re-summarise already summarised items (``reclassify``), e.g. after buckets were renamed. Returns (ok, failed).

    Unlike :func:`summarize_pending`, a failure leaves the item's existing summary in place instead of marking it
    failed, so a bad call never hides an item that was already in the briefing.
    """
    summ = summarizer or Summarizer(settings)
    ok = failed = 0
    for i, row in enumerate(rows, 1):
        try:
            result = summ.summarize(row)
            db.save_summary(conn, row["id"], result.model_dump())
            ok += 1
            log.info("[%d/%d] %s -> %s (%d)", i, len(rows), row["title"][:70], result.bucket, result.relevance)
        except anthropic.AuthenticationError:
            raise
        except Exception as e:  # noqa: BLE001
            failed += 1
            log.warning("kept the old summary of %s: %s", row["id"], e)
    return ok, failed
