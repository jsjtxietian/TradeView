"""Agent services for market queries and explicit watchlist membership changes."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import date, datetime, timezone
from typing import Any

import pandas as pd

from trenddeck import market, storage
from trenddeck import universe as market_universe
from trenddeck.alerts import load_alert_log, prune_alert_snapshot
from trenddeck.analysis import analyze_frames, build_summary_fields, serialize_history
from trenddeck.config import DEFAULT_BENCHMARK, DEFAULT_HISTORY_PERIOD, SECTOR_THEME_ETFS
from trenddeck.indicators import (
    BASE_TREND_SPECS,
    AnalysisContext,
    add_indicators,
    compute_rs_proxy,
)
from trenddeck.utils import normalize_symbol


def valid_symbol(value: str) -> str:
    symbol = normalize_symbol(value)
    if not re.fullmatch(r"[A-Z0-9^][A-Z0-9^\-]{0,31}", symbol):
        raise ValueError("Use a stock symbol such as NVDA or BRK-B (maximum 32 characters).")
    return symbol


def get_watchlist() -> dict[str, Any]:
    """Read membership, group IDs and manual holdings without price-cache dependencies."""
    with storage.WATCHLIST_LOCK:
        state = storage.load_watchlist_state()
        configured = state is not None
        if state is None:
            state = storage.normalize_watchlist_state(
                {"watchlist": storage.DEFAULT_WATCHLIST, "groups": storage.DEFAULT_WATCHLIST_GROUPS}
            )
        notes = storage.load_symbol_notes() or {}
    return {
        "schema_version": 1,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "read_only": True,
        "configured": configured,
        "watchlist": state["watchlist"],
        "groups": state["groups"],
        "total_symbols": len(state["watchlist"]),
        "items": [
            {
                "symbol": symbol,
                "group_ids": [group["id"] for group in state["groups"] if symbol in group["symbols"]],
                "isHolding": bool(notes.get(symbol, {}).get("isHolding")),
                "costBasis": notes.get(symbol, {}).get("costBasis"),
                "shares": notes.get(symbol, {}).get("shares"),
            }
            for symbol in state["watchlist"]
        ],
        "holding_source": "Current manually maintained notes, not live brokerage positions.",
    }


def _update_watchlist_symbol(symbol: str, *, remove: bool, group_id: str | None = None) -> dict[str, Any]:
    symbol = valid_symbol(symbol)
    with storage.WATCHLIST_LOCK:
        state, changed = storage.update_watchlist_symbol(symbol, remove=remove, group_id=group_id)
        if remove:
            prune_alert_snapshot(state["watchlist"])
    return {
        "schema_version": 1,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "read_only": False,
        "symbol": symbol,
        "action": "remove" if remove else "add",
        "changed": changed,
        "is_in_watchlist": symbol in state["watchlist"],
        "watchlist": state["watchlist"],
        "groups": state["groups"],
    }


def add_watchlist_symbol(symbol: str, group_id: str | None = None) -> dict[str, Any]:
    """Add membership and optionally assign an existing group; no market request."""
    return _update_watchlist_symbol(symbol, remove=False, group_id=group_id)


def remove_watchlist_symbol(symbol: str) -> dict[str, Any]:
    """Remove membership and group references, preserving notes and price history."""
    return _update_watchlist_symbol(symbol, remove=True)


def valid_date(value: str | None) -> str | None:
    if value is None:
        return None
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise ValueError("Dates must use YYYY-MM-DD.")
    return date.fromisoformat(value).isoformat()


def latest_date(frame: pd.DataFrame) -> str | None:
    return None if frame.empty else frame["Date"].iloc[-1].strftime("%Y-%m-%d")


def read_history(symbol: str, end_date: str | None = None) -> pd.DataFrame:
    # Prefer the local Massive SQLite store when fresh; fall back to Tiingo CSV cache.
    massive_frame = pd.DataFrame()
    if market_universe.get_market_db_path().exists():
        try:
            massive_frame = market_universe.load_market_history(symbol, end_date)
        except (OSError, ValueError):
            massive_frame = pd.DataFrame()

    csv_frame = pd.DataFrame()
    try:
        csv_frame = market.load_history_cache(symbol, "3y")
    except (OSError, ValueError, KeyError) as exc:
        if massive_frame.empty:
            raise ValueError(f"Cannot read the local price cache for {symbol}.") from exc
    if not csv_frame.empty:
        required = {"Date", "Open", "High", "Low", "Close", "Volume"}
        if not required.issubset(csv_frame.columns):
            if massive_frame.empty:
                raise ValueError(f"The local price cache for {symbol} is missing OHLCV columns.")
            csv_frame = pd.DataFrame()
        else:
            csv_frame = csv_frame.sort_values("Date").drop_duplicates("Date", keep="last")
            if end_date:
                csv_frame = csv_frame.loc[csv_frame["Date"] <= pd.Timestamp(end_date)]
            csv_frame = csv_frame.reset_index(drop=True)

    if not massive_frame.empty:
        if csv_frame.empty or massive_frame["Date"].iloc[-1] >= csv_frame["Date"].iloc[-1]:
            return massive_frame.reset_index(drop=True)
    return csv_frame


def context_for(
    frame: pd.DataFrame,
    benchmark: pd.DataFrame,
    *,
    market_rs_rating: int | None = None,
) -> AnalysisContext:
    history = add_indicators(frame)
    aligned_benchmark = (
        benchmark.loc[benchmark["Date"] <= frame["Date"].iloc[-1]] if not benchmark.empty else benchmark
    )
    enriched_benchmark = add_indicators(aligned_benchmark) if not aligned_benchmark.empty else pd.DataFrame()
    score, detail = (
        compute_rs_proxy(history, enriched_benchmark)
        if not enriched_benchmark.empty
        else (None, "SPY cache unavailable")
    )
    return AnalysisContext(history, enriched_benchmark, history.iloc[-1], score, detail, market_rs_rating)


def compact_summary(symbol: str, frame: pd.DataFrame, benchmark: pd.DataFrame) -> dict[str, Any]:
    rs_rating = market_universe.lookup_symbol_rs_rating(symbol, latest_date(frame))
    context = context_for(frame, benchmark, market_rs_rating=rs_rating)
    summary, checks = build_summary_fields(symbol, context.stock, context)
    keys = (
        "symbol",
        "latestDate",
        "latestClose",
        "dailyChangePct",
        "fiveDayChangePct",
        "latestVolumeRatioMA50",
        "latestMA50",
        "crossedAboveMA50",
        "crossedBelowMA50",
        "isSixMonthHigh",
        "isSixMonthLow",
        "trendPassCount",
        "trendTotal",
        "trendTemplateVariantMatch",
        "previousRangeBelowMA50",
    )
    result = {key: summary[key] for key in keys}
    result["rsScore"] = None if context.rs_score is None else round(context.rs_score, 1)
    result["rsRating"] = rs_rating
    result["checks"] = {
        spec.key: {"name": check.name, "passed": check.passed}
        for spec, check in zip(BASE_TREND_SPECS, checks)
    }
    return result


def session_changes(current: dict[str, Any], previous: dict[str, Any] | None) -> list[dict[str, Any]]:
    events = []

    def add(kind: str, value: Any = None) -> None:
        events.append({"type": kind, "value": value})

    if previous is not None:
        now_full = current["trendPassCount"] == current["trendTotal"]
        was_full = previous["trendPassCount"] == previous["trendTotal"]
        if now_full != was_full:
            add("trend_template_entered" if now_full else "trend_template_exited")
        for key, check in current["checks"].items():
            old = previous["checks"][key]["passed"]
            if check["passed"] != old:
                add(
                    "trend_check_changed",
                    {"key": key, "name": check["name"], "before": old, "after": check["passed"]},
                )
    for field, kind in (
        ("crossedAboveMA50", "crossed_above_ma50"),
        ("crossedBelowMA50", "crossed_below_ma50"),
        ("isSixMonthHigh", "six_month_closing_high"),
        ("isSixMonthLow", "six_month_closing_low"),
    ):
        if current[field]:
            add(kind)
    for field, threshold, kind in (
        ("dailyChangePct", 0.05, "large_daily_move"),
        ("fiveDayChangePct", 0.08, "large_five_session_move"),
    ):
        value = current[field]
        if value is not None and abs(value) >= threshold:
            add(kind, value)
    volume = current["latestVolumeRatioMA50"]
    if volume is not None and (volume >= 1.5 or volume <= 0.5):
        add("high_volume" if volume >= 1.5 else "low_volume", volume)
    return events


def metadata() -> dict[str, Any]:
    has_massive = market_universe.get_market_db_path().exists()
    source = (
        "local Massive US-equity SQLite (split-adjusted; Tiingo CSV fallback)"
        if has_massive
        else "local Tiingo daily cache"
    )
    limitations = (
        [
            "Store dates are data cutoffs, not proof that the latest scheduled refresh succeeded.",
            "rsRating is a 1-99 cross-sectional percentile across liquid US equities in the local Massive store; rsScore is the local weighted excess-return proxy versus SPY.",
            "Massive SQLite bars are causally split-adjusted (excluding cash dividends/ETF distributions) and omit OTC securities (include_otc=false).",
        ]
        if has_massive
        else [
            "Cache dates are data cutoffs, not proof that the latest scheduled refresh succeeded.",
            "RS is a local weighted excess-return score versus SPY, not the official IBD percentile.",
        ]
    )
    return {
        "schema_version": 2,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source": source,
        "read_only": True,
        "refresh_status": "not_tracked",
        "units": {
            "returns": "fraction: 0.05 = 5%",
            "volume": "shares",
            "volume_ratio": "multiple of 50-session average",
        },
        "limitations": limitations,
    }


def latest_alerts_by_symbol() -> dict[str, list[dict[str, Any]]]:
    """Keep all messages in each symbol's latest batch, comparing actual instants."""
    result: dict[str, list[dict[str, Any]]] = {}
    timestamps: dict[str, datetime] = {}
    for alert in load_alert_log():
        symbol = alert["symbol"]
        timestamp = datetime.fromisoformat(alert["createdAt"].replace("Z", "+00:00"))
        if timestamp.tzinfo is None:
            timestamp = timestamp.replace(tzinfo=timezone.utc)
        if symbol not in timestamps or timestamp > timestamps[symbol]:
            timestamps[symbol] = timestamp
            result[symbol] = [alert]
        elif timestamp == timestamps[symbol]:
            result[symbol].append(alert)
    return result


def count_distribution_days(frame: pd.DataFrame, window: int = 25) -> int | None:
    """Count O'Neil-style distribution days (-0.2% or worse on higher volume) in the last window sessions."""
    if len(frame) < 2:
        return None
    tail = frame[["Close", "Volume"]].tail(window + 1).copy()
    prev_close = tail["Close"].shift(1)
    prev_volume = tail["Volume"].shift(1)
    valid = prev_close.notna() & (prev_close > 0) & prev_volume.notna()
    daily_return = (tail["Close"] / prev_close - 1).where(valid)
    hits = (daily_return <= -0.002) & (tail["Volume"] > prev_volume)
    return int(hits.iloc[1:].sum())


def benchmark_market_regime(frame: pd.DataFrame) -> str:
    if len(frame) < 200:
        return "unknown"
    close = frame["Close"]
    return "uptrend" if close.iloc[-1] > close.tail(50).mean() > close.tail(200).mean() else "mixed_or_weak"


def build_indices_snapshot(session_date: str) -> list[dict[str, Any]]:
    """Summarize major US benchmark ETFs (SPY, QQQ, IWM) from local storage up to session_date."""
    snapshots: list[dict[str, Any]] = []
    for symbol, label in (("SPY", "标普500"), ("QQQ", "纳指100"), ("IWM", "罗素2000")):
        try:
            frame = read_history(symbol, session_date)
        except ValueError:
            continue
        if frame.empty or latest_date(frame) != session_date:
            continue
        c = frame["Close"].to_numpy(dtype=float)
        latest_close = float(c[-1])
        daily_chg = float(c[-1] / c[-2] - 1) if len(c) >= 2 and c[-2] > 0 else None
        five_chg = float(c[-1] / c[-6] - 1) if len(c) >= 6 and c[-6] > 0 else None
        snapshots.append(
            {
                "symbol": symbol,
                "label": label,
                "latestClose": round(latest_close, 4),
                "dailyChangePct": None if daily_chg is None else round(daily_chg, 4),
                "fiveDayChangePct": None if five_chg is None else round(five_chg, 4),
                "aboveMA20": bool(len(c) >= 20 and latest_close > c[-20:].mean()),
                "aboveMA50": bool(len(c) >= 50 and latest_close > c[-50:].mean()),
                "aboveMA200": bool(len(c) >= 200 and latest_close > c[-200:].mean()),
                "regime": benchmark_market_regime(frame),
                "distributionDays25": count_distribution_days(frame, 25),
            }
        )
    return snapshots


def build_sector_leadership(benchmark: pd.DataFrame, session_date: str) -> dict[str, Any]:
    """Rank locally cached sector/theme ETFs versus SPY up to session_date (zero network calls)."""
    if benchmark.empty:
        return {"available": 0, "leaders": [], "laggards": []}
    bench = benchmark[["Date", "Close"]].rename(columns={"Close": "BenchClose"})
    rows: list[dict[str, Any]] = []
    for symbol, (label, category) in SECTOR_THEME_ETFS.items():
        try:
            frame = read_history(symbol, session_date)
        except ValueError:
            continue
        if frame.empty or latest_date(frame) != session_date:
            continue
        aligned = frame[["Date", "Close"]].merge(bench, on="Date", how="inner")
        if len(aligned) < 64:
            continue
        tail = aligned.tail(64)
        s = tail["Close"].to_numpy(dtype=float)
        b = tail["BenchClose"].to_numpy(dtype=float)
        if not (s[0] > 0 and s[-22] > 0 and s[-1] > 0 and b[0] > 0 and b[-22] > 0 and b[-1] > 0):
            continue
        ret21 = float(s[-1] / s[-22] - 1)
        ret63 = float(s[-1] / s[0] - 1)
        rel21 = float((s[-1] / s[-22]) / (b[-1] / b[-22]) - 1)
        rel63 = float((s[-1] / s[0]) / (b[-1] / b[0]) - 1)
        rs = s / b
        daily_chg = float(s[-1] / s[-2] - 1) if s[-2] > 0 else None
        above_ma50 = bool(len(frame) >= 50 and frame["Close"].iloc[-1] > frame["Close"].tail(50).mean())
        rows.append(
            {
                "symbol": symbol,
                "label": label,
                "category": category,
                "latestClose": round(float(s[-1]), 4),
                "dailyChangePct": None if daily_chg is None else round(daily_chg, 4),
                "return21": round(ret21, 4),
                "return63": round(ret63, 4),
                "relReturn21": round(rel21, 4),
                "relReturn63": round(rel63, 4),
                "aboveMA50": above_ma50,
                "regime": benchmark_market_regime(frame),
                "rsNewHigh63": bool(rs[-1] >= rs.max()),
            }
        )
    rows.sort(key=lambda item: (-item["relReturn63"], -item["relReturn21"], item["symbol"]))
    return {
        "available": len(rows),
        "leaders": rows[:5],
        "laggards": list(reversed(rows[-3:])) if len(rows) > 5 else [],
    }


def get_daily_changes(
    session_date: str | None = None,
    symbols: list[str] | None = None,
    include_unchanged: bool = True,
    limit: int = 30,
    offset: int = 0,
) -> dict[str, Any]:
    """Compare cached bars on one SPY trading session with the preceding session."""
    session_date = valid_date(session_date)
    if not 1 <= limit <= 100 or not 0 <= offset <= 10000:
        raise ValueError("limit must be 1..100; offset must be 0..10000.")
    benchmark = read_history(DEFAULT_BENCHMARK)
    if benchmark.empty:
        raise ValueError("SPY has no local cache. A reference trading session cannot be determined.")
    latest_reference = latest_date(benchmark)
    session_date = session_date or latest_reference
    benchmark = benchmark.loc[benchmark["Date"] <= pd.Timestamp(session_date)].reset_index(drop=True)
    if latest_date(benchmark) != session_date:
        raise ValueError(
            f"No cached SPY bar for {session_date}; latest cached session is {latest_reference}. Use a cached trading date."
        )
    previous_session = latest_date(benchmark.iloc[:-1])
    notes = storage.load_symbol_notes() or {}
    watchlist = storage.load_watchlist_state()
    configured = (
        watchlist["watchlist"] if watchlist is not None else storage.load_configured_watchlist_symbols()
    )
    configured = list(dict.fromkeys(valid_symbol(symbol) for symbol in configured))
    requested = symbols or configured
    if len(requested) > 200:
        raise ValueError("Query at most 200 symbols per call.")
    universe = list(dict.fromkeys(valid_symbol(symbol) for symbol in requested))
    if any(symbol not in configured for symbol in universe):
        raise ValueError("symbols must be in the current watchlist; use get_symbol_report for other stocks.")
    latest_alerts = latest_alerts_by_symbol()
    items, errors, behind_reference, session_gaps = [], [], [], []
    available = 0
    ma50_known_count = 0
    above_ma50_count = 0
    template_pass_count = 0
    six_month_high_count = 0
    six_month_low_count = 0
    for symbol in universe:
        try:
            frame = benchmark if symbol == DEFAULT_BENCHMARK else read_history(symbol, session_date)
            if frame.empty:
                errors.append(
                    {
                        "symbol": symbol,
                        "error": "no_cached_history_on_or_before_session",
                        "latestAlerts": latest_alerts.get(symbol, []),
                    }
                )
                continue
            if latest_date(frame) != session_date:
                behind_reference.append(
                    {
                        "symbol": symbol,
                        "latest_session": latest_date(frame),
                        "latestAlerts": latest_alerts.get(symbol, []),
                    }
                )
                continue
            current = compact_summary(symbol, frame, benchmark)
            previous_frame = frame.iloc[:-1]
            previous = (
                compact_summary(symbol, previous_frame, benchmark) if not previous_frame.empty else None
            )
            if latest_date(previous_frame) != previous_session:
                session_gaps.append(
                    {"symbol": symbol, "previous_available_session": latest_date(previous_frame)}
                )
            events = session_changes(current, previous)
            available += 1
            if current["latestClose"] is not None and current["latestMA50"] is not None:
                ma50_known_count += 1
                if current["latestClose"] > current["latestMA50"]:
                    above_ma50_count += 1
            if current["trendTotal"] > 0 and current["trendPassCount"] == current["trendTotal"]:
                template_pass_count += 1
            if current["isSixMonthHigh"]:
                six_month_high_count += 1
            if current["isSixMonthLow"]:
                six_month_low_count += 1
            if events or include_unchanged:
                current.pop("checks")
                items.append(
                    {
                        **current,
                        "isHolding": bool(notes.get(symbol, {}).get("isHolding")),
                        "previousSession": latest_date(previous_frame),
                        "priceMode": market.get_history_price_mode(frame),
                        "changes": events,
                        "latestAlerts": latest_alerts.get(symbol, []),
                    }
                )
        except (ValueError, KeyError, TypeError) as exc:
            errors.append(
                {"symbol": symbol, "error": str(exc), "latestAlerts": latest_alerts.get(symbol, [])}
            )
    items.sort(
        key=lambda item: (
            not item["isHolding"],
            -len(item["changes"]),
            -abs(item["dailyChangePct"] or 0),
            item["symbol"],
        )
    )
    fingerprint = hashlib.sha256(
        json.dumps(
            [session_date, universe, items, errors, behind_reference, session_gaps],
            sort_keys=True,
            ensure_ascii=False,
            allow_nan=False,
        ).encode()
    ).hexdigest()[:20]
    market_summary = compact_summary(DEFAULT_BENCHMARK, benchmark, benchmark)
    market_summary.pop("checks")
    market_summary["regime"] = benchmark_market_regime(benchmark)
    market_summary["distributionDays25"] = count_distribution_days(benchmark, 25)
    breadth = {
        "available": available,
        "aboveMA50Count": above_ma50_count,
        "aboveMA50Pct": round(above_ma50_count / ma50_known_count, 4) if ma50_known_count else None,
        "trendTemplateCount": template_pass_count,
        "trendTemplatePct": round(template_pass_count / available, 4) if available else None,
        "sixMonthHighCount": six_month_high_count,
        "sixMonthLowCount": six_month_low_count,
    }
    return {
        **metadata(),
        "as_of_session": session_date,
        "previous_session": previous_session,
        "latest_reference_session": latest_reference,
        "snapshot_id": fingerprint,
        "market": market_summary,
        "indices": build_indices_snapshot(session_date),
        "breadth": breadth,
        "marketBreadth": market_universe.get_cached_market_breadth(session_date),
        "sectorLeadership": build_sector_leadership(benchmark, session_date),
        "coverage": {
            "requested": len(universe),
            "available": available,
            "behind_reference": behind_reference,
            "session_gaps": session_gaps,
            "errors": errors,
        },
        "universe": universe,
        "total_items": len(items),
        "items": items[offset : offset + limit],
        "next_offset": offset + limit if offset + limit < len(items) else None,
        "comparison": "Changes are recalculated from cached daily bars, not alert creation timestamps. Historical queries use today's watchlist and manually maintained holding flags.",
        "alerts_note": "latestAlerts contains all messages at each symbol's latest saved alert timestamp (or []). These are current saved alerts, even for historical queries; createdAt is not a trading-session date.",
    }


def get_symbol_analysis(symbol: str, as_of: str | None = None) -> dict[str, Any]:
    symbol, as_of = valid_symbol(symbol), valid_date(as_of)
    frame = read_history(symbol, as_of)
    if frame.empty:
        raise ValueError(
            f"No local history for {symbol} on or before the requested date. Use refresh=true to fetch missing data."
        )
    session = latest_date(frame)
    benchmark = read_history(DEFAULT_BENCHMARK, session)
    rs_rating = market_universe.lookup_symbol_rs_rating(symbol, session)
    data = analyze_frames(symbol, frame, benchmark, market_rs_rating=rs_rating)
    # The report adds paginated OHLCV separately; retain all indicator windows
    # but omit duplicate chart payloads from the analysis section.
    for key in (
        "history",
        "benchmarkHistory",
        "trendSparklineValues",
        "sourceNotes",
    ):
        data.pop(key, None)
    notes = storage.load_symbol_notes() or {}
    return {
        **metadata(),
        "as_of_session": session,
        "requested_as_of": as_of,
        "benchmark_session": latest_date(benchmark),
        "price_mode": market.get_history_price_mode(frame),
        "analysis": data,
        "note": notes.get(symbol),
        "holding_source": "Current manually maintained notes; not a live brokerage position or a historical position snapshot.",
    }


def get_symbol_report(
    symbol: str,
    refresh: bool = False,
    as_of: str | None = None,
    history_limit: int = 60,
    before: str | None = None,
) -> dict[str, Any]:
    """Full technical evidence with opt-in refresh and paginated daily history."""
    symbol, as_of, before = valid_symbol(symbol), valid_date(as_of), valid_date(before)
    if not 1 <= history_limit <= 500:
        raise ValueError("history_limit must be 1..500.")
    cache_status = "cached"
    if refresh:
        cached_frame = market.load_history_cache(symbol, DEFAULT_HISTORY_PERIOD)
        cache_status = "fetched" if cached_frame.empty else "refreshed"
        market.load_history(
            symbol,
            DEFAULT_HISTORY_PERIOD,
            force_refresh=True,
            allow_network=True,
            tiingo_api_key=market.get_tiingo_api_key(),
            require_refresh_success=True,
            respect_refresh_cooldown=False,
        )
        market.clear_symbol_memory_cache(symbol)
    analysis_payload = get_symbol_analysis(symbol, as_of)
    history_payload = get_price_history(
        symbol,
        end_date=analysis_payload["as_of_session"],
        before=before,
        limit=history_limit,
    )
    return {
        **analysis_payload,
        "read_only": not refresh,
        "refresh_status": "succeeded" if refresh else "not_requested",
        "latestAlerts": latest_alerts_by_symbol().get(symbol, []),
        "alerts_note": "Current saved alerts, not restricted by as_of or regenerated by refresh.",
        "cache": {
            "status": cache_status,
            "fetch_policy": "Only refresh=true requests and saves this symbol's daily data, bypassing cooldown. SPY uses its existing cache; watchlist, notes and alerts are not changed. Daily data is not a live quote.",
        },
        "history": {
            "rows": history_payload["rows"],
            "order": history_payload["order"],
            "cached_range": history_payload["cached_range"],
            "has_more": history_payload["has_more"],
            "next_before": history_payload["next_before"],
            "range_note": history_payload["range_note"],
        },
    }


def get_realtime_quote(symbol: str) -> dict[str, Any]:
    """Return a consolidated reference quote with automatic IEX fallback."""
    symbol = valid_symbol(symbol)
    quote = market.load_realtime_quote(symbol, market.get_tiingo_api_key())

    def number(name: str) -> float | None:
        value = quote.get(name)
        if value is None:
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    tiingo_last = number("tngoLast")
    price_field = "tngoLast" if tiingo_last is not None else "last"
    price = tiingo_last if tiingo_last is not None else number("last")
    previous_close = number("prevClose")
    change = price - previous_close if price is not None and previous_close is not None else None
    change_pct = (
        price / previous_close - 1
        if price is not None and previous_close not in (None, 0)
        else None
    )
    timestamp = str(quote.get("timestamp") or "") or None
    quote_timestamp = str(quote.get("quoteTimestamp") or "") or None
    last_sale_timestamp = str(quote.get("lastSaleTimestamp") or "") or None
    age_basis_timestamp = timestamp or quote_timestamp or last_sale_timestamp
    age_seconds = None
    if age_basis_timestamp:
        try:
            parsed = datetime.fromisoformat(age_basis_timestamp.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            age_seconds = round((datetime.now(timezone.utc) - parsed).total_seconds(), 1)
        except ValueError:
            pass

    feed = str(quote.get("_feed") or "iex")
    consolidated = feed == "consolidated"
    return {
        "schema_version": 1,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source": "Tiingo Consolidated Equity Beta" if consolidated else "Tiingo IEX",
        "feed": feed,
        "read_only": True,
        "symbol": symbol,
        "price": price,
        "price_field": price_field,
        "price_type": "derived_consolidated_reference" if consolidated else "iex_reference_or_last",
        "previous_close": previous_close,
        "change": None if change is None else round(change, 6),
        "change_pct": None if change_pct is None else round(change_pct, 6),
        "open": number("open"),
        "high": number("high"),
        "low": number("low"),
        "mid": number("mid") if not consolidated else None,
        "volume": number("volume"),
        "volume_scope": (
            "consolidated_current_provider_session; not guaranteed full-day volume"
            if consolidated
            else "IEX intraday; may become official all-market volume after close"
        ),
        "bid_price": number("bidPrice") if not consolidated else None,
        "bid_size": number("bidSize") if not consolidated else None,
        "ask_price": number("askPrice") if not consolidated else None,
        "ask_size": number("askSize") if not consolidated else None,
        "lq_reference_price": number("lqRefPrice") if consolidated else None,
        "lq_spread": number("lqSpread") if consolidated else None,
        "lq_bid_price": number("lqBidPrice") if consolidated else None,
        "lq_bid_size": number("lqBidSize") if consolidated else None,
        "lq_ask_price": number("lqAskPrice") if consolidated else None,
        "lq_ask_size": number("lqAskSize") if consolidated else None,
        "timestamp": timestamp,
        "quote_timestamp": quote_timestamp,
        "last_sale_timestamp": last_sale_timestamp,
        "age_basis_timestamp": age_basis_timestamp,
        "age_seconds": age_seconds,
        "venue": "consolidated US equity sources" if consolidated else "IEX",
        "fallback_used": not consolidated,
        "limitations": (
            [
                "Tiingo Consolidated Equity is a beta product.",
                "tngoLast is a derived consolidated reference price, not necessarily the last trade.",
                "lq* fields are derived liquidity estimates, not actual NBBO quotes.",
                "Volume can reflect the current provider session and is not guaranteed to be official full-day volume.",
                "Use cached daily closes for reports and historical conclusions; use this quote for immediate questions only.",
            ]
            if consolidated
            else [
                "The consolidated beta feed was unavailable, so this response fell back to IEX.",
                "IEX is a single US exchange, not consolidated whole-market tape.",
                "IEX volume is not total US-market volume during the session.",
                "Small-cap, pre-market and after-hours prices may differ from other venues.",
                "Use cached daily closes for reports and historical conclusions; use this quote for immediate questions only.",
            ]
        ),
    }


def get_price_history(
    symbol: str,
    start_date: str | None = None,
    end_date: str | None = None,
    before: str | None = None,
    limit: int = 60,
) -> dict[str, Any]:
    symbol = valid_symbol(symbol)
    start_date, end_date, before = valid_date(start_date), valid_date(end_date), valid_date(before)
    if not 1 <= limit <= 500:
        raise ValueError("limit must be 1..500.")
    if start_date and end_date and start_date > end_date:
        raise ValueError("start_date must be on or before end_date.")
    frame = read_history(symbol)
    if frame.empty:
        raise ValueError(
            f"{symbol} has no local history. Use get_symbol_report with refresh=true to fetch it."
        )
    cached_start, cached_end = frame["Date"].iloc[0].strftime("%Y-%m-%d"), latest_date(frame)
    mode = market.get_history_price_mode(frame)
    history = add_indicators(frame)
    if start_date:
        history = history.loc[history["Date"] >= pd.Timestamp(start_date)]
    if end_date:
        history = history.loc[history["Date"] <= pd.Timestamp(end_date)]
    if before:
        history = history.loc[history["Date"] < pd.Timestamp(before)]
    rows = serialize_history(history.tail(limit))
    return {
        **metadata(),
        "symbol": symbol,
        "price_mode": mode,
        "cached_range": {"start": cached_start, "end": cached_end},
        "as_of_session": cached_end,
        "rows": rows,
        "order": "oldest_to_newest",
        "has_more": len(history) > limit,
        "next_before": rows[0]["Date"] if len(history) > limit else None,
        "range_note": "start_date/end_date are inclusive; before is exclusive. Pagination returns the newest matching page first. No data beyond the local cache is fetched.",
    }
