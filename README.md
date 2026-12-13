# NewsDigest

A daily (or on-demand) briefing for a banking delivery and transformation lead in Ireland. It pulls RSS/Atom
feeds, podcasts and official advisories, extracts clean article text, stores everything in SQLite so nothing is
processed twice, and asks Claude for a structured summary of each new item.

An agentic stage then writes the briefing's text:

1. A **research agent** picks the items that matter, reads their full text and collects facts. Each fact comes
   with a word-for-word quote from its source.
2. A **controller** writes either an editor's brief for the top of the digest or a LinkedIn post, using only
   those facts.
3. An independent **verifier agent** checks every factual claim against the sources. It works in its own
   separate context and never sees the researcher's notes or the controller's reasoning.

**Nothing written by the model is published unless the verifier finds every claim supported by a source.**

Each item gets 2–3 bullets, tags, a 1–10 relevance score against your interests, an action and deadline
where there is one, and one bucket. The buckets are set in `config.toml` (see [Buckets and topics](#buckets-and-topics));
the defaults are:

- **Regulatory Action Required**: new rules, consultations, supervisory letters
- **Competitor / Peer Move**: core migrations, fintech partnerships, digital launches
- **Delivery & Tech Pattern**: operating model, architecture, AI tooling for delivery
- **Cyber & Security**: threats, vulnerabilities, advisories
- Other (always present, always last)

You can also build a **focused briefing** on one topic or a combination: `run --focus cyber` or
`run --focus cyber regulatory`.

The briefing opens with the fact-checked editor's brief, then **Must read** items (8+/10), a
**Deadlines spotted** table, one section per bucket, podcasts with a "Listen if…" line, and an "Also seen" list.

## Setup

Requires Python 3.11+.

```bash
cd newsdigest
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

# Claude API credentials: either sign in once with the Anthropic CLI...
ant auth login
# ...or set a key from the Claude Console
export ANTHROPIC_API_KEY=...
```

`ant auth login` opens a browser sign-in to the Claude Console (separate from claude.ai). API usage is billed
to that Console organisation.

You can also put `ANTHROPIC_API_KEY=...` in a `.env` file in the project folder (copy `.env.example`). It's
git-ignored; keep it `chmod 600`. The app loads it at startup, and variables already set in the shell take
precedence. Keys are never written to `config.toml` or any other tracked file.

## Run it now (on demand)

```bash
python -m newsdigest run --open          # fetch, summarise, research, write, verify, open in the browser
./digest.sh --open                       # same, using the venv if present
python -m newsdigest run --focus cyber   # focused cyber briefing (see "Buckets and topics")
python -m newsdigest run --focus cyber regulatory   # combination of topics
python -m newsdigest run --only cyber    # just cyber feeds (matches name, category or source type)
python -m newsdigest run --only podcast "Central Bank"
python -m newsdigest run --limit 10 --keep-undelivered --open   # cheap preview; items stay for the next run
python -m newsdigest run --no-llm        # fetch and store only, no API calls (cards only, no written brief)
python -m newsdigest run --format linkedin --open   # LinkedIn post from today's top items
python -m newsdigest render --last-days 7           # weekly digest from stored summaries
python -m newsdigest render --format linkedin --last-days 7   # LinkedIn post from the past week
```

For a first run, use `--limit 10 --keep-undelivered`: it caps API spend and keeps the items in your next real digest.

### What a run prints

- **Approved**: the run prints `Approved: N claim(s) checked, all supported (k draft(s))` with the paths to
  the briefing or post. Exit code 0.
- **Not approved**: the run prints `NOT APPROVED: the verifier still found N unsupported claim(s)…`.
  Nothing is published, items stay undelivered, and the draft is saved to `output/rejected/`. Exit code 3.

Either way, `output/verification-<format>-<date-time>.md` lists every claim the verifier checked, with its
verdict, the quote it relied on and any correction. Below it is the research brief the controller worked from.

### Output files

| File | What it is |
|---|---|
| `output/digest-YYYY-MM-DD.md` / `.html` | The briefing (a second run the same day gets a `-HHMM` suffix) |
| `output/latest.md` / `latest.html` | Copy of the newest approved briefing |
| `output/digest-<focus>-YYYY-MM-DD.*`, `latest-<focus>.*` | Focused briefing, e.g. `latest-cyber.html` or `latest-cyber-regulatory.html`. Never replaces `latest.*` |
| `output/index.html` | Archive of all briefings |
| `output/linkedin-YYYY-MM-DD.txt` / `.html` | LinkedIn draft (HTML has a copy button and the source links) |
| `output/latest-linkedin.*` | Copy of the newest approved LinkedIn draft |
| `output/verification-*.md` | Claim-by-claim fact-check report for every agentic run |
| `output/rejected/*.txt` | Drafts the verifier did not approve |

LinkedIn drafts are never posted anywhere. Drafting doesn't mark items delivered, so the next digest still
includes them.

From Claude Code in this folder, type **`/digest`** (or `/digest cyber`, `/digest cyber regulatory`,
`/digest linkedin`). Topic names go to `--focus`, anything else to `--only`. It builds the
output, then gives you a short summary of the must-reads and deadlines or shows the post. If the verifier
rejects the draft, it shows you the unsupported claims instead.

In GitHub Actions, open **Actions → Daily digest → Run workflow** to build one on demand (with an optional feed filter and focus).

Other commands:

| Command | What it does |
|---|---|
| `python -m newsdigest verify [--all]` | Checks every feed resolves and parses; flags feeds with nothing new in 45 days (this is the feed check, not the fact check) |
| `python -m newsdigest render [--last-days N] [--format linkedin]` | Rebuilds from stored summaries without fetching. Runs the research/write/verify stage (API calls); never marks items delivered |
| `python -m newsdigest mark-read --all` / `mark-read <id>` | Read state |
| `python -m newsdigest retry-failed` | Re-queues items whose summary failed |
| `python -m newsdigest stats` | Counts by status and source type, last run |
| `python -m newsdigest topics` | Lists the buckets and topics (what `--focus` accepts) and checks the config |
| `python -m newsdigest reclassify [--last-days N] [--all] [--dry-run]` | Re-summarises stored items whose bucket no longer exists or is Other, after you edit the buckets (one API call per item) |
| `python -m newsdigest export-opml` | Writes `feeds.opml` for import into any reader |

Exit codes: `0` success, `1` a feed failed `verify`, `2` invalid options, an unknown topic or a config problem, `3` agentic stage failed or the
draft was rejected.

## Run it on a schedule

**cron (Mac/Linux)**, weekdays at 07:00:

```cron
0 7 * * 1-5  ANTHROPIC_API_KEY=... /path/to/newsdigest/digest.sh --trigger schedule >> /path/to/newsdigest/digest.log 2>&1
```

(If you use `ant auth login` instead of a key, drop the variable.) On macOS, `launchd` or the Shortcuts app
can call `digest.sh` the same way. A rejected draft makes the job exit with code 3, so you can alert on it.

**GitHub Actions**: `.github/workflows/digest.yml` runs at 06:15 UTC on weekdays and on the Run workflow
button. Add `ANTHROPIC_API_KEY` under *Settings → Secrets and variables → Actions*. The job commits
`output/` and `newsdigest.db` back to the repo so dedup and read state survive between runs. Use a
**private** repo. State and the verification report are saved even when the verifier rejects the draft. The job
then shows as failed, and the report is in the uploaded `briefing` artifact. You can point GitHub Pages at
`output/` to read `latest.html` on your phone.

## Configure

- **`config.toml`**:
  - `[profile]`: your role, jurisdictions (Ireland/EU) and interests. These drive relevance scoring and
    every prompt.
  - `[digest]`: lookback window, items per feed, `min_relevance`, `top_n`, output and database paths.
  - `[llm]`: the model (`claude-opus-5-5`), effort for per-item summaries, `max_article_chars`, and the
    server-side refusal fallback.
  - `[agents]`:

    | Setting | Default | What it does |
    |---|---|---|
    | `research_effort` | `low` | Effort for the research agent |
    | `writer_effort` | `medium` | Effort for the controller (writer) |
    | `verifier_effort` | `medium` | Effort for the verifier |
    | `max_revisions` | `2` | Rewrites allowed after a failed check (so up to 3 drafts) |
    | `max_agent_turns` | `20` | Tool-use turns per agent before it is told to submit |
    | `web_tools` | `true` | Web search and fetch for the researcher, web fetch for the verifier. Set `false` if your Console organisation doesn't have them, or to check against stored text only |
- **`feeds.json`**: the feed list. Each feed has `source_type` (`article`, `podcast`, `advisory`),
  a `category` (used by `--only` and by topics), and `enabled`. Add a feed by adding a line, run `verify`, then
  `export-opml`.

### Buckets and topics

Three things in `config.toml` decide what you read. They are separate on purpose:

| What | Where | What it controls |
|---|---|---|
| **Interests** | `[profile] interests` (plus each topic's `interests`) | How each item's 1–10 relevance is scored |
| **Buckets** | `[[buckets]]` | The briefing's sections. The model puts each item in exactly one, guided by its `description` |
| **Topics** | `[topics.<key>]` | Named focuses for `--focus`, built from feed categories, feeds, buckets and tags |

**Buckets.** Add, rename, reorder or remove `[[buckets]]` entries. Each has a `name`, a `description` (what
belongs in it, written for the model) and an optional `colour` (`#rrggbb`). "Other" is always added last.
After renaming or removing a bucket, run `python -m newsdigest reclassify --dry-run` to see how many stored
items are affected, then `reclassify` to re-bucket them. Until then they show under "Other".

**Topics.** Example:

```toml
[topics.cyber]
label = "Cybersecurity"
categories = ["cyber"]              # feeds.json categories: fetched on a focused run, all their items kept
feeds = []                          # or individual feed names
buckets = ["Cyber & Security"]      # items in these buckets from ANY feed are included
tags = ["ransomware", "fraud"]      # items carrying these tags from ANY feed are included
interests = ["Cyber threats to financial services: fraud, ransomware, critical vulnerabilities"]
```

What `--focus` does:

- **Fetch:** only the topic's `categories` and `feeds` are fetched and summarised. A topic that names neither
  (like `payments`, which matches by tag) fetches every feed.
- **Select:** the briefing includes every undelivered stored item from those sources, in those buckets or
  carrying those tags. So a ransomware story on Finextra still makes a cyber briefing.
  Tags match whole words, ignoring case, hyphens and plurals.
- **Write:** the researcher and writer are told the focus and its interests. The verifier is not told: it
  checks facts only.
- **Deliver:** only the focus's items are marked delivered; everything else waits for the full briefing.
  Output goes to `digest-<focus>-<date>.*` and `latest-<focus>.*`.
- **Combine:** `--focus cyber regulatory` takes the union of both topics.

Relevance is not re-scored for a focus: each item keeps the score it got against all your interests (profile
plus every topic's), so a focused run costs no extra API calls. Topic `tags` are also offered to the
summariser as preferred tags, which makes tag matching more reliable.

Starter topics: `cyber`, `regulatory`, `payments`, `delivery`, `ai`. Run `python -m newsdigest topics` to see
what each fetches and matches. A typo (an unknown category, feed or bucket in a topic) stops the run with
exit code 2 and a list of the problems.

### Starter feeds (checked 12 Dec 2026)

Working: Central Bank of Ireland (News & Media, Markets Updates), ECB Banking Supervision (Press,
Publications), EBA News & Press, Finextra, Banking Dive, Thoughtworks Insights, Martin Fowler,
Simon Willison, OpenAI News, Krebs on Security, The Record, BleepingComputer, Schneier on Security,
NCSC Ireland alerts, Security Now, Risky Business, SANS Stormcast, CyberWire Daily.

Flagged and disabled in `feeds.json`:

- **The Financial Brand**: `/feed/` returns a web page, not a feed.
- **American Banker**: no public feed found (likely behind subscription).
- **Anthropic News**: no official RSS feed.
- **ENISA News**: ENISA does not publish a news RSS feed.

Also check: **Finextra** parsed fine but the newest item seen in the check was from June 2026, so run
`python -m newsdigest verify` once locally to confirm it is still updating.

## How it works

```
feeds.json ─► fetch.py ─► SQLite ─► summarize.py ─► agents.py ─────────────────────────────► render.py / linkedin.py
              feedparser   items,    one call per     researcher ─► controller ⇄ verifier     only if approved
              trafilatura  runs      item (JSON)      (tools)       (writes)     (fresh context each round)
```

`config.py` loads and validates the profile, buckets and topics first. With `--focus`, `focus.py` narrows
which feeds are fetched and which stored items reach the agents and the renderer.

- **Ingestion** (`fetch.py`): feeds are fetched in parallel. For `article` feeds the full page is downloaded
  and cleaned with trafilatura. Podcasts and advisories use the feed's own show notes or description.
  Items older than `lookback_days` on first sight are recorded as `skipped` so they're never revisited.
- **Storage** (`db.py`): `items` holds URL, `source_type`, extracted text, summary JSON, relevance, bucket,
  `delivered_at` and `read_at`. Dedup is by canonical URL (tracking parameters stripped). `runs` logs each
  run: trigger, counts, format, whether it was approved, output paths.
- **Summarisation** (`summarize.py`): one structured-output request per item, validated against a Pydantic
  schema. The system prompt (your profile) is prompt-cached, effort is `low`, and server-side refusal
  fallback is on. Failures are stored with the error and can be retried; they never stop the run.
- **Agentic stage** (`agents.py`), three roles, each in its own conversation:
  1. **Research agent**: gets the day's summarised items. It opens full text with `read_item`, looks up earlier
     coverage with `search_archive`, and, if `web_tools = true`, uses web search and fetch to confirm details.
     It returns a research brief: selected items, themes, atomic facts with verbatim quotes, and anything it
     couldn't confirm.
  2. **Controller**: writes the editor's brief or the LinkedIn post from the research brief only.
  3. **Verifier agent**: a new conversation every round. It sees only the draft, today's date and the source
     list, never the research brief or the controller's reasoning. It splits the draft into claims and checks
     each one against source text (`read_item`, `web_fetch`). Verdicts are supported, unsupported,
     contradicted or unverifiable.

  The draft is approved only if at least one claim was checked and every claim is supported. Otherwise the
  failed claims, with evidence and corrections, go back to the controller. It revises the draft and a fresh
  verifier checks it again, up to `max_revisions` times.
- **Focus** (`focus.py`): with `--focus`, narrows the feeds fetched and the items passed on to the stages
  below, and gives the researcher and writer a focus note.
- **Delivery** (`render.py`, `linkedin.py`): summaries are grouped into the configured buckets and sorted by relevance;
  anything under `min_relevance` goes in "Also seen". The approved editor's brief sits at the top with a
  note of how many claims were checked. Items are marked delivered only when the digest is approved.

**Scope of the fact check:** the verifier checks the text the controller wrote (the editor's brief or the
post). The bullets on each item card come from the per-item summaries and are not fact-checked.

## Cost

Roughly 50–150 new items a day across these feeds. Per-item summaries run at `effort = "low"`, with articles
capped at 30,000 characters. The agentic stage adds a few multi-turn calls per run: the researcher, the
writer, and one verifier per draft, plus any web searches and fetches. Token use is logged per agent. Use
`--limit`, `--only` or `--focus` to cap a run, lower the `[agents]` effort settings or turn off `web_tools` to reduce cost,
and check usage in the Claude Console after the first few days.

## Tests

```bash
pip install pytest && python -m pytest -q
```

The 29 tests are offline: fake feeds, a fake summariser, and a mocked HTTP transport that checks the exact
requests sent to the Claude API. `tests/test_agents.py` plays a scripted API conversation through the whole
agentic flow: research, a draft, a failed check, a revision, a fresh verifier and approval. It also asserts that
the verifier never sees the research brief, covers rejection after too many failed checks, and checks that the
CLI publishes only approved output. `tests/test_focus.py` covers configurable buckets (schema, prompt,
rendering, stale buckets), config validation, tag matching, combining topics, focused delivery and
`reclassify`.

## Status

The agentic version passes all offline tests but has **not yet been run against the live API or live feeds**.
See [EXPLANATORY.md](EXPLANATORY.md) for the current status, design decisions and known gaps.

## Ideas for later

Email delivery (SMTP or a mail API), a newsletter inbox as a source, read/unread buttons via a tiny local
server, fact-checking the per-item card bullets too, and a thumbs up/down feedback loop into the prompts.
