---
description: Build the banking news briefing now (optionally only some feeds), or a LinkedIn post draft
argument-hint: "[linkedin] [cyber | regulatory | podcast | feed name ...]"
---
Build a NewsDigest briefing on demand.

1. From the repository root run `python -m newsdigest run --open`.
   If the arguments ("$ARGUMENTS") include `linkedin`, add `--format linkedin` and leave that word out of `--only`.
   Pass any other arguments as `--only`, e.g. `python -m newsdigest run --open --only cyber podcast`.
2. If it exits with code 3, the independent verifier rejected the draft and nothing was published: show me the
   unsupported claims from the newest `output/verification-*.md` and the path of the draft in `output/rejected/`.
   If it fails on authentication, tell me to run `ant auth login` or set `ANTHROPIC_API_KEY` (or put it in `.env`); do not ask me for the key.
3. For a digest: read `output/latest.md` and give me, in under 150 words: the must-reads, any deadlines, and anything in "Regulatory Action Required".
   For a LinkedIn draft: show me the text of `output/latest-linkedin.txt` exactly as written. Never post it anywhere.
