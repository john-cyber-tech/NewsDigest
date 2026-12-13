# NewsDigest: how it works and where it stands

_Status as of 13 December 2026, version 0.3.0._

This document explains the design of NewsDigest: what each part does, why it was built that way, and what is
still open. For setup and day-to-day commands, see [README.md](README.md). For rules that Claude Code follows
when editing this repository, see [CLAUDE.md](CLAUDE.md).

## 1. Purpose

NewsDigest produces a personal daily briefing for a banking delivery and transformation lead in Ireland.
The jurisdiction focus is Ireland and the EU: Central Bank of Ireland, ECB/SSM, EBA, NCSC Ireland, DORA,
SEAR/IAF, PSD3/PSR and the AI Act. It can also draft a LinkedIn post from the same material.

It runs **on demand** (the owner's explicit requirement) and on a schedule (cron or GitHub Actions).

## 2. Current status

| Area | Status |
|---|---|
| Feed ingestion, dedup, storage | Built and tested offline. 20 feeds enabled and confirmed working on 12 Dec 2026; 4 disabled (no usable feed) |
| Per-item summaries | Built and tested offline (request shape checked against a mocked API) |
| Agentic stage: research agent, controller, verifier | **Built in 0.2.0** and tested offline with a scripted API conversation |
| Publish gate (only approved output is published) | Built and tested |
| Configurable buckets and focused briefings (`--focus`) | **Built in 0.3.0** and tested offline |
| Digest rendering (Markdown + HTML) and LinkedIn output | Built and tested; the digest now carries the verified editor's brief |
| Code documentation | Every module, class and function has a docstring; non-obvious logic has inline comments |
| Offline test suite | 29 tests, all passing, no network or API calls |
| **Live run against the Claude API and real feeds** | **Not done yet.** The build environment had no feed access and no API key |

### What to do first on a real machine

1. `python -m newsdigest verify`: confirm the feeds still parse.
2. `python -m newsdigest run --limit 10 --keep-undelivered --open`: a cheap preview run.
3. Read the newest `output/verification-*.md` file. Check three things:
   - Is the draft split into small enough claims?
   - Are the verdicts sensible?
   - How many drafts did it take to get approved?
4. Tune if needed: the prompts are `research_system()`, `writer_system()` and `verifier_system()` in
   `newsdigest/agents.py`, plus `summarize.system_prompt()`. The interests are in `config.toml`.
5. Try `--format linkedin` the same way.

## 3. Architecture

```
            ┌──────────── no LLM ────────────┐   ┌──────────────── LLM ─────────────────┐   ┌──── no LLM ────┐
feeds.json ─► fetch.py ─► db.py (SQLite)      ─► summarize.py ─► agents.py               ─► render.py
                                                 1 call/item     researcher                 linkedin.py
                                                                    │ ResearchBrief
                                                                    ▼
                                                                 controller ◄──┐
                                                                    │ draft    │ failed claims
                                                                    ▼          │
                                                                 verifier ─────┘
                                                                    │ all claims supported?
                                                                    ▼
                                                              publish / reject
```

`config.py` loads the profile, buckets and topics and validates them before anything runs. With `--focus`,
`focus.py` narrows the feeds `fetch.py` pulls and the stored items passed to `agents.py` and `render.py`.

Each stage is a separate module that can be tested without the others. `cli.py` wires them together.

### 3.1 Ingestion (`fetch.py`)

- Feeds are downloaded in parallel with httpx and parsed with feedparser.
- For `article` feeds, the full page is downloaded and trafilatura extracts the main text. If that fails, or
  the feed's own text is longer, the feed text is kept.
- Podcasts and advisories use the feed's show notes or description.
- An entry older than `lookback_days` the first time it's seen is stored as `skipped`, so it is never
  reconsidered.
- A failing feed is reported and skipped; it never stops the run.

### 3.2 Storage (`db.py`)

SQLite with two tables:

- `items`: one row per article, episode or advisory, deduplicated by canonical URL (lowercased host, no
  tracking parameters, no fragment). It holds the extracted text, summary JSON, relevance, bucket, and the
  delivered and read timestamps.
- `runs`: one row per run, with the trigger, counts, format, approval result and output paths. Older databases
  get the new `format` and `approved` columns automatically when opened.

### 3.3 Per-item summaries (`summarize.py`)

One structured-output request per new item, validated against a Pydantic schema. Each summary has bullets,
tags, a bucket, a 1–10 relevance score, the jurisdiction, an action, a deadline and, for podcasts, a
"Listen if…" line.

- The buckets come from `[[buckets]]` in `config.toml`. `summary_model()` builds the schema per run with the
  bucket field as an enum of the configured names, so the model can't return a bucket that doesn't exist.
- The system prompt holds only config: the profile, every interest (profile plus topics), the bucket
  descriptions and the topics' tags as preferred tags. It is identical for every item and served from the
  prompt cache. Editing config.toml changes it, which costs one cache write.
- `resummarize()` (the `reclassify` command) re-buckets stored items after a bucket edit. A failed call
  keeps the old summary instead of marking the item failed.
- Effort is `low`, because this is a classification and summary job.
- Failures are recorded per item and can be re-queued with `retry-failed`.

This module also holds the shared request helpers (`create`, `parse_response`, `parse`), so model, effort and
the refusal fallback are configured in one place.

### 3.4 Agentic stage (`agents.py`)

This is the 0.2.0 change. Three roles, each with its own conversation:

| Role | Gets | Tools | Returns |
|---|---|---|---|
| **Research agent** | Today's candidate items (at or above `min_relevance`), with their summaries | `read_item`, `search_archive`, plus `web_search` and `web_fetch` if enabled, then `submit_research` | `ResearchBrief`: selected items, themes, atomic facts each with a verbatim quote, and gaps it couldn't confirm |
| **Controller** (writer) | The research brief and the source list | none | `DigestBrief` (headline, overview, actions) or `LinkedInPost` (post, hashtags) |
| **Verifier agent** | **Only** the draft text, today's date and the source list | `read_item`, plus `web_fetch` if enabled, then `submit_verification` | `Verification`: every claim with a verdict (supported, unsupported, contradicted, unverifiable), the evidence and a correction |

**Control flow** (`produce()`):

1. The research agent returns a brief. Item ids it invents are dropped. If no items or facts remain, the run fails.
2. The controller writes a draft.
3. A **new** verifier conversation checks the draft.
4. If every claim is supported, and there was at least one claim, the draft is approved.
5. Otherwise only the failed claims, with evidence and corrections, are sent back into the controller's own
   conversation. It revises the draft and step 3 repeats with another fresh verifier.
6. After `max_revisions` revisions without approval, the outcome is **rejected**.

**Publish gate** (`cli._produce()`):

- **Approved:** the output is written and `latest.*` is refreshed. For a digest, the items are marked delivered.
- **Rejected:** the draft goes to `output/rejected/`, nothing is published, items stay undelivered, and the
  command exits with code 3.
- **Every run** writes `output/verification-<format>-<date-time>.md` as an audit trail.

### 3.5 Focused briefings (`focus.py`)

`--focus <topic> [<topic> ...]` narrows a run to named topics from `[topics.<key>]`. Combining several
topics takes their union. A `Focus` decides three things, each tested on its own:

- **Which feeds to fetch:** the topics' `categories` and `feeds`. If any chosen topic names neither (it
  matches by bucket or tag only), every feed is fetched.
- **Which stored items to include:** items from those sources, in those buckets, or with a matching tag.
  Tags match on whole words, ignoring case, spaces, hyphens and plurals, so "ai" doesn't match "email".
- **The focus note:** given to the researcher and the writer in their user turns. It is never put in a
  system prompt, so the cache keeps working, and never shown to the verifier, which checks facts only.

A focused run marks only its own items delivered and writes `digest-<focus>-<date>.*` / `latest-<focus>.*`.
Relevance is not re-scored per focus (see section 4).

### 3.6 Delivery (`render.py`, `linkedin.py`)

- **Digest:** an approved editor's brief, with a "fact-checked: N claims" note, followed by Must read,
  Deadlines spotted, one section per configured bucket (config order, Other last, colours from config),
  Podcasts and Also seen. An item whose stored bucket no longer exists is shown under Other. The HTML is a
  single self-contained file.
- **LinkedIn:** a text file and an HTML page with a copy button and the source links. The app never posts
  anything.

## 4. Design decisions and why

| Decision | Reason |
|---|---|
| The verifier gets a fresh context every round and never sees the research brief or the writer's conversation | Independence. A checker that reads the writer's notes tends to accept the writer's interpretation. A fresh verifier for each revision is also not anchored by its earlier verdicts |
| The researcher must quote evidence word for word | Turns "the summary said so" into "the source says so", and gives the writer only facts that can be checked |
| The research agent re-reads full text instead of trusting the per-item summaries | Summaries are produced at low effort and can be wrong; the brief must come from the source |
| Approval requires **every** claim supported, and an empty check counts as a failure | "Every fact correct" is the owner's requirement; a verifier that finds no claims hasn't checked anything |
| Agents submit results through a "submit" tool with a strict schema | Agents need other tools in the same conversation. A strict tool schema gives validated JSON, and forced tool choice isn't available on Claude Opus 5.5 |
| Manual tool loop (`run_agent`) instead of the SDK tool runner | Keeps the refusal-fallback beta, handles `pause_turn` and the container id used by web tools, validates the submit call, and is easy to test with a scripted mock transport |
| Messages API run from our own code rather than Claude Managed Agents | Fits the local SQLite store, offline tests and GitHub Actions schedule. Managed Agents remains an option: Anthropic would host the loop and a sandbox, but it's in beta, bills session runtime and would need the database mounted |
| Effort: researcher `low`, writer and verifier `medium` | Research is mostly reading and selecting; writing and claim checking benefit from more care. All three can be changed in `config.toml` |
| System prompts contain no per-run data and are prompt-cached | Dates, titles and items change every run; keeping them in the user turn keeps the cache working |
| Buckets and topics live in `config.toml`, validated at startup | The owner wants to edit them without touching code. Validation turns a typo into a clear error (exit 2) instead of an empty briefing |
| A focus filters items; it doesn't re-score them | Scoring once against every interest (profile plus all topics) means a focused run costs nothing extra beyond summarising new items. Re-scoring per focus would cost a full run each time. Revisit if focused briefings rank badly |
| Topics match on source, bucket and tag | Sources alone would miss a ransomware story on a fintech feed. Buckets alone can't express payments, which crosses buckets. Tags fill that gap, and the topics' tags are offered to the summariser so its tags line up |
| A focused run marks only its own items delivered | Everything else still reaches the next full briefing |
| A rejected digest leaves items undelivered | The next run gets another chance to cover them; nothing unverified reaches the reader |

## 5. Known gaps and limitations

- **Never run live.** The prompts, claim splitting, verdict quality and cost per run still need checking on
  real data (see "What to do first" above).
- **Scope of the fact check.** The verifier checks only the text the controller wrote: the editor's brief or
  the post. The bullets on each item card come from `summarize.py` and are not fact-checked. Extending the
  check to them is possible but costs noticeably more per run.
- **Web tools** (`web_search_20260318`, `web_fetch_20260318`) are on by default. If they aren't enabled for
  the Console organisation the agentic stage fails; set `[agents] web_tools = false`.
- **The verifier can only check what it can read.** Paywalled pages and podcasts with only show notes leave
  claims `unverifiable`, which blocks approval. The researcher is told to avoid facts it can't quote.
- **`render` now calls the API.** It runs the agentic stage, so a weekly roll-up costs money. It never marks
  items delivered.
- Read state is set only from the CLI (`mark-read`); the static HTML can't write back.
- Per-item summaries run one at a time. That's fine at around 100 items a day; for more, consider the
  Message Batches API or a small thread pool.
- GitHub Actions commits `newsdigest.db` and `output/` back to the repository, which only suits a private repo.
- The sample briefing in `samples/` predates 0.2.0 and has no editor's brief section.
- Tags are written by the model, so tag matching for topics is only as consistent as the model's tagging.
  Offering topic tags as preferred tags helps; check a few focused briefings for misses.
- Items summarised before 0.3.0 were scored without the topics' extra interests. `reclassify --all
  --last-days N` re-scores them if needed (API calls).

## 6. Code documentation conventions

- Every module opens with a docstring saying what it does, where it sits in the pipeline and any important
  rules. Examples: whether it calls the API, and that only approved output may be published.
- Every public class and function has a docstring describing behaviour, return values and failure modes.
- Inline comments explain the reasons behind non-obvious choices, such as API constraints, caching rules and
  context isolation. They don't restate what the code says.
- Every test has a one-line docstring saying what it proves.

## 7. Change log

### 0.3.0 (13 December 2026)

- Buckets are now configured in `config.toml` (`[[buckets]]`: name, description, colour). The summary schema,
  the prompt, section order and card colours all follow the config. "Other" is always last.
- Named topics (`[topics.<key>]`: categories, feeds, buckets, tags, interests) and `--focus` on `run` and
  `render`, for one topic or a combination. New module `newsdigest/focus.py`.
- Starter topics: cyber, regulatory, payments, delivery, ai.
- New commands: `topics` (list and check) and `reclassify` (re-bucket stored items after a bucket edit).
- Config validation at startup. Config errors and unknown topics exit with code 2.
- Focused output files: `digest-<focus>-<date>.*`, `latest-<focus>.*`, `linkedin-<focus>-<date>.*`.
- `/digest` routes topic names to `--focus`. The GitHub Actions workflow has a `focus` input.
- Tests grew from 17 to 29 (`tests/test_focus.py`).

### 0.2.0 (12 December 2026)

- Added the agentic stage (`newsdigest/agents.py`): research agent, controller and independent verifier,
  with revision rounds and a publish gate.
- Digest: added a verified editor's brief at the top. LinkedIn: the post is now researched and fact-checked;
  the old single-call draft was removed.
- New `[agents]` section in `config.toml`. New `runs.format` and `runs.approved` columns (migrated
  automatically).
- New outputs: `output/verification-*.md` and `output/rejected/`. Exit code 3 when nothing is published.
- GitHub Actions saves state and uploads reports even when a draft is rejected. `/digest` reports rejections.
- Docstrings and comments added throughout. Tests grew from 10 to 17.

### 0.1.0

- Feed ingestion, SQLite dedup, per-item structured summaries, Markdown/HTML digest, single-call LinkedIn
  draft, `verify`, `render`, `stats`, `retry-failed`, `mark-read`, `export-opml`, GitHub Actions schedule.
