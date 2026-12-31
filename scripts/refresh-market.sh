#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."

mkdir -p local
exec 9>local/maintenance.lock
flock -x 9

. .venv/bin/activate
export PYTHONDONTWRITEBYTECODE=1

python scripts/sync-market-massive.py --daily --sync-tickers-if-older-than 30 --evaluate-alerts
python scripts/update-index-constituents.py --if-older-than-days 30 || true
