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

from trenddeck import alerts, queries, storage, universe  # noqa: E402
from trenddeck.analysis import build_summary_fields  # noqa: E402
from trenddeck.config import DEFAULT_BENCHMARK  # noqa: E402


def _evaluate_watchlist_alerts_from_local() -> list[dict[str, object]]:
    """Evaluate watchlist alerts purely from local Massive/CSV storage (zero Tiingo calls)."""
    symbols = storage.load_configured_watchlist_symbols()
    benchmark = queries.read_history(DEFAULT_BENCHMARK)
    items: list[dict[str, object]] = []
    for symbol in symbols:
        try:
            frame = benchmark if symbol == DEFAULT_BENCHMARK else queries.read_history(symbol)
            if frame.empty:
                continue
            rs_rating = universe.lookup_symbol_rs_rating(symbol, queries.latest_date(frame))
            ctx = queries.context_for(frame, benchmark, market_rs_rating=rs_rating)
            data, _ = build_summary_fields(symbol, ctx.stock, ctx)
            items.append({"symbol": symbol, "data": data, "error": None})
        except Exception:
            continue
    return alerts.evaluate_watchlist_alerts(items)


def _default_end_date(now: pd.Timestamp | None = None) -> str:
    """Latest US session whose Massive grouped daily EOD should be available.

    Massive publishes US equities grouped daily EOD at 20:15 America/New_York
    (09:15 CST in winter / 08:15 CST in summer). Anchor the cutoff to the
    US/Eastern clock so morning CST runs always request the session that just
    closed rather than falling behind by one business day in UTC.
    """
    now_et = pd.Timestamp(now) if now is not None else pd.Timestamp.now(tz="UTC")
    if now_et.tzinfo is None:
        now_et = now_et.tz_localize("UTC")
    now_et = now_et.tz_convert("America/New_York")
    session = now_et.normalize()
    cutoff = now_et.replace(hour=20, minute=15, second=0, microsecond=0)
    if now_et.weekday() >= 5 or now_et < cutoff:
        session -= pd.tseries.offsets.BDay(1)
    return session.strftime("%Y-%m-%d")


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
    parser.add_argument(
        "--evaluate-alerts",
        action="store_true",
        help="After syncing, evaluate watchlist alerts locally without calling Tiingo.",
    )
    parser.add_argument(
        "--sync-tickers",
        action="store_true",
        help="Sync active US stock/ADR/ETF reference metadata (/v3/reference/tickers) and exit unless --daily/--start is also set.",
    )
    parser.add_argument(
        "--sync-tickers-if-older-than",
        type=int,
        default=None,
        help="Sync reference tickers only if missing or older than N days.",
    )
    args = parser.parse_args()

    if args.status:
        print(json.dumps(universe.get_market_store_status(), ensure_ascii=False, indent=2))
        return 0

    if args.sync_tickers and not (args.daily or args.start or args.test):
        ticker_result = universe.sync_tickers(
            delay_seconds=args.delay,
            max_age_days=args.sync_tickers_if_older_than,
            progress=print,
        )
        print(json.dumps(ticker_result, ensure_ascii=False, indent=2))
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
    if args.sync_tickers or args.sync_tickers_if_older_than is not None:
        result["tickers_sync"] = universe.sync_tickers(
            delay_seconds=args.delay,
            max_age_days=args.sync_tickers_if_older_than,
            progress=print,
        )
    if args.evaluate_alerts:
        appended = _evaluate_watchlist_alerts_from_local()
        result["appended_alerts"] = len(appended)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
