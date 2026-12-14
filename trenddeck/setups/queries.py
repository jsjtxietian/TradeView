"""Read-only cache services shared by HTTP and MCP setup endpoints."""

from __future__ import annotations

from typing import Any

import pandas as pd

from trenddeck import market, storage
from trenddeck import universe as market_universe
from trenddeck.queries import latest_date, read_history, valid_date, valid_symbol
from trenddeck.setups.engine import score_setup
from trenddeck.setups.explanations import build_stock_guidance, conditions_markdown, score_reasons
from trenddeck.setups.model import MODEL_VERSION, load_model
from trenddeck.setups.price_volume import price_volume_evidence

_rankings_cache: dict[tuple[Any, ...], dict[str, Any]] = {}


def clear_setup_caches() -> None:
    _rankings_cache.clear()


def valid_setup_type(setup_type: str) -> str:
    if setup_type not in {"base", "pullback", "trend_pullback", "ipo"}:
        raise ValueError("setup_type must be base, pullback, trend_pullback, or ipo")
    return setup_type


def _read_setup_history(
    symbol: str,
    as_of: str | None = None,
    *,
    prefer_market: bool = False,
) -> pd.DataFrame:
    if prefer_market:
        frame = market_universe.load_market_history(symbol, as_of)
        if not frame.empty:
            return frame
        return read_history(symbol, as_of)
    return read_history(symbol, as_of)


def universe_symbols(symbols: list[str] | None, universe: str = "watchlist") -> list[str]:
    if universe not in {"watchlist", "cache", "market", "sp500", "ndx100"}:
        raise ValueError("universe must be watchlist, cache, market, sp500, or ndx100")
    if symbols:
        if len(symbols) > 200:
            raise ValueError("At most 200 symbols")
        return list(dict.fromkeys(valid_symbol(s) for s in symbols))
    if universe == "cache":
        return sorted(
            valid_symbol(p.name.removesuffix("_3y_history.csv"))
            for p in market.STOCK_DIR.glob("*_3y_history.csv")
            if not p.name.startswith("SPY_")
        )
    if universe in {"sp500", "ndx100"}:
        constituents = market_universe.load_index_constituents(universe)
        if not constituents:
            raise ValueError(f"Constituent list for {universe} is unavailable.")
        return constituents
    if universe == "market":
        _, candidates, _ = market_universe.select_market_scan_candidates()
        return candidates
    return [s for s in storage.load_configured_watchlist_symbols() if s != "SPY"]


def _benchmark_regime(benchmark: pd.DataFrame) -> str:
    if len(benchmark) < 200:
        return "unknown"
    close = benchmark["Close"]
    return "uptrend" if close.iloc[-1] > close.tail(50).mean() > close.tail(200).mean() else "mixed_or_weak"


def _compact_base_fields(result: dict[str, Any]) -> dict[str, Any]:
    geometry = result.get("geometry") or {}
    relative = result.get("relative_context") or {}
    stage_info = (result.get("base_context") or {}).get("stage") or {}
    has_base = bool(geometry.get("base_id"))
    return {
        "actionable": bool(result.get("actionable", False)),
        "early_entry_actionable": bool(result.get("early_entry_actionable", False)),
        "entry_signal": result.get("entry_signal", "none"),
        "pattern": result.get("pattern"),
        "trend_phase": result.get("trend_phase"),
        "base_stage": stage_info.get("maturity", "unknown"),
        "leadership": bool(result.get("leadership", False)),
        "rs_rating": result.get("market_rs_rating"),
        "rs_new_high_before_price": bool(relative.get("rs_new_high_before_price", False)),
        "close": result.get("close"),
        "pivot": geometry.get("pivot") if has_base else None,
        "distance_to_pivot": result.get("distance_to_pivot") if has_base else None,
        "tactical_pivot": result.get("tactical_pivot") if has_base else None,
        "tactical_pivot_kind": result.get("tactical_pivot_kind") if has_base else None,
        "invalidation_level": result.get("invalidation_level") if has_base else None,
        "risk_to_structure": result.get("risk_to_structure") if has_base else None,
        "risk_in_atr": result.get("risk_in_atr") if has_base else None,
        "recent_gap_breakout": result.get("recent_gap_breakout"),
        "market_regime": result.get("market_regime", "unknown"),
        "exit_risk": result.get("exit_risk"),
    }


def _compact_ranking_base_fields(row: dict[str, Any]) -> dict[str, Any]:
    geometry = row.get("geometry") or {}
    relative = row.get("relative_context") or {}
    stage_info = (row.get("base_context") or {}).get("stage") or {}
    has_base = bool(geometry.get("base_id"))
    return {
        "actionable": bool(row.get("actionable", False)),
        "early_entry_actionable": bool(row.get("early_entry_actionable", False)),
        "entry_signal": row.get("entry_signal", "none"),
        "pattern": row.get("pattern"),
        "base_stage": stage_info.get("maturity", "unknown"),
        "rs_rating": row.get("market_rs_rating"),
        "rs_new_high_before_price": bool(relative.get("rs_new_high_before_price", False)),
        "close": row.get("close"),
        "pivot": geometry.get("pivot") if has_base else None,
        "invalidation_level": row.get("invalidation_level") if has_base else None,
        "risk_to_structure": row.get("risk_to_structure") if has_base else None,
    }


def get_setup_report(
    symbol: str,
    as_of: str | None = None,
    model_version: str = MODEL_VERSION,
    include_details: bool = False,
    setup_type: str = "base",
    include_chart: bool = False,
) -> dict[str, Any]:
    valid_setup_type(setup_type)
    symbol, as_of = valid_symbol(symbol), valid_date(as_of)
    stock = _read_setup_history(symbol, as_of)
    benchmark = _read_setup_history("SPY", as_of)
    if stock.empty:
        raise ValueError(f"No cached bars for {symbol} at this cutoff")
    cutoff = latest_date(stock)
    model = load_model(model_version)
    from trenddeck.indicators import evaluate_weinstein_stage

    ticker_info = market_universe.load_ticker_metadata().get(symbol)
    stage_context = evaluate_weinstein_stage(stock)
    if setup_type == "pullback":
        from trenddeck.setups.pullback import PullbackSeries, compact_context, fingerprints
        from trenddeck.setups.pullback import conditions_markdown as pullback_conditions

        result = PullbackSeries(stock, benchmark, model).report()
        response = {
            "schema_version": 2,
            "read_only": True,
            "setup_type": setup_type,
            "symbol": symbol,
            "as_of_session": result["as_of_session"],
            "score": None,
            "status": result["status"],
            "reasons": result["reasons"],
            "actionable": result["actionable"],
            "stage_context": stage_context,
            "conditions_markdown": pullback_conditions(),
            "model_version": model.version,
            **fingerprints(model),
            "requested_as_of": as_of,
            "reference_session": latest_date(benchmark),
            "stale": bool(not benchmark.empty and latest_date(benchmark) > cutoff),
            "coverage": {"bars": len(stock), "benchmark_available": not benchmark.empty},
        }
        if ticker_info:
            response["name"] = ticker_info["name"]
            response["asset_type"] = ticker_info["asset_type"]
        response["pullback"] = compact_context(result)
        response["close"] = result["close"]
        if include_details:
            response["details"] = result
        return _finish_report(response, stock, result, setup_type, include_chart, benchmark)
    if setup_type == "trend_pullback":
        from trenddeck.setups.trend_pullback import (
            conditions_markdown as tp_conditions,
        )
        from trenddeck.setups.trend_pullback import (
            evaluate_trend_pullback,
        )
        from trenddeck.setups.trend_pullback import (
            fingerprints as tp_fingerprints,
        )

        rs_rating = market_universe.lookup_symbol_rs_rating(symbol, cutoff)
        result = evaluate_trend_pullback(stock, benchmark, cutoff, model, market_rs_rating=rs_rating)
        response = {
            "schema_version": 2,
            "read_only": True,
            "setup_type": setup_type,
            "symbol": symbol,
            "as_of_session": result["as_of_session"],
            "score": None,
            "status": result["status"],
            "reasons": result["reasons"],
            "actionable": result["actionable"],
            "rs_rating": rs_rating,
            "close": result["close"],
            "support_ma": result["support_ma"],
            "support_level": result["support_level"],
            "support_today": result.get("support_today"),
            "support_session": result.get("pullback_low_session") if result["support_ma"] else None,
            "turn_checks": result.get("turn_checks"),
            "invalidation_level": result["invalidation_level"],
            "risk_to_structure": result["risk_to_structure"],
            "risk_in_atr": result["risk_in_atr"],
            "turned_up": result["turned_up"],
            "stage_context": stage_context,
            "conditions_markdown": tp_conditions(),
            "model_version": model.version,
            **tp_fingerprints(model),
            "requested_as_of": as_of,
            "reference_session": latest_date(benchmark),
            "stale": bool(not benchmark.empty and latest_date(benchmark) > cutoff),
            "coverage": {"bars": len(stock), "benchmark_available": not benchmark.empty},
        }
        if ticker_info:
            response["name"] = ticker_info["name"]
            response["asset_type"] = ticker_info["asset_type"]
        if include_details:
            response["details"] = result
        return _finish_report(response, stock, result, setup_type, include_chart, benchmark)
    if setup_type == "ipo":
        from trenddeck.setups.ipo import (
            conditions_markdown as ipo_conditions,
        )
        from trenddeck.setups.ipo import (
            evaluate_ipo_base,
        )
        from trenddeck.setups.ipo import (
            fingerprints as ipo_fingerprints,
        )

        result = evaluate_ipo_base(stock, benchmark, cutoff, model)
        response = {
            "schema_version": 2,
            "read_only": True,
            "setup_type": setup_type,
            "symbol": symbol,
            "as_of_session": result["as_of_session"],
            "score": None,
            "status": result["status"],
            "reasons": result["reasons"],
            "actionable": result["actionable"],
            "close": result["close"],
            "pivot": result["pivot"],
            "invalidation_level": result["invalidation_level"],
            "risk_to_structure": result["risk_to_structure"],
            "risk_in_atr": result["risk_in_atr"],
            "ipo_base": result["ipo_base"],
            "conditions_markdown": ipo_conditions(),
            "model_version": model.version,
            **ipo_fingerprints(model),
            "requested_as_of": as_of,
            "reference_session": latest_date(benchmark),
            "stale": bool(not benchmark.empty and latest_date(benchmark) > cutoff),
            "coverage": {"bars": len(stock), "benchmark_available": not benchmark.empty},
        }
        if ticker_info:
            response["name"] = ticker_info["name"]
            response["asset_type"] = ticker_info["asset_type"]
        if include_details:
            response["details"] = result
        return _finish_report(response, stock, result, setup_type, include_chart, benchmark)
    rs_rating = market_universe.lookup_symbol_rs_rating(symbol, cutoff)
    result = score_setup(stock, benchmark, cutoff, model, market_rs_rating=rs_rating)
    from trenddeck.setups.trend_pullback import evaluate_trend_pullback

    tp_check = evaluate_trend_pullback(stock, benchmark, cutoff, model, market_rs_rating=rs_rating)
    response = {
        "schema_version": 2,
        "read_only": True,
        "symbol": symbol,
        "as_of_session": result["as_of_session"],
        "score": result["score"],
        "status": result["status"],
        **_compact_base_fields(result),
        "stage_context": stage_context,
        "guidance": build_stock_guidance(result, stage_context, trend_pullback=tp_check),
        "reasons": score_reasons(result, model),
        "conditions_markdown": conditions_markdown(model),
        "model_version": model.version,
        "config_hash": model.config_hash,
        "engine_hash": model.engine_hash,
        "requested_as_of": as_of,
        "reference_session": latest_date(benchmark),
        "stale": bool(not benchmark.empty and latest_date(benchmark) > cutoff),
        "coverage": {"bars": len(stock), "benchmark_available": not benchmark.empty},
    }
    if ticker_info:
        response["name"] = ticker_info["name"]
        response["asset_type"] = ticker_info["asset_type"]
    if include_details:
        response["details"] = {
            **result,
            "model": {"parameters": dict(model.parameters), "weights": dict(model.weights)},
        }
    return _finish_report(response, stock, result, setup_type, include_chart, benchmark, tp_check)


def _finish_report(response, stock, result, setup_type, include_chart, benchmark, trend_pullback=None):
    response["price_volume"] = price_volume_evidence(stock, result, setup_type, trend_pullback)
    if include_chart:
        from trenddeck.setups.chart import render_setup_chart

        response["chart"] = render_setup_chart(stock, response, result, setup_type, benchmark=benchmark)
    return response


def get_setup_rankings(
    as_of: str | None = None,
    symbols: list[str] | None = None,
    universe: str = "watchlist",
    actionable_only: bool = False,
    limit: int = 30,
    offset: int = 0,
    model_version: str = MODEL_VERSION,
    include_details: bool = False,
    setup_type: str = "base",
) -> dict[str, Any]:
    valid_setup_type(setup_type)
    as_of = valid_date(as_of)
    model = load_model(model_version)
    if not 1 <= limit <= 100 or not 0 <= offset <= 10000:
        raise ValueError("limit must be 1..100; offset 0..10000")
    use_market_store = universe in {"market", "sp500", "ndx100"} and not symbols
    db_path = market_universe.get_market_db_path()
    db_mtime = market_universe._db_mtime_ns(db_path) if db_path.exists() else 0
    cache_key = (
        (universe, as_of, setup_type, model.version, model.config_hash, model.engine_hash, str(db_path), db_mtime)
        if use_market_store
        else None
    )
    cached_bundle = _rankings_cache.get(cache_key) if cache_key is not None else None
    if cached_bundle is not None:
        session = cached_bundle["session"]
        benchmark_regime = cached_bundle["market_regime"]
        selected = cached_bundle["selected"]
        rows = list(cached_bundle["rows"])
        excluded = cached_bundle["excluded"]
        total_scored = cached_bundle["total_scored"]
        rs_universe_size = cached_bundle["rs_universe_size"]
    else:
        rs_ratings: dict[str, dict[str, float | int]] = {}
        if universe == "market" and not symbols:
            session, selected, rs_ratings = market_universe.select_market_scan_candidates(
                as_of,
                setup_type=setup_type,
            )
            benchmark = _read_setup_history("SPY", session, prefer_market=True)
        elif universe in {"sp500", "ndx100"} and not symbols:
            selected = universe_symbols(None, universe)
            benchmark = _read_setup_history("SPY", as_of, prefer_market=True)
            if not benchmark.empty:
                try:
                    _, rs_ratings, _ = market_universe.get_cached_market_rs_ratings(latest_date(benchmark))
                except ValueError:
                    rs_ratings = {}
        else:
            selected = universe_symbols(symbols, universe)
            benchmark = read_history("SPY", as_of)
            if not benchmark.empty and db_path.exists():
                try:
                    _, rs_ratings, _ = market_universe.get_cached_market_rs_ratings(latest_date(benchmark))
                except ValueError:
                    rs_ratings = {}
        if benchmark.empty:
            raise ValueError("SPY cache required to establish a common ranking session")
        session = latest_date(benchmark)
        benchmark_regime = _benchmark_regime(benchmark)
        rows, excluded = [], []
        for symbol in selected:
            try:
                frame = _read_setup_history(symbol, session, prefer_market=use_market_store)
                if frame.empty:
                    excluded.append({"symbol": symbol, "reason": "missing"})
                    continue
                if latest_date(frame) != session:
                    excluded.append({"symbol": symbol, "reason": "stale", "latest_session": latest_date(frame)})
                    continue
                # Missing middle sessions can distort contractions and rolling windows.
                expected = benchmark.Date.tail(253)
                expected = expected[expected >= frame.Date.iloc[0]]
                if not expected.isin(frame.Date).all():
                    excluded.append({"symbol": symbol, "reason": "missing_sessions"})
                    continue
                sym_rs = (
                    int(rs_ratings[symbol]["rs_rating"])
                    if symbol in rs_ratings
                    else market_universe.lookup_symbol_rs_rating(symbol, session)
                )
                if setup_type == "pullback":
                    from trenddeck.setups.pullback import PullbackSeries

                    report = PullbackSeries(frame, benchmark, model).report()
                    report["market_rs_rating"] = sym_rs
                elif setup_type == "trend_pullback":
                    from trenddeck.setups.trend_pullback import evaluate_trend_pullback

                    report = evaluate_trend_pullback(frame, benchmark, session, model, market_rs_rating=sym_rs)
                elif setup_type == "ipo":
                    from trenddeck.setups.ipo import evaluate_ipo_base

                    report = evaluate_ipo_base(frame, benchmark, session, model)
                else:
                    report = score_setup(frame, benchmark, model=model, market_rs_rating=sym_rs)
                if report["status"] in {"insufficient_history", "not_ipo_window"}:
                    excluded.append({"symbol": symbol, "reason": report["status"], "bars": len(frame)})
                    continue
                rows.append({"symbol": symbol, **report})
            except (ValueError, OSError, KeyError) as exc:
                excluded.append({"symbol": symbol, "reason": "invalid_data", "detail": str(exc)})
        if setup_type == "pullback":
            from trenddeck.setups.pullback import STATUS_ORDER

            rows.sort(key=lambda r: (STATUS_ORDER[r["status"]], r["symbol"]))
        elif setup_type == "trend_pullback":
            from trenddeck.setups.trend_pullback import STATUS_ORDER as TP_STATUS_ORDER

            rows.sort(key=lambda r: (TP_STATUS_ORDER[r["status"]], -(r.get("market_rs_rating") or 0), r["symbol"]))
        elif setup_type == "ipo":
            from trenddeck.setups.ipo import STATUS_ORDER as IPO_STATUS_ORDER

            rows.sort(key=lambda r: (IPO_STATUS_ORDER[r["status"]], r["symbol"]))
        else:
            rows.sort(key=lambda r: (-r["score"], r["symbol"]))
        total_scored = len(rows)
        for i, row in enumerate(rows):
            row["universe_rank"] = i + 1
            if setup_type == "base":
                row["percentile"] = round(100 * (len(rows) - 1 - i) / max(len(rows) - 1, 1), 2)
        rs_universe_size = sum(1 for info in rs_ratings.values() if info.get("rs_benchmark_member", True))
        if cache_key is not None:
            if len(_rankings_cache) > 12:
                _rankings_cache.clear()
            _rankings_cache[cache_key] = {
                "session": session,
                "market_regime": benchmark_regime,
                "selected": selected,
                "rows": list(rows),
                "excluded": excluded,
                "total_scored": total_scored,
                "rs_universe_size": rs_universe_size,
            }
    if actionable_only:
        rows = [r for r in rows if r.get("actionable")]
    ticker_meta = market_universe.load_ticker_metadata()
    items = []
    for row in rows[offset : offset + limit]:
        item = {
            "symbol": row["symbol"],
            "rank": row["universe_rank"],
            "score": row["score"],
            "status": row["status"],
            "reasons": row["reasons"] if setup_type != "base" else score_reasons(row, model),
        }
        info = ticker_meta.get(row["symbol"])
        if info:
            item["name"] = info["name"]
            item["asset_type"] = info["asset_type"]
        if setup_type == "pullback":
            from trenddeck.setups.pullback import compact_context

            item["actionable"] = row["actionable"]
            item["rs_rating"] = row.get("market_rs_rating")
            item["pullback"] = compact_context(row)
        elif setup_type == "trend_pullback":
            item["actionable"] = row["actionable"]
            item["rs_rating"] = row.get("market_rs_rating")
            item["close"] = row.get("close")
            item["support_ma"] = row.get("support_ma")
            item["support_level"] = row.get("support_level")
            item["invalidation_level"] = row.get("invalidation_level")
            item["risk_to_structure"] = row.get("risk_to_structure")
            item["turned_up"] = row.get("turned_up")
        elif setup_type == "ipo":
            item["actionable"] = row["actionable"]
            item["close"] = row.get("close")
            item["pivot"] = row.get("pivot")
            item["invalidation_level"] = row.get("invalidation_level")
            item["risk_to_structure"] = row.get("risk_to_structure")
            item["ipo_base"] = row.get("ipo_base")
        else:
            item.update(_compact_ranking_base_fields(row))
        if include_details:
            item["details"] = row
        items.append(item)
    response = {
        "schema_version": 2,
        "model_version": model.version,
        "config_hash": model.config_hash,
        "engine_hash": model.engine_hash,
        "read_only": True,
        "requested_as_of": as_of,
        "as_of_session": session,
        "market_regime": benchmark_regime,
        "universe_source": "explicit_symbols" if symbols else universe,
        "historical_universe": "current_membership_not_point_in_time",
        "coverage": {"requested": len(selected), "scored": total_scored, "excluded": excluded},
        "total": len(rows),
        "items": items,
        "conditions_markdown": conditions_markdown(model),
        "next_offset": offset + limit if offset + limit < len(rows) else None,
    }
    if use_market_store:
        response["market_rs_universe_size"] = rs_universe_size
    if include_details:
        response["details"] = {
            "universe": selected,
            "model": {"parameters": dict(model.parameters), "weights": dict(model.weights)},
        }
    if setup_type == "pullback":
        from trenddeck.setups.pullback import conditions_markdown as pullback_conditions
        from trenddeck.setups.pullback import fingerprints

        response.update(
            setup_type=setup_type,
            conditions_markdown=pullback_conditions(),
            ordering="status_then_symbol_not_quality_score",
            **fingerprints(model),
        )
    elif setup_type == "trend_pullback":
        from trenddeck.setups.trend_pullback import (
            conditions_markdown as tp_conditions,
        )
        from trenddeck.setups.trend_pullback import (
            fingerprints as tp_fingerprints,
        )

        response.update(
            setup_type=setup_type,
            conditions_markdown=tp_conditions(),
            ordering="status_then_rs_not_quality_score",
            **tp_fingerprints(model),
        )
    elif setup_type == "ipo":
        from trenddeck.setups.ipo import (
            conditions_markdown as ipo_conditions,
        )
        from trenddeck.setups.ipo import (
            fingerprints as ipo_fingerprints,
        )

        response.update(
            setup_type=setup_type,
            conditions_markdown=ipo_conditions(),
            ordering="status_then_symbol_not_quality_score",
            **ipo_fingerprints(model),
        )
    return response


def get_setup_backtest(
    start: str,
    end: str,
    symbols: list[str] | None = None,
    universe: str = "watchlist",
    horizon: int = 20,
    step: int = 20,
    top_n: int = 10,
    cost_bps: float = 10,
    holdout_start: str | None = None,
    model_version: str = MODEL_VERSION,
    include_event_records: bool = False,
) -> dict[str, Any]:
    from trenddeck.setups.research import evaluate_rankings

    start, end, holdout_start = valid_date(start), valid_date(end), valid_date(holdout_start)
    if not start or not end or start > end:
        raise ValueError("start and end must be valid ordered dates")
    if not 5 <= horizon <= 60 or not 5 <= step <= 60 or not 1 <= top_n <= 30:
        raise ValueError("horizon/step must be 5..60; top_n 1..30")
    if not 0 <= cost_bps <= 100 or not pd.notna(cost_bps):
        raise ValueError("cost_bps must be finite and 0..100 per side")
    if holdout_start and not start < holdout_start <= end:
        raise ValueError("holdout_start must be after start and no later than end")
    benchmark = read_history("SPY", end)
    if benchmark.empty:
        raise ValueError("SPY cache required")
    selected = universe_symbols(symbols, universe)
    frames, excluded = {}, []
    for symbol in selected:
        try:
            f = read_history(symbol, end)
            if f.empty:
                excluded.append({"symbol": symbol, "reason": "missing"})
            else:
                frames[symbol] = f
        except (ValueError, OSError, KeyError) as exc:
            excluded.append({"symbol": symbol, "reason": str(exc)})
    result = evaluate_rankings(
        frames,
        benchmark,
        start,
        end,
        horizon,
        step,
        top_n,
        cost_bps,
        holdout_start,
        load_model(model_version),
    )
    result["coverage"]["load_excluded"] = excluded
    result["universe"] = selected
    event_records = result["pivot_events"]["records"]
    result["pivot_events"]["record_count"] = len(event_records)
    result["pivot_events"]["records_included"] = include_event_records
    if not include_event_records:
        del result["pivot_events"]["records"]
    return result
