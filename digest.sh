#!/usr/bin/env bash
# On-demand or cron entry point:  ./digest.sh            (all feeds)
#                                 ./digest.sh --only cyber --open
set -euo pipefail
cd "$(dirname "$0")"
[ -d .venv ] && source .venv/bin/activate
exec python -m newsdigest run "$@"
