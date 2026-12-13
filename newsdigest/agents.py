"""Agentic stage: researcher -> controller (writer) -> independent verifier.

The controller is this module's `produce()`. It runs three roles, each in its own conversation:

1. Researcher (tool-using agent): reads the day's summarised items, opens full text, optionally searches the web,
   and returns a ResearchBrief: selected items, themes and atomic facts, each with a verbatim evidence quote.
2. Writer (the controller's own model turn): writes the digest brief or the LinkedIn post from the brief only.
3. Verifier (tool-using agent, fresh context every round): sees only the draft text, today's date and the list of
   sources. It never sees the researcher's notes or the writer's conversation. It splits the draft into claims and
   checks each one against source text.

The draft is approved only when every claim the verifier finds is "supported". Otherwise the failed checks go back
to the writer (same writer conversation) for a revision, and a new verifier checks the revision from scratch.
After `max_revisions` failed rounds the outcome is rejected and nothing is published.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Callable, Literal

import anthropic
from pydantic import BaseModel, Field, ValidationError

from .config import Settings
from .linkedin import LinkedInPost
from .render import Entry
from .summarize import create, parse_response

if TYPE_CHECKING:  # type hints only
    from .focus import Focus

log = logging.getLogger(__name__)

# Anthropic server tools (run on Anthropic's side; no handler here). max_uses caps cost per agent run.
# web_fetch can only open URLs that already appear in the conversation, so it can't wander off-source.
WEB_SEARCH = {"type": "web_search_20260318", "name": "web_search", "max_uses": 5}
WEB_FETCH = {"type": "web_fetch_20260318", "name": "web_fetch", "max_uses": 10}
Format = Literal["digest", "linkedin"]


class AgentError(RuntimeError):
    """An agent could not produce a usable result (refusal, truncation, no submit, empty research)."""


# ---------------- Schemas passed between agents ----------------

class Fact(BaseModel):
    """One atomic fact the writer may use, with the verbatim quote that backs it."""

    id: str = Field(description="Short id, F1, F2, ...")
    statement: str = Field(description="One atomic, checkable fact in plain words")
    item_id: str = Field(description="Id of the stored item it comes from, or empty string for a web source")
    source_url: str = Field(description="URL of the source the evidence was read from")
    evidence: str = Field(description="Verbatim quote from the source text that states the fact")


class ResearchBrief(BaseModel):
    """Researcher -> controller hand-off. Never shown to the verifier."""

    selected_item_ids: list[str] = Field(description="Items the writer should cover, most important first")
    themes: list[str] = Field(description="1-3 themes that connect the selected items")
    facts: list[Fact]
    gaps: list[str] = Field(description="Things that looked important but could not be confirmed from a source")


class DigestBrief(BaseModel):
    """Controller output in digest mode: the editor's brief rendered above the item cards."""

    headline: str = Field(description="One line on what matters most today")
    overview: list[str] = Field(description="2-4 short paragraphs for the top of the briefing")
    actions: list[str] = Field(description="0-5 concrete actions or deadlines for the reader, each naming its source")


class ClaimCheck(BaseModel):
    """The verifier's verdict on one claim in the draft."""

    claim: str = Field(description="The claim, quoted or closely paraphrased from the draft")
    verdict: Literal["supported", "unsupported", "contradicted", "unverifiable"]
    source: str = Field(description="Item id or URL checked")
    evidence: str = Field(description="Verbatim quote from the source, or empty string if none found")
    correction: str = Field(description="What the draft should say instead, or empty string if supported")


class Verification(BaseModel):
    """Verifier -> controller hand-off: every claim found in the draft with its verdict."""

    claims: list[ClaimCheck]
    summary: str = Field(description="One or two sentences on the overall result")


@dataclass
class Outcome:
    """Result of :func:`produce`: the last draft, whether it was approved, and the full audit trail."""

    fmt: Format
    approved: bool
    draft: DigestBrief | LinkedInPost
    entries: list[Entry]
    research: ResearchBrief
    checks: list[Verification] = field(default_factory=list)
    rounds: int = 0

    @property
    def final_check(self) -> Verification:
        """The verification of the last draft (the one that decides approval)."""
        return self.checks[-1]


def failed_claims(v: Verification) -> list[ClaimCheck]:
    """Claims with any verdict other than supported (unsupported, contradicted, unverifiable)."""
    return [c for c in v.claims if c.verdict != "supported"]


def is_approved(v: Verification) -> bool:
    """The publish gate: at least one claim checked and every claim supported."""
    # A verifier that found no claims at all has not checked anything.
    return bool(v.claims) and not failed_claims(v)


# ---------------- Generic tool loop ----------------

def _submit_tool(name: str, description: str, model: type[BaseModel]) -> dict:
    """A "submit" tool whose input schema is the Pydantic model; calling it ends the agent's run.

    Agents return their result through a tool (not structured output) because they also need other tools in the
    same conversation. ``strict`` makes the API validate the arguments against the schema.
    """
    return {"name": name, "description": description, "strict": True,
            "input_schema": anthropic.transform_schema(model)}


def run_agent(client, s: Settings, *, role: str, system: str, user: str, tools: list[dict],
              handlers: dict[str, Callable[[dict], str]], submit: str, schema: type[BaseModel],
              effort: str):
    """Run one agent in its own conversation until it calls the `submit` tool; return the validated input.

    Manual tool loop (rather than the SDK tool runner) so we can keep the fallback beta, handle the submit tool,
    resume ``pause_turn``, carry the code-execution container id that the web tools use, and nudge the model when it
    stops without submitting. Every agent call starts from a brand-new message list: no context is shared.
    """
    messages: list[dict] = [{"role": "user", "content": user}]
    sys_blocks = [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}]
    container = None
    nudges = 0
    usage = [0, 0]
    max_turns = s.max_agent_turns
    # Two turns beyond the budget so the agent can still submit after being told to wrap up.
    for turn in range(1, max_turns + 3):
        # Once a response names a container, every later request must send it back or server tools lose state.
        extra = {"container": container} if container else {}
        resp = create(client, s, effort, max_tokens=16000, system=sys_blocks, tools=tools,
                      messages=messages, cache_control={"type": "ephemeral"}, **extra)
        usage[0] += resp.usage.input_tokens or 0
        usage[1] += resp.usage.output_tokens or 0
        if getattr(resp, "container", None):
            container = resp.container.id
        # Append the content unchanged (thinking blocks included): editing history invalidates them on Opus 5.5.
        messages.append({"role": "assistant", "content": resp.content})
        if resp.stop_reason == "refusal":
            raise AgentError(f"{role}: the model declined the request")
        if resp.stop_reason == "max_tokens":
            raise AgentError(f"{role}: response hit max_tokens")
        if resp.stop_reason == "pause_turn":  # server tool loop paused; resend unchanged to continue
            continue
        calls = [b for b in resp.content if b.type == "tool_use"]
        if not calls:
            # Tool choice can't be forced on Opus 5.5, so remind it (twice at most) to use the submit tool.
            nudges += 1
            if nudges > 2:
                raise AgentError(f"{role}: finished without calling {submit}")
            messages.append({"role": "user", "content": f"Call the {submit} tool with your result."})
            continue
        # All tool results for one turn go back together in a single user message.
        results, submitted = [], None
        for b in calls:
            if b.name == submit:
                try:
                    submitted = schema.model_validate(b.input)
                    results.append({"type": "tool_result", "tool_use_id": b.id, "content": "received"})
                except ValidationError as e:
                    results.append({"type": "tool_result", "tool_use_id": b.id, "is_error": True,
                                    "content": f"Invalid result, fix and resubmit: {e}"})
                continue
            try:
                if b.name not in handlers:
                    raise LookupError(f"unknown tool {b.name}")
                out = handlers[b.name](b.input)
                results.append({"type": "tool_result", "tool_use_id": b.id, "content": out})
            except Exception as e:  # noqa: BLE001 - tool errors go back to the model
                results.append({"type": "tool_result", "tool_use_id": b.id, "is_error": True,
                                "content": f"{type(e).__name__}: {e}"})
        if submitted is not None:
            log.info("%s done in %d turn(s), %d in / %d out tokens", role, turn, *usage)
            return submitted
        if turn >= max_turns:
            results.append({"type": "text", "text": f"Turn budget reached. Call {submit} now with what you have."})
        messages.append({"role": "user", "content": results})
    raise AgentError(f"{role}: no result after {max_turns} turns")


# ---------------- Local tools over the database ----------------

def _db_tools(conn, s: Settings) -> tuple[list[dict], dict]:
    """Local tools over the SQLite store: their definitions and the Python functions that answer them."""
    def read_item(inp: dict) -> str:
        """Full stored text of one item. Raises KeyError for an unknown id (reported to the model as an error)."""
        row = conn.execute("SELECT * FROM items WHERE id=?", (inp["item_id"],)).fetchone()
        if row is None:
            raise KeyError(f"no item with id {inp['item_id']}")
        text = (row["content"] or "").strip() or "(no body text stored; only the title is available)"
        if len(text) > s.max_article_chars:
            text = text[: s.max_article_chars] + "\n[... truncated ...]"
        return (f"<item id=\"{row['id']}\">\n<title>{row['title']}</title>\n<source>{row['feed_name']}</source>\n"
                f"<url>{row['url']}</url>\n<published>{row['published_at']}</published>\n<text>\n{text}\n</text>\n</item>")

    def search_archive(inp: dict) -> str:
        """Keyword search over earlier summarised items; parameterised SQL, at most 15 results."""
        q = f"%{inp['query']}%"
        rows = conn.execute(
            "SELECT id, title, feed_name, published_at, url FROM items WHERE status='summarized' "
            "AND (title LIKE ? OR content LIKE ?) ORDER BY published_at DESC LIMIT 15", (q, q)).fetchall()
        return json.dumps([dict(r) for r in rows]) if rows else "no matches"

    tools = [
        {"name": "read_item", "strict": True,
         "description": "Return the full stored text of one item (article body, show notes or advisory) by its id.",
         "input_schema": {"type": "object", "properties": {"item_id": {"type": "string"}},
                          "required": ["item_id"], "additionalProperties": False}},
        {"name": "search_archive", "strict": True,
         "description": "Search earlier stored items by keyword in title or text. Returns ids, titles, dates and URLs.",
         "input_schema": {"type": "object", "properties": {"query": {"type": "string"}},
                          "required": ["query"], "additionalProperties": False}},
    ]
    return tools, {"read_item": read_item, "search_archive": search_archive}


# ---------------- Prompts (stable text only; per-run data goes in the user turn) ----------------

def _profile(s: Settings) -> str:
    """Reader profile paragraph shared by the researcher and digest-writer prompts."""
    interests = "\n".join(f"- {i}" for i in s.all_interests())
    return (f"The reader is a {s.role} focused on {', '.join(s.jurisdictions)}. "
            f"Items outside these jurisdictions matter when they show a pattern peers will face.\n\nReader interests:\n{interests}")


def research_system(s: Settings) -> str:
    """Researcher system prompt (profile only, so it caches across runs)."""
    return f"""You are the research agent for a daily banking news briefing. {_profile(s)}

You get today's candidate items, each already summarised. Your job is to pick what the writer should cover and to
gather the facts the writer may use, each backed by a verbatim quote from a source.

- Open every item you select with read_item. Summaries can be wrong; facts come from the full text, not the summary.
- Use search_archive for earlier coverage of the same topic when it adds useful context.
- Use web_search or web_fetch (if available) only to confirm or complete a fact from a selected item, such as an
  official deadline or the regulator's own page. Prefer primary sources: regulators, the bank's own release.
- Each fact is one atomic statement (who, what, when, how much). The evidence must be copied exactly from the
  source text you read, not paraphrased. If you cannot find a quote, leave the fact out and list it under gaps.
- Collect only facts the writer is likely to need: around 3-6 per selected item.
Finish by calling submit_research."""


def writer_system(s: Settings, fmt: Format) -> str:
    """Controller/writer system prompt for the chosen format."""
    common = """Use only facts in the research brief. Don't add numbers, dates, names, quotes or characterisations that
the brief's facts and evidence don't state, and don't make a proposal sound final or a consultation sound like a
rule. When the evidence hedges, hedge too. If a fact checker later reports problems, fix or remove each flagged
claim and change nothing else."""
    if fmt == "linkedin":
        return f"""You draft LinkedIn posts for a {s.role} working in {", ".join(s.jurisdictions)}.
Write one post they could publish under their own name, from the research brief you are given.

- Connect 2-3 items to one clear takeaway for peers in banking delivery. Leave the rest out.
- First person, plain professional voice. Open with a concrete line, not a cliché. Short paragraphs, 120-250 words.
- Name the regulator, bank or source for each point so readers can find it. No links: the author adds them.
- Personal view only: nothing that sounds like it speaks for an employer or reveals internal work. No legal advice.
- No emoji, no hype ("game-changer", "exciting times"), no "In today's fast-paced world".
- You may end with one genuine question to invite discussion.
- hashtags: 3-5 specific ones (e.g. DORA, CoreBanking, CentralBankOfIreland), no generic ones like Innovation.
{common}"""
    return f"""You write the editor's brief at the top of a daily news briefing. {_profile(s)}

The item cards follow below your brief, so don't repeat every item. Tell the reader what matters today and why.
- headline: one plain line, no hype.
- overview: 2-4 short paragraphs connecting the most important items to the reader's work. Name the regulator,
  bank or source for every point.
- actions: up to 5 concrete actions or deadlines, each naming its source; empty if none.
{common}"""


def verifier_system() -> str:
    """Verifier system prompt. Deliberately holds nothing about the reader or the writer's intent."""
    return """You are an independent fact checker. You did not write the draft you are given and you have no notes
from the people who did. Your only evidence is source text you read yourself.

1. Split the draft into atomic factual claims: who did what, names of bodies and documents, numbers, dates,
   deadlines, status (proposed, consulting, final, in force), quotes and how a source is characterised.
   Opinions, the author's own takeaways, questions and hashtags are not claims; skip them.
2. For each claim, read the source with read_item (by item id) or web_fetch (by URL), and look for text that states it.
3. Verdicts:
   - supported: the source states it; fair paraphrase is fine.
   - contradicted: the source says something different (wrong date, number, name or status).
   - unsupported: the source doesn't say it, or the draft is stronger or more specific than the source.
   - unverifiable: you could not read a source that would settle it.
   Quote the evidence verbatim. For anything not supported, give the correction or say it should be removed.
4. Check every claim, not a sample. Relative dates ("next month", "this week") are judged against today's date.
Finish by calling submit_verification."""


# ---------------- Per-run user turns ----------------

def _candidates(entries: list[Entry]) -> str:
    """Candidate items for the researcher: id, metadata and the per-item summary (not the full text)."""
    out = []
    for e in entries:
        s = e.s
        out.append(f"<item id=\"{e.id}\">\n<title>{e.title}</title>\n<source>{e.feed} ({e.source_type})</source>\n"
                   f"<published>{e.published}</published>\n<url>{e.url}</url>\n<bucket>{s['bucket']}</bucket>\n"
                   f"<relevance>{s['relevance']}</relevance>\n<summary>\n" + "\n".join(f"- {b}" for b in s["bullets"])
                   + "\n</summary>\n" + (f"<deadline>{s['deadline']}</deadline>\n" if s.get("deadline") else "") + "</item>")
    return "\n".join(out)


def _focus_note(focus: Focus | None) -> str:
    """The focus paragraph for a ``--focus`` run (empty otherwise). Goes in user turns, never the cached system prompts."""
    return f"\n\n<focus>\n{focus.prompt()}\n</focus>" if focus else ""


def _research_task(fmt: Format, entries: list[Entry], when: datetime, focus: Focus | None = None) -> str:
    """Researcher's user turn: today's date, the goal for this format, any focus and the candidates."""
    goal = ("Select the 2-4 items that would make the strongest LinkedIn post for this reader, connected by one takeaway."
            if fmt == "linkedin" else
            "Select up to 8 items that matter most today for the editor's brief at the top of the briefing.")
    return f"Today is {when:%A %d %B %Y}. {goal}{_focus_note(focus)}\n\nCandidate items:\n\n{_candidates(entries)}"


def _sources(entries: list[Entry], brief: ResearchBrief) -> str:
    """Source list (item ids, titles, URLs, plus any web URLs). The only research output the verifier sees."""
    by_id = {e.id: e for e in entries}
    lines = [f"- item_id {i}: {by_id[i].title} ({by_id[i].feed}) {by_id[i].url}" for i in brief.selected_item_ids if i in by_id]
    lines += sorted({f"- web: {f.source_url}" for f in brief.facts if not f.item_id and f.source_url})
    return "\n".join(lines)


def _writer_task(fmt: Format, brief: ResearchBrief, entries: list[Entry], when: datetime,
                 focus: Focus | None = None) -> str:
    """Controller's first user turn: any focus, the source list and the full research brief as JSON."""
    what = "the LinkedIn post" if fmt == "linkedin" else "the editor's brief"
    return (f"Today is {when:%A %d %B %Y}. Write {what} from this research brief.{_focus_note(focus)}\n\n"
            f"<sources>\n{_sources(entries, brief)}\n</sources>\n\n<research_brief>\n{brief.model_dump_json(indent=1)}\n</research_brief>")


def draft_text(fmt: Format, draft) -> str:
    """Plain-text form of a draft: what the verifier checks and what a rejected run saves."""
    if fmt == "linkedin":
        return draft.post.strip() + "\n\n" + " ".join(f"#{h}" for h in draft.hashtags)
    parts = [draft.headline, "", *draft.overview]
    if draft.actions:
        parts += ["", "Actions:", *(f"- {a}" for a in draft.actions)]
    return "\n".join(parts)


def _verify_task(fmt: Format, text: str, sources: str, when: datetime) -> str:
    """Verifier's only user turn: today's date, the sources and the draft. Nothing else."""
    kind = "LinkedIn post" if fmt == "linkedin" else "briefing summary"
    return (f"Today is {when:%A %d %B %Y}. Check every factual claim in this {kind}.\n\n"
            f"<sources_cited_by_author>\n{sources}\n</sources_cited_by_author>\n\n<draft>\n{text}\n</draft>")


def _revision_request(v: Verification) -> str:
    """Controller's follow-up turn after a failed check: only the failed claims, with evidence and corrections."""
    lines = [f"- [{c.verdict}] {c.claim}\n  source: {c.source}\n  evidence: {c.evidence or '(none)'}\n"
             f"  correction: {c.correction or '(remove)'}" for c in failed_claims(v)]
    return ("An independent fact check found these problems. Fix or remove each one, keep everything else as it is, "
            "and return the full revised draft.\n\n" + "\n".join(lines))


# ---------------- Controller ----------------

def _verify(client, s: Settings, conn, fmt: Format, text: str, sources: str, when: datetime) -> Verification:
    """A brand-new verifier conversation every time: no shared context with the researcher or writer."""
    tools, handlers = _db_tools(conn, s)
    tools = [t for t in tools if t["name"] == "read_item"]  # no archive search: check against sources only
    if s.web_tools:
        tools.append(WEB_FETCH)
    tools.append(_submit_tool("submit_verification", "Submit the claim-by-claim fact check.", Verification))
    return run_agent(client, s, role="verifier", system=verifier_system(), user=_verify_task(fmt, text, sources, when),
                     tools=tools, handlers={"read_item": handlers["read_item"]}, submit="submit_verification",
                     schema=Verification, effort=s.verifier_effort)


def research(client, s: Settings, conn, fmt: Format, entries: list[Entry], when: datetime,
             focus: Focus | None = None) -> ResearchBrief:
    """Run the researcher. Drops any selected id that isn't a candidate; fails if nothing usable remains."""
    tools, handlers = _db_tools(conn, s)
    if s.web_tools:
        tools += [WEB_SEARCH, WEB_FETCH]
    tools.append(_submit_tool("submit_research", "Submit the research brief for the writer.", ResearchBrief))
    brief = run_agent(client, s, role="researcher", system=research_system(s), user=_research_task(fmt, entries, when, focus),
                      tools=tools, handlers=handlers, submit="submit_research", schema=ResearchBrief,
                      effort=s.research_effort)
    known = {e.id for e in entries}
    brief.selected_item_ids = [i for i in brief.selected_item_ids if i in known]
    if not brief.selected_item_ids or not brief.facts:
        raise AgentError("researcher returned no usable items or facts")
    return brief


def pick(rows, s: Settings) -> list[Entry]:
    """Candidates for the researcher: items at or above min_relevance, best first, at most top_n."""
    entries = [Entry.from_row(r) for r in rows]
    entries = [e for e in entries if e.s["relevance"] >= s.min_relevance]
    entries.sort(key=lambda e: (e.s["relevance"], e.published), reverse=True)
    return entries[: s.top_n]


def produce(fmt: Format, rows, conn, s: Settings, when: datetime, client: anthropic.Anthropic | None = None,
            focus: Focus | None = None) -> Outcome | None:
    """The controller. Research, write, verify, revise. Returns None when nothing is relevant enough to write about.

    ``focus`` (a :class:`newsdigest.focus.Focus`) steers the researcher and writer; the caller has already narrowed
    ``rows`` to it. The verifier never sees the focus: it checks facts, not editorial choices.

    The returned Outcome is approved only if the last verification passed :func:`is_approved`. Publishing is the
    caller's job (cli._produce), and it must check ``Outcome.approved`` first.
    """
    entries = pick(rows, s)
    if not entries:
        return None
    client = client or anthropic.Anthropic()

    log.info("researcher: %d candidate items", len(entries))
    brief = research(client, s, conn, fmt, entries, when, focus)
    log.info("researcher: %d items selected, %d facts, %d gaps", len(brief.selected_item_ids), len(brief.facts), len(brief.gaps))

    schema = LinkedInPost if fmt == "linkedin" else DigestBrief
    writer_sys = [{"type": "text", "text": writer_system(s, fmt), "cache_control": {"type": "ephemeral"}}]
    convo: list[dict] = [{"role": "user", "content": _writer_task(fmt, brief, entries, when, focus)}]
    sources = _sources(entries, brief)
    selected = [e for e in entries if e.id in set(brief.selected_item_ids)]
    outcome = None

    # Round 1 is the first draft; each extra round is a revision. max_revisions=2 means at most 3 drafts.
    for rnd in range(1, s.max_revisions + 2):
        resp = parse_response(client, s, s.writer_effort, max_tokens=8000, system=writer_sys,
                              output_format=schema, messages=convo)
        convo.append({"role": "assistant", "content": resp.content})  # writer keeps its history for revisions
        draft = resp.parsed_output
        if fmt == "linkedin":
            draft.hashtags = [h.strip().lstrip("#").replace(" ", "") for h in draft.hashtags if h.strip()]
        log.info("controller: draft %d written; sending to verifier", rnd)

        # A new verifier every round, so it judges the revision without being anchored by its earlier verdicts.
        check = _verify(client, s, conn, fmt, draft_text(fmt, draft), sources, when)
        bad = failed_claims(check)
        log.info("verifier: %d claims, %d not supported", len(check.claims), len(bad))
        if outcome is None:
            outcome = Outcome(fmt, False, draft, selected, brief)
        outcome.draft, outcome.rounds = draft, rnd
        outcome.checks.append(check)
        if is_approved(check):
            outcome.approved = True
            return outcome
        if rnd > s.max_revisions:
            break
        if not check.claims:
            convo.append({"role": "user", "content": "The fact checker found no checkable claims. Name the source for every point and resubmit."})
        else:
            convo.append({"role": "user", "content": _revision_request(check)})
    return outcome


# ---------------- Report ----------------

def report_markdown(o: Outcome, when: datetime) -> str:
    """Audit report: every verification round claim by claim, then the research brief and its gaps."""
    status = "APPROVED" if o.approved else "REJECTED"
    L = [f"# Verification report, {when:%Y-%m-%d %H:%M}", "",
         f"**{status}** after {o.rounds} draft(s). Format: {o.fmt}.", ""]
    for n, v in enumerate(o.checks, 1):
        L += [f"## Check {n}: {len(v.claims) - len(failed_claims(v))}/{len(v.claims)} claims supported", "", v.summary, ""]
        for c in v.claims:
            L.append(f"- **{c.verdict}**: {c.claim}")
            if c.evidence:
                L.append(f"  > {c.evidence}")
            L.append(f"  _source: {c.source}_" + (f" · correction: {c.correction}" if c.correction else ""))
        L.append("")
    L += ["## Research brief", "", f"Themes: {'; '.join(o.research.themes)}", ""]
    L += [f"- {f.id}: {f.statement} ({f.item_id or f.source_url})" for f in o.research.facts]
    if o.research.gaps:
        L += ["", "Gaps:", *(f"- {g}" for g in o.research.gaps)]
    return "\n".join(L) + "\n"


def write_report(o: Outcome, out_dir, when: datetime):
    """Write output/verification-<format>-<date-time>.md (written for approved and rejected runs alike)."""
    out_dir.mkdir(parents=True, exist_ok=True)
    p = out_dir / f"verification-{o.fmt}-{when:%Y-%m-%d-%H%M}.md"
    p.write_text(report_markdown(o, when))
    return p
