#!/usr/bin/env bash
# On-demand or cron entry point for `python -m newsdigest run`. Any arguments are passed through.
#
#   ./digest.sh                               full briefing, all feeds
#   ./digest.sh --open                        ...and open it in the browser
#   ./digest.sh --focus cyber regulatory      focused briefing on topics from config.toml
#   ./digest.sh --only podcast --open         only feeds matching a name, category or source type
#
# Uses .venv when present. Exit codes are those of the CLI (3 = draft rejected, nothing published).
set -euo pipefail
cd "$(dirname "$0")"
[ -d .venv ] && source .venv/bin/activate
exec python -m newsdigest run "$@"
