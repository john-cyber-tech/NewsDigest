---
description: Build the banking news briefing now (optionally focused on topics or limited to some feeds), or a LinkedIn post draft
argument-hint: "[linkedin] [topic ... e.g. cyber regulatory payments] [podcast | feed name ...]"
---
Build a NewsDigest briefing on demand.

1. From the repository root run `python -m newsdigest run --open`.
   If the arguments ("$ARGUMENTS") include `linkedin`, add `--format linkedin` and leave that word out of the rest.
   Run `python -m newsdigest topics` to see the topic keys. Arguments that are topic keys go to `--focus`
   (e.g. `/digest cyber regulatory` → `--focus cyber regulatory`); any other arguments go to `--only`
   (e.g. `/digest podcast` → `--only podcast`).
2. If it exits with code 3, the independent verifier rejected the draft and nothing was published: show me the
   unsupported claims from the newest `output/verification-*.md` and the path of the draft in `output/rejected/`.
   If it fails on authentication, tell me to run `ant auth login` or set `ANTHROPIC_API_KEY` (or put it in `.env`); do not ask me for the key.
3. For a digest: read `output/latest.md` (for a focused run, `output/latest-<topics joined by ->.md`) and give me, in under 150 words: the must-reads, any deadlines, and anything in "Regulatory Action Required".
   For a focused digest, cover what matters for that focus instead of "Regulatory Action Required".
   For a LinkedIn draft: show me the text of `output/latest-linkedin.txt` (focused: `latest-linkedin-<topics>.txt`) exactly as written. Never post it anywhere.
