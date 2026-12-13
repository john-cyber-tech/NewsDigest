# CLAUDE.md: NewsDigest

Guidance for Claude Code when working in this repository. Read this first, then `README.md` for the user-facing docs
and `EXPLANATORY.md` for the design rationale, current status and change log (keep it current when behaviour changes).

## What this is

A personal news digest for a **banking delivery and transformation lead in Ireland**. It pulls RSS/Atom feeds,
podcast feeds and official advisories, extracts clean text, deduplicates in SQLite, summarises each new item with
the Claude API (structured JSON), then runs an agentic stage (researcher → controller → independent verifier)
that writes a fact-checked editor's brief or LinkedIn post, and writes the briefing as Markdown and static HTML.
Nothing LLM-written is published unless the verifier finds every factual claim supported by a source.

Jurisdiction focus is **Ireland / EU** (Central Bank of Ireland, ECB/SSM, EBA, NCSC Ireland, DORA, SEAR/IAF, PSD3/PSR,
AI Act). UK/US sources stay in only when they show a pattern peers will face.

It must work **on demand** (the owner asked for this explicitly) as well as on a schedule.

## Commands

```bash
python -m venv .venv && source .venv/bin/activate && pip install -r requirements.txt
ant auth login                         # or: export ANTHROPIC_API_KEY=...

python -m newsdigest run --open        # on demand: fetch → summarise → research/write/verify → render → open HTML
python -m newsdigest run --only cyber podcast   # filter by feed name / category / source_type
python -m newsdigest run --focus cyber regulatory   # focused briefing on topics from config.toml (union)
python -m newsdigest topics            # list/check buckets and topics
python -m newsdigest reclassify [--dry-run]     # re-bucket stored items after editing [[buckets]] (API calls)
python -m newsdigest run --no-llm      # fetch + store only (no API spend)
python -m newsdigest run --limit 10    # cap API calls this run
python -m newsdigest run --keep-undelivered     # preview without marking items delivered
python -m newsdigest verify [--all]    # check every feed URL parses; flags stale feeds
python -m newsdigest render --last-days 7       # rebuild from stored summaries (weekly roll-up; runs the agents, API calls)
python -m newsdigest run --format linkedin      # fact-checked LinkedIn post draft instead of the digest (also on render)
python -m newsdigest stats | retry-failed | mark-read --all | export-opml
python -m pytest -q                    # offline tests (29), no network, no API calls
```

Exit codes: 0 ok, 1 `verify` found a broken feed, 2 bad options / unknown topic / config problem, 3 agentic stage failed or draft rejected (nothing published).

`./digest.sh` wraps `run` and activates `.venv`. `/digest [filter]` is a Claude Code slash command in
`.claude/commands/digest.md`. `.github/workflows/digest.yml` runs weekdays 06:15 UTC and on `workflow_dispatch`.

## Layout

| Path | Role |
|---|---|
| `newsdigest/config.py` | Loads `config.toml` (profile, digest, llm, agents, `[[buckets]]`, `[topics.*]`) and `feeds.json` into dataclasses. `validate()` checks topics against buckets and feed categories/names (raises `ConfigError`, exit 2). `Settings.all_interests()` = profile + topic interests (used for scoring). Relative paths resolve against the config file's folder. |
| `newsdigest/focus.py` | `--focus`: `resolve()` unions topics into a `Focus` that picks feeds to fetch, selects stored items (by category/feed, bucket or whole-word tag match) and gives the researcher/writer a focus note (user turn only; never the verifier). |
| `newsdigest/db.py` | SQLite schema + helpers. `items` (dedup by `canonical_url`, `source_type` in article/podcast/advisory, `status` new/summarized/failed/skipped, `summary_json`, `relevance`, `bucket`, `delivered_at`, `read_at`) and `runs` (trigger, counts, output paths). WAL mode, 30 s busy timeout. |
| `newsdigest/fetch.py` | httpx + feedparser ingestion in a thread pool (one SQLite connection per worker). Articles: full page via trafilatura, falling back to feed text. Podcasts/advisories: feed show notes only. Items older than `lookback_days` are stored as `skipped`. Also `verify()`. |
| `newsdigest/summarize.py` | `Summary` Pydantic schema (`summary_model()` narrows `bucket` to the configured names) + system prompt built from config (profile, all interests, bucket descriptions, topic tags). `resummarize()` backs `reclassify`. One request per item via `client.beta.messages.parse(... output_format=Summary)`. Errors are recorded per item and never stop the run; only `AuthenticationError` aborts. |
| `newsdigest/render.py` | Groups undelivered summaries: Must read (≥8, non-podcast, top 5), Deadlines table, one section per configured bucket (unknown stored buckets → Other), Podcasts, "Also seen" (< `min_relevance`). Writes `output/digest-YYYY-MM-DD[-HHMM].{md,html}`, `latest.*`, `index.html`; focused runs write `digest-<focus>-*` / `latest-<focus>.*`. HTML is self-contained (inline CSS/JS, bucket filter chips, dark mode). |
| `newsdigest/agents.py` | Agentic stage. `produce()` is the controller: researcher agent (tools `read_item`, `search_archive`, optional `web_search`/`web_fetch`, ends with `submit_research` → `ResearchBrief` of facts with verbatim evidence) → writer (`DigestBrief` or `LinkedInPost` via `parse_response`, multi-turn for revisions) → verifier agent (new conversation every round; sees only draft + source list; tools `read_item`, optional `web_fetch`; ends with `submit_verification`). Approved only if every claim is `supported` (and at least one claim was found). `run_agent()` is the shared manual tool loop (handles `pause_turn`, container id, refusals, invalid submits). Writes `output/verification-*.md`. |
| `newsdigest/linkedin.py` | Output files for `--format linkedin`: `output/linkedin-*.{txt,html}` and `latest-linkedin.*`. Draft only, never posts; doesn't mark items delivered. |
| `newsdigest/cli.py` | argparse subcommands. `_produce()` runs the agentic stage and publishes only an approved result; a rejected one goes to `output/rejected/` and the command exits 3. `run` marks items delivered only for an approved digest (and not with `--keep-undelivered`). `--no-llm` renders cards without a brief. |
| `feeds.json` | Feed list. Fields: `name, url, source_type, category, jurisdiction, enabled, verified`. `feeds.opml` is generated from it (`export-opml`). Don't edit the OPML by hand. |
| `config.toml` | Reader profile and interests (drive relevance), `[[buckets]]` (sections), `[topics.*]` (for `--focus`), thresholds, model settings, `[agents]` (per-role effort, `max_revisions`, `max_agent_turns`, `web_tools`). Never put secrets here. |
| `tests/` | `test_pipeline.py` (fake feeds + fake summariser, dedup, render, failures), `test_summarize_request.py` (mocked HTTP transport asserting the exact API request), `test_focus.py` (buckets, topics, validation, focus selection/delivery, reclassify), `test_agents.py` (scripted mock API: research → draft → failed check → revision → approval; verifier context isolation; rejection; CLI publish gate). |
| `samples/` | Sample briefing with made-up items, for showing the layout only (predates 0.2.0: no editor's brief section). |
| `EXPLANATORY.md` | Design rationale, current status, known gaps and change log. |

## Claude API conventions (keep these)

- Model: `claude-opus-5-5` (set in `config.toml`). Don't append date suffixes. Don't switch models unless the owner asks.
- Structured output through `messages.parse` with a Pydantic model (`output_config.format` on the wire). Don't parse
  free text, and don't use assistant prefill (it returns 400 on current models).
- `output_config.effort = "low"` by default (per-item summaries and the researcher; writer and verifier use `medium`, set in `[agents]`). This is a classification/summary workload, and it keeps cost down.
  Opus 5.5 defaults to `medium` if you leave effort unset, so always set it explicitly.
- Don't send `thinking: {type: "disabled"}`, `budget_tokens`, `temperature`, `top_p` or forced `tool_choice`
  (`any`/`tool`). All of them return 400 on Opus 5.5.
- Server-side refusal fallback is on: beta `server-side-fallback-2026-07-01` with `fallbacks="default"`. Set
  `[llm] fallbacks = false` to use the GA `client.messages.parse` path instead. Always check
  `stop_reason == "refusal"` before reading output.
- The system prompt is stable and marked `cache_control: ephemeral`. Keep anything that changes per item
  (dates, titles) out of it, or the prompt cache stops working.
- The SDK (anthropic ≥ 2.20) uses **`httpx2`** internally. Pass `httpx2.Client` to `anthropic.Anthropic(http_client=...)`
  in tests, not `httpx.Client`. The app itself uses plain `httpx` for feed fetching, and that's fine.
- Credentials come only from the environment (`ANTHROPIC_API_KEY`), a git-ignored `.env` that `config.load_env()`
  copies into the environment at CLI startup (existing variables win, blank values skipped), or `ant auth login`.
  Never ask the owner for a key, never write one to a file yourself, and never commit `.env`.

## Feed status (checked 2026-12-12)

Working: CBI News & Media, CBI Markets Updates, ECB Banking Supervision Press + Publications, EBA News & Press,
Finextra*, Banking Dive, Thoughtworks Insights, Martin Fowler, Simon Willison, OpenAI News, Krebs, The Record,
BleepingComputer, Schneier, NCSC Ireland alerts, Security Now, Risky Business, SANS Stormcast, CyberWire Daily.

\* Finextra parses, but the newest item seen was June 2026. Run `verify` to confirm it's live.

Disabled (`enabled: false`), each needs a source found or a scraper:
- The Financial Brand: `/feed/` returns HTML.
- American Banker: no public feed found (likely paywalled).
- Anthropic News: no official RSS.
- ENISA News: no RSS. Candidate: scrape `https://www.enisa.europa.eu/news`, or use CERT-EU's
  `https://cert.europa.eu/publications/security-guidance-rss`.

When adding a feed: append it to `feeds.json`, run `python -m newsdigest verify`, then `export-opml`.

## Current state and known gaps

- **Agentic stage is untested live.** Check the first real `verification-*.md` reports: are claims split finely
  enough, are verdicts sensible, how many revisions does a typical day need? Tune `verifier_system()` and
  `writer_system()` in `agents.py`. The verifier only checks text the controller wrote (the brief / post); the
  per-item card bullets from `summarize.py` are not fact-checked.
- Web tools (`web_search_20260318`, `web_fetch_20260318`) are on by default; set `[agents] web_tools = false` if
  they aren't enabled for the Console org, or to keep verification to stored source text only.
- **Never run live.** The build environment couldn't reach the feed hosts and had no API key. The 29 offline tests pass.
  First job on a real machine: `verify`, then `run --limit 10 --open`, then check that the buckets and relevance
  scores make sense and tune the prompt in `summarize.system_prompt()` and the interests in `config.toml`.
- Focus filters, it doesn't re-score: relevance is scored once against all interests. Topic tag matching depends on
  the model's tags (topic tags are offered as preferred tags in the summary prompt).
- Read state is only set from the CLI (`mark-read`). The static HTML can't write back.
- One API call per item, run sequentially. Fine at about 100 items/day. For bigger volumes, consider the Message
  Batches API (50% cheaper, asynchronous) or a small thread pool.
- `max_article_chars` truncates very long articles and logs a warning. Podcast show notes are usually short.
- GitHub Actions commits `newsdigest.db` and `output/` back to the repo for state. That only suits a private repo.
- Python 3.11+ is required (`tomllib`).

## Next steps the owner may ask for

1. **Email delivery**: send `latest.html` each morning through SMTP or a mail API. Put credentials in env vars only.
2. **Newsletter inbox as a source**: IMAP or a forwarding address, with `source_type = "article"`.
3. **Weekly roll-up**: one extra Claude call over the week's top N summaries, giving themes, regulatory calendar
   and peer moves. Build it on `render --last-days 7`.
4. **Local dashboard with read/unread**: a tiny Flask/FastAPI server over the same SQLite DB, with buttons that call
   `db.mark_read`.
5. **Saved bookmarks** (e.g. a Pocket/Raindrop export or a `links.txt`) as another ingestion source.
6. Feedback loop: a thumbs up/down per item, fed back into the prompt as examples of what the reader values.

## Conventions

- Keep the pipeline stages separate (fetch → db → summarize → agents → render). Each should be testable without the others.
- New behaviour gets an offline test. Never call the real API or the network in tests. Use the fake summariser
  or the `httpx2.MockTransport` pattern in `tests/test_summarize_request.py`.
- Keep per-item failures non-fatal and recorded in `items.error`.
- Keep the verifier independent: never pass it the research brief, the writer's conversation or earlier checks.
- Never publish (write `latest*`, mark delivered) an agentic result unless `Outcome.approved` is true.
- Documentation: every module, class and function has a docstring; inline comments explain *why* (API constraints,
  caching, context isolation), not what. Every test has a one-line docstring. Keep this up when adding code.
- After a behaviour change, update `README.md` (user-facing), `EXPLANATORY.md` (status, design, change log) and this file.
- Ask the owner before creating a GitHub repo, pushing, or turning on anything that sends email.
