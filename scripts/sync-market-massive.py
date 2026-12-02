#!/usr/bin/env python3
"""Sync full US-equity daily OHLCV + stock splits from Massive (Polygon.io) into local SQLite.

Examples:
    # Check local database status (0 API calls)
    python scripts/sync-market-massive.py --status

    # Verify MASSIVE_API_KEY with 1 single grouped-daily request
    python scripts/sync-market-massive.py --test

    # Daily incremental update after US market close (typically 1-2 API calls)
    python scripts/sync-market-massive.py --daily

    # Initial resumable 2-year backfill (5 req/min free tier -> ~1.8h; safe to Ctrl+C and resume)
    python scripts/sync-market-massive.py --days 504 --delay 12.5
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from trenddeck import universe  # noqa: E402


def _default_end_date() -> str:
    # Grouped daily EOD becomes available after US market close; default to previous weekday in UTC.
    today = pd.Timestamp.utcnow().tz_localize(None).normalize()
    previous_bday = (today - pd.tseries.offsets.BDay(1)).strftime("%Y-%m-%d")
    return previous_bday


def main() -> int:
    parser = argparse.ArgumentParser(description="Sync Massive (Polygon.io) grouped daily bars to local SQLite.")
    parser.add_argument("--status", action="store_true", help="Show local market DB status and exit.")
    parser.add_argument("--test", action="store_true", help="Test API key with one recent grouped-daily call.")
    parser.add_argument("--daily", action="store_true", help="Incremental update since latest synced session.")
    parser.add_argument("--days", type=int, default=504, help="Business days to cover for backfill (default: 504).")
    parser.add_argument("--start", type=str, default=None, help="Explicit start date (YYYY-MM-DD).")
    parser.add_argument("--end", type=str, default=None, help="Explicit end date (YYYY-MM-DD).")
    parser.add_argument(
        "--delay",
        type=float,
        default=12.5,
        help="Seconds between API requests (default: 12.5 for 5 req/min free tier).",
    )
    parser.add_argument("--max-requests", type=int, default=None, help="Optional cap on API requests for this run.")
    parser.add_argument("--no-splits", action="store_true", help="Skip syncing stock split events.")
    args = parser.parse_args()

    if args.status:
        print(json.dumps(universe.get_market_store_status(), ensure_ascii=False, indent=2))
        return 0

    end_date = args.end or _default_end_date()

    if args.test:
        result = universe.sync_market_range(
            end_date,
            end_date,
            delay_seconds=args.delay,
            max_requests=1,
            sync_splits=False,
            progress=print,
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if args.daily:
        status = universe.get_market_store_status()
        if status["latest_session"]:
            start_ts = pd.Timestamp(status["latest_session"]) + pd.Timedelta(days=1)
            start_date = min(start_ts, pd.Timestamp(end_date)).strftime("%Y-%m-%d")
        else:
            start_date = (pd.Timestamp(end_date) - pd.tseries.offsets.BDay(5)).strftime("%Y-%m-%d")
    elif args.start:
        start_date = args.start
    else:
        start_date = (pd.Timestamp(end_date) - pd.tseries.offsets.BDay(max(1, args.days - 1))).strftime("%Y-%m-%d")

    result = universe.sync_market_range(
        start_date,
        end_date,
        delay_seconds=args.delay,
        max_requests=args.max_requests,
        sync_splits=not args.no_splits,
        progress=print,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
