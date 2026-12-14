"""Causal damage and relative-market evidence, kept separate from pattern rewards.

A lower low is not automatically a broken base: reclaimed shakeouts and repaired
right sides are recorded separately. Thresholds are engineering hypotheses.
"""

from __future__ import annotations

from typing import Any, Mapping

import numpy as np
import pandas as pd


def equity_stop_check(report: Mapping[str, Any], entry_price: float | None = None) -> dict[str, Any]:
    """Compare a stock's structure with an 8% loss limit without inferring a position."""
    kind = report.get("asset_type")
    if kind not in {"CS", "ADRC"}:
        return {"status": "not_applicable" if kind else "unknown_asset"}
    close = report.get("close")
    if not close or close <= 0:
        return {"status": "missing_price"}
    reference = close if entry_price is None else entry_price
    if not np.isfinite(reference) or reference <= 0:
        raise ValueError("entry_price must be finite and positive")
    limit = round(reference * 0.92, 10)
    level = report.get("invalidation_level")
    if report.get("setup_type") == "trend_pullback" and report.get("status") not in {
        "waiting_turn", "stabilizing", "turned_up"
    }:
        level = None
    repair = report.get("pullback") or {}
    if repair.get("base_role") == "active" and repair.get("support_distance") is not None:
        level = close * (1 - repair["support_distance"])
    evidence = report.get("price_volume") or {}
    atr = evidence.get("atr20_pct")
    room = (close - limit) / (close * atr) if atr and atr > 0 else None

    def within_limit(price):
        if price is None or price <= 0:
            return None
        return bool(limit <= round(price, 10) < reference)

    turn_level = (evidence.get("pullback") or {}).get("invalidation_level")
    return {
        "status": "reference_only" if entry_price is None else "entry_supplied",
        "reference_price": reference,
        "loss_limit": 0.08,
        "stop_price": limit,
        "close_at_or_below_stop": None if entry_price is None else bool(close <= limit),
        "structure_within_limit": within_limit(level),
        "pullback_within_limit": within_limit(turn_level),
        "remaining_atr": round(room, 3) if room is not None else None,
        "high_volatility": bool(atr >= 0.04) if atr else None,
        "less_than_two_atr": bool(room < 2 - 1e-10) if room is not None and room > 0 else None,
    }


def structure_risk(
    close: np.ndarray,
    high: np.ndarray,
    low: np.ndarray,
    volume: np.ndarray,
    trp: np.ndarray,
    ma: dict[int, np.ndarray],
    swings: list[dict[str, Any]],
    dates: np.ndarray,
    index: int,
    geometry: dict[str, Any],
    p: Mapping[str, float],
    *,
    open_prices: np.ndarray | None = None,
) -> dict[str, Any]:
    i = index

    def date(j: int) -> str:
        return str(dates[j])[:10]

    atr = float(np.mean(trp[i - 20 : i]))
    clv = (close[i] - low[i]) / max(high[i] - low[i], 1e-8)
    previous_low = float(low[i - 5 : i].min())
    shakeout = bool(low[i] < previous_low and close[i] > previous_low and clv >= 0.6)
    confirmed = [s for s in swings if s["confirmed_index"] <= i and s["index"] >= i - 80]
    highs = [s for s in confirmed if s["kind"] == "high"][-2:]
    lows = [s for s in confirmed if s["kind"] == "low"][-2:]
    tolerance = p["risk_swing_tolerance"]
    lower_highs = len(highs) == 2 and high[highs[-1]["index"]] < high[highs[0]["index"]] * (1 - tolerance)
    lower_lows = len(lows) == 2 and low[lows[-1]["index"]] < low[lows[0]["index"]] * (1 - tolerance)
    last_high = float(high[highs[-1]["index"]]) if highs else None
    last_low = float(low[lows[-1]["index"]]) if lows else None
    ma20_up = bool(ma[20][i] > ma[20][i - 5])
    # A genuine new right-side pause may repair an old descending sequence.
    pause_start = geometry.get("pause_start", "")
    new_pause = bool(
        lows
        and geometry.get("terminal_available", False)
        and pause_start > date(lows[-1]["index"])
        and geometry.get("pause_width", 1) <= p["max_pause_width"]
        and geometry.get("pause_bars", 0) >= 5
        and geometry.get("pattern", "none") != "none"
        and geometry.get("pattern_strength", 0) >= p["structure_min_strength"]
        and -0.08 <= geometry.get("pause_drift", float("inf")) <= 0.04
        and low[i - 4 : i + 1].min() > last_low
        and close[i] > ma[20][i]
        and ma20_up
    )
    reclaimed_high = last_high is not None and close[i] >= last_high
    descending = bool(lower_highs and lower_lows and not reclaimed_high and not new_pause)
    # Compare the last rally high with its preceding low and with the earlier high.
    failed_rebound = False
    rebound_support = None
    if highs:
        last_hi = highs[-1]["index"]
        preceding = [s for s in confirmed if s["kind"] == "low" and s["index"] < last_hi]
        if preceding and i - last_hi <= 20:
            rebound_support = float(low[preceding[-1]["index"]])
            rally = high[last_hi] / rebound_support - 1
            failed_rebound = bool(
                rally >= 2 * atr and close[i] < rebound_support * (1 - tolerance) and not new_pause
            )
    # Daily lower-low runs need material damage and weak closes, not tiny wick noise.
    run = 0
    active_run = None
    for j in range(i - 7, i + 1):
        run = run + 1 if low[j] < low[j - 1] else 0
        if run >= 3:
            start = j - run
            decline = close[j] / close[start] - 1
            weak_closes = int(np.sum(np.diff(close[start : j + 1]) < 0))
            # Freeze materiality before the run: subsequent wide bars must not
            # erase an unreclaimed decline by inflating today's volatility.
            event_atr = float(np.mean(trp[max(0, start - 20) : start]))
            prior_vol_avg = float(np.mean(volume[max(0, start - 50) : start])) if start > 0 else 0.0
            run_vol_avg = float(np.mean(volume[start + 1 : j + 1]))
            last_clv = float((close[j] - low[j]) / max(high[j] - low[j], 1e-8))
            supportive_last_bar = bool(last_clv >= 0.6 and close[j] >= close[j - 1])
            volume_expanding = bool(
                prior_vol_avg > 0
                and (run_vol_avg >= prior_vol_avg * 1.1 or volume[j] > volume[j - 1] > volume[j - 2])
            )
            if (
                decline <= -p["risk_lower_low_atr"] * event_atr
                and weak_closes >= 2
                and close[i] < close[start]
                and not supportive_last_bar
            ):
                active_run = {
                    "start": date(start),
                    "end": date(j),
                    "comparisons": run,
                    "decline": float(decline),
                    "reclaim_level": float(close[start]),
                    "prior_true_range_pct": event_atr,
                    "volume_expanding": volume_expanding,
                    "supportive_last_bar": supportive_last_bar,
                }
    # A completed recovery clears the daily warning; a wick reclaim alone does not
    # erase an earlier multi-day breakdown.
    selloffs = []
    for j in range(i - 9, i + 1):
        day_atr = float(np.mean(trp[j - 20 : j]))
        change = close[j] / close[j - 1] - 1
        if change <= -max(p["risk_selloff_min"], p["risk_selloff_atr"] * day_atr):
            selloffs.append(
                {
                    "date": date(j),
                    "return": float(change),
                    "volume_ratio": float(volume[j] / max(volume[j - 50 : j].mean(), 1)),
                    "reclaim_level": float(close[j - 1]),
                }
            )
    repeated = bool(len(selloffs) >= 2 and close[i] < selloffs[0]["reclaim_level"])
    # Serial Gapper check (Momentum Masters S8-3 / Think & Trade Ch.6):
    # Track material overnight downside gaps over the trailing 126 sessions (percentage-based, scale-invariant).
    downside_gaps = []
    gap_lookback_start = max(1, i - 125)
    for j in range(gap_lookback_start, i + 1):
        if close[j - 1] <= 0:
            continue
        bar_drop = close[j] / close[j - 1] - 1
        if open_prices is not None and len(open_prices) > j:
            open_gap = float(open_prices[j] / close[j - 1] - 1)
            if open_gap <= -0.04 and close[j] < close[j - 1]:
                downside_gaps.append({"date": date(j), "gap": round(open_gap, 4), "return": round(float(bar_drop), 4)})
        else:
            gap_down = float(high[j] / close[j - 1] - 1)
            if gap_down <= -0.02 or (bar_drop <= -0.08 and (high[j] - low[j]) / close[j - 1] < abs(bar_drop) * 0.75):
                g_val = gap_down if gap_down <= -0.02 else float(bar_drop)
                downside_gaps.append({"date": date(j), "gap": round(g_val, 4), "return": round(float(bar_drop), 4)})
    downside_gap_risk = {
        "downside_gaps_126": len(downside_gaps),
        "max_downside_gap_126": round(min((g["gap"] for g in downside_gaps), default=0.0), 4)
        if downside_gaps
        else None,
        "is_serial_gapper": len(downside_gaps) >= 2,
        "events": downside_gaps[-5:],
    }
    intermediate_down = bool(
        close[i] < ma[50][i] and ma[50][i] < ma[50][i - 10] and close[i] < ma[20][i] and not ma20_up
    )
    extension_atr = float((close[i] / ma[20][i] - 1) / max(atr, 1e-8))
    blocks = []
    if descending:
        blocks.append("unrepaired_lower_highs_and_lower_lows")
    if failed_rebound:
        blocks.append("failed_rebound_below_prior_low")
    if active_run and close[i] < ma[20][i]:
        blocks.append("material_lower_low_sequence")
    if repeated:
        blocks.append("repeated_unrepaired_selloffs")
    if intermediate_down:
        blocks.append("falling_intermediate_trend")
    return {
        "blocks": blocks,
        "shakeout_reclaimed_today": shakeout,
        "lower_highs": bool(lower_highs),
        "lower_lows": bool(lower_lows),
        "last_confirmed_high": last_high,
        "last_confirmed_low": last_low,
        "reclaimed_last_high": bool(reclaimed_high),
        "new_right_side_pause": new_pause,
        "failed_rebound_support": rebound_support,
        "active_lower_low_run": active_run,
        "severe_selloffs_10": selloffs,
        "downside_gap_risk": downside_gap_risk,
        "intermediate_downtrend": intermediate_down,
        "ma20_extension_atr": extension_atr,
        "overextended_in_own_range": bool(extension_atr > p["risk_extension_atr"]),
    }


def relative_context(aligned: pd.DataFrame, p: Mapping[str, float]) -> dict[str, Any]:
    """Match stock and SPY over the exact same sessions and market drawdown episode."""
    if len(aligned) < 64:
        return {"available": False}
    a = aligned.tail(64)
    stock, benchmark = a.Close_x.to_numpy(float), a.Close_y.to_numpy(float)
    rs = stock / benchmark
    change21 = float(rs[-1] / rs[-22] - 1)
    slope21 = float(np.polyfit(np.arange(21), np.log(rs[-21:]), 1)[0])
    rolling_peak = np.maximum.accumulate(benchmark)
    drawdowns = 1 - benchmark / rolling_peak
    trough = int(np.argmax(drawdowns))
    peak = int(np.argmax(benchmark[: trough + 1]))
    market_dd = float(drawdowns[trough])
    same_episode = stock[peak : trough + 1]
    stock_dd = float(np.max(1 - same_episode / np.maximum.accumulate(same_episode)))
    active_episode = market_dd >= p["rs_drawdown_floor"]
    ratios = stock_dd / market_dd if active_episode else None
    recent_stock_return = np.diff(stock) / stock[:-1]
    recent_benchmark_return = np.diff(benchmark) / benchmark[:-1]
    down = recent_benchmark_return <= -0.005
    downside_capture = (
        float(recent_stock_return[down].mean() / recent_benchmark_return[down].mean())
        if down.sum() >= 5
        else None
    )
    rs_at_63_high = bool(rs[-1] >= rs.max())
    price_below_63_high = bool(stock[-1] < stock.max() * 0.98)
    rs_new_high_before_price = bool(rs_at_63_high and price_below_63_high)
    rs_126_high = None
    if len(aligned) >= 126:
        a126 = aligned.tail(126)
        s126 = a126.Close_x.to_numpy(float)
        b126 = a126.Close_y.to_numpy(float)
        rs126 = s126 / b126
        rs_126_high = bool(rs126[-1] >= rs126.max())
        if rs_126_high and s126[-1] < s126.max() * 0.98:
            rs_new_high_before_price = True
    return {
        "available": True,
        "relative_return_21": change21,
        "rs_log_slope_21": slope21,
        "rs_distance_from_63_high": float(rs[-1] / rs.max() - 1),
        "rs_at_63_high": rs_at_63_high,
        "rs_at_126_high": rs_126_high,
        "rs_new_high_before_price": rs_new_high_before_price,
        "rs_improving_21": bool(change21 > 0 and slope21 > 0),
        "market_drawdown_63": market_dd,
        "stock_drawdown_same_episode": stock_dd,
        "market_episode_start": a.Date.iloc[peak].strftime("%Y-%m-%d"),
        "market_episode_low": a.Date.iloc[trough].strftime("%Y-%m-%d"),
        "drawdown_comparison_active": active_episode,
        "drawdown_ratio": ratios,
        "excessive_relative_damage": bool(active_episode and ratios > p["rs_drawdown_multiplier"]),
        "downside_capture": downside_capture,
        "down_market_sessions": int(down.sum()),
    }


def exit_risk_context(
    close: np.ndarray,
    high: np.ndarray,
    low: np.ndarray,
    volume: np.ndarray,
    trp: np.ndarray,
    ma: dict[int, np.ndarray],
    index: int,
    *,
    pivot: float | None = None,
    recent_breakout: bool = False,
    breakout_index: int | None = None,
    floor: float | None = None,
    base_stage: str | None = None,
    dates: np.ndarray | None = None,
) -> dict[str, Any]:
    """Stateless, causal sell/breakdown & post-breakout risk facts requiring no position bookkeeping."""
    i = int(index)
    if i < 0 or i >= len(close) or close[i] <= 0:
        return {
            "severity": "unknown",
            "sell_posture": "unknown",
            "signals": [],
            "below_ma10": False,
            "ma10_break_steep_trend": False,
            "below_ma50": False,
            "below_ma50_sessions": 0,
            "weekly_below_ma50": None,
            "ma50_heavy_volume_break": False,
            "ma20_break_turning_down": False,
            "failed_breakout_below_pivot": False,
            "normal_pivot_retest": False,
            "low_vol_out_high_vol_in": False,
            "tennis_ball_action": False,
            "key_reversal_bar": False,
            "churning_day": False,
            "largest_down_day_in_63d": False,
            "climax_warning": False,
            "early_stage_power_move": False,
            "post_breakout_violations": [],
            "drawdown_from_63d_high_pct": None,
            "drawdown_from_63d_high_atr": None,
        }

    ma50 = ma.get(50)
    ma20 = ma.get(20)
    ma10_val = float(np.mean(close[i - 9 : i + 1])) if i >= 9 else np.nan
    below_ma10 = bool(np.isfinite(ma10_val) and close[i] < ma10_val)
    latest_clv = float((close[i] - low[i]) / max(high[i] - low[i], 1e-8))
    latest_vol_ma50 = float(np.mean(volume[max(0, i - 50) : i])) if i >= 20 else 0.0
    latest_vol_ratio = float(volume[i] / latest_vol_ma50) if latest_vol_ma50 > 0 else 0.0

    # Zanger MA10 break matters specifically during a steep momentum ascent.
    steep_run = bool(
        (i >= 15 and close[i - 15] > 0 and float(np.max(high[i - 15 : i + 1])) / close[i - 15] - 1 >= 0.15)
        or (i >= 30 and close[i - 30] > 0 and float(np.max(high[i - 30 : i + 1])) / close[i - 30] - 1 >= 0.25)
    )
    ma10_break_steep_trend = bool(below_ma10 and steep_run and latest_clv < 0.45)

    below_ma50 = bool(ma50 is not None and np.isfinite(ma50[i]) and close[i] < ma50[i])
    below_ma50_sessions = 0
    if below_ma50 and ma50 is not None:
        j = i
        while j >= 0 and np.isfinite(ma50[j]) and close[j] < ma50[j]:
            below_ma50_sessions += 1
            j -= 1

    # Weekly (completed Friday) close below 50-day MA (10-week MA proxy)
    weekly_below_ma50: bool | None = None
    if dates is not None and ma50 is not None and i >= 50:
        dt_index = pd.DatetimeIndex(dates[: i + 1])
        fridays = np.flatnonzero(dt_index.weekday == 4)
        if len(fridays):
            last_fri = int(fridays[-1])
            if np.isfinite(ma50[last_fri]):
                weekly_below_ma50 = bool(close[last_fri] < ma50[last_fri])

    ma50_heavy_volume_break = False
    if below_ma50 and ma50 is not None and i >= 50:
        for j in range(max(50, i - 4), i + 1):
            if not np.isfinite(ma50[j]) or close[j] >= ma50[j]:
                continue
            prior_vol = float(np.mean(volume[j - 50 : j]))
            clv = (close[j] - low[j]) / max(high[j] - low[j], 1e-8)
            if prior_vol > 0 and volume[j] >= 1.25 * prior_vol and clv < 0.5:
                ma50_heavy_volume_break = True
                break

    ma20_break_turning_down = bool(
        ma20 is not None
        and i >= 5
        and np.isfinite(ma20[i])
        and np.isfinite(ma20[i - 5])
        and close[i] < ma20[i]
        and ma20[i] < ma20[i - 5]
    )

    high_63 = float(np.max(high[max(0, i - 62) : i + 1]))
    dd_pct = float(max(0.0, 1.0 - close[i] / high_63)) if high_63 > 0 else None
    atr_slice = trp[max(0, i - 20) : i] if i > 0 else trp[: i + 1]
    atr20 = float(np.nanmean(atr_slice)) if len(atr_slice) and np.isfinite(atr_slice).any() else 0.0
    dd_atr = float((high_63 - close[i]) / (close[i] * atr20)) if high_63 > 0 and atr20 > 0 else None

    # Distinguish a quiet, shallow pivot retest (Momentum Masters S4-18) from a damaged/heavy breakout failure.
    below_pivot = bool(recent_breakout and pivot is not None and pivot > 0 and close[i] < pivot)
    below_ma20_now = bool(ma20 is not None and np.isfinite(ma20[i]) and close[i] < ma20[i])
    below_floor_now = bool(floor is not None and floor > 0 and close[i] < floor)
    deep_below_pivot = bool(pivot is not None and pivot > 0 and close[i] < pivot * 0.97)
    normal_pivot_retest = bool(
        below_pivot
        and not deep_below_pivot
        and not below_ma20_now
        and not below_ma50
        and not below_floor_now
        and latest_vol_ratio < 1.15
        and latest_clv >= 0.40
    )
    failed_breakout = bool(below_pivot and not normal_pivot_retest)

    # Post-breakout price/volume action when breakout_index is available within the last 12 bars
    low_vol_out_high_vol_in = False
    tennis_ball_action = False
    post_breakout_violations: list[str] = []
    if recent_breakout and breakout_index is not None and 0 < breakout_index < i and i - breakout_index <= 12:
        b = int(breakout_index)
        b_prior_vol = float(np.mean(volume[max(0, b - 50) : b])) if b >= 20 else 0.0
        b_vol_ratio = float(volume[b] / b_prior_vol) if b_prior_vol > 0 else 1.5
        post_slice = range(b + 1, i + 1)
        if b_vol_ratio < 1.35:
            for j in post_slice:
                p_vol = float(np.mean(volume[max(0, j - 50) : j])) if j >= 20 else 0.0
                j_clv = float((close[j] - low[j]) / max(high[j] - low[j], 1e-8))
                if close[j] < close[j - 1] and volume[j] > volume[b] and p_vol > 0 and volume[j] >= 1.25 * p_vol and j_clv < 0.5:
                    low_vol_out_high_vol_in = True
                    break
        # Tennis ball action (Think & Trade Ch.1): brief pullback (1-8 bars) on lighter volume after breakout,
        # holding floor/MA50, followed by snapback to/above breakout-window high on strong close.
        if i - b >= 2 and not below_ma50 and not below_floor_now:
            had_pullback = any(close[j] < close[j - 1] for j in range(b + 1, i))
            prior_peak = float(np.max(high[b:i]))
            pullback_vols = [volume[j] for j in range(b + 1, i) if close[j] < close[j - 1]]
            quiet_pullback = bool(pullback_vols and b_prior_vol > 0 and np.mean(pullback_vols) < b_prior_vol * 1.05)
            if had_pullback and quiet_pullback and close[i] >= prior_peak * 0.995 and latest_clv >= 0.65:
                tennis_ball_action = True

        if low_vol_out_high_vol_in:
            post_breakout_violations.append("low_vol_out_high_vol_in")
        if below_ma20_now:
            post_breakout_violations.append("below_ma20_after_breakout")
        if ma50_heavy_volume_break:
            post_breakout_violations.append("below_ma50_heavy_volume")
        # 3+ lower lows after breakout on rising volume or weak close
        ll_run = 0
        for j in post_slice:
            ll_run = ll_run + 1 if low[j] < low[j - 1] else 0
            if ll_run >= 3:
                j_clv = float((close[j] - low[j]) / max(high[j] - low[j], 1e-8))
                p_vol = float(np.mean(volume[max(0, j - 50) : j])) if j >= 20 else 0.0
                if j_clv < 0.5 and (p_vol == 0 or volume[j] >= p_vol * 1.0):
                    post_breakout_violations.append("three_lower_lows_no_support")
                    break
        if i - b >= 4:
            post_clvs = [
                float((close[j] - low[j]) / max(high[j] - low[j], 1e-8))
                for j in post_slice
            ]
            if sum(x < 0.5 for x in post_clvs) > sum(x >= 0.5 for x in post_clvs) and close[i] <= close[b]:
                post_breakout_violations.append("more_bad_closes_than_good")

    # High-volume topping & distribution action (detectable BEFORE MA20/MA50 break)
    key_reversal_bar = False
    churning_day = False
    largest_down_day_in_63d = False
    if i >= 50:
        for j in range(max(50, i - 4), i + 1):
            p_vol = float(np.mean(volume[j - 50 : j]))
            if p_vol <= 0:
                continue
            vr = float(volume[j] / p_vol)
            ret = float(close[j] / close[j - 1] - 1)
            clv = float((close[j] - low[j]) / max(high[j] - low[j], 1e-8))
            day_atr = float(np.mean(trp[j - 20 : j])) if j >= 20 else atr20
            bar_spread = float((high[j] - low[j]) / max(close[j - 1], 1e-8))
            near_20d_high = bool(high[j] >= float(np.max(high[j - 20 : j])) * 0.995)
            # Key Reversal Bar (Zanger / Minervini): new 20d high, reverses to close down in bottom 30% on >=1.5x vol
            if near_20d_high and ret < 0 and clv <= 0.30 and vr >= 1.5 and bar_spread >= max(0.02, 1.4 * day_atr):
                key_reversal_bar = True
            # Churning / Stalling (O'Neil / Minervini): heavy volume near highs with tiny net progress & weak close
            if near_20d_high and vr >= 1.5 and -0.005 <= ret <= 0.012 and clv < 0.45:
                churning_day = True
            # Largest single-day decline in 63 sessions on heavy volume & weak close
            if j >= 64:
                prior_rets = close[j - 63 : j] / close[j - 64 : j - 1] - 1
                worst_prior = float(np.min(prior_rets))
                if ret < 0 and ret <= worst_prior and ret <= -max(0.04, 1.8 * day_atr) and vr >= 1.25 and clv < 0.45:
                    largest_down_day_in_63d = True

    # Climax Run vs Early Stage Exception (Think & Trade Ch.9 / Momentum Masters S9-15, S9-20)
    climax_warning = False
    early_stage_power_move = False
    if i >= 16:
        best_surge = max(
            float(close[i] / close[i - w] - 1)
            for w in range(5, 16)
            if close[i - w] > 0
        )
        up_ratio_10 = float(np.mean(np.diff(close[i - 10 : i + 1]) > 0))
        ext_ma50 = bool(ma50 is not None and np.isfinite(ma50[i]) and ma50[i] > 0 and close[i] / ma50[i] - 1 >= 0.20)
        if best_surge >= 0.25 and up_ratio_10 >= 0.70:
            if base_stage == "early" and not key_reversal_bar and not churning_day:
                early_stage_power_move = True
            elif base_stage in {"late", "mature"} or ext_ma50:
                climax_warning = True

    signals: list[str] = []
    if failed_breakout:
        signals.append("failed_breakout_below_pivot")
    if normal_pivot_retest:
        signals.append("normal_pivot_retest")
    if low_vol_out_high_vol_in:
        signals.append("low_vol_out_high_vol_in")
    if ma50_heavy_volume_break:
        signals.append("ma50_heavy_volume_break")
    if below_ma50_sessions >= 3:
        signals.append("sustained_below_ma50")
    if weekly_below_ma50:
        signals.append("weekly_close_below_ma50")
    if ma20_break_turning_down:
        signals.append("ma20_break_turning_down")
    if ma10_break_steep_trend:
        signals.append("ma10_break_steep_trend")
    if key_reversal_bar:
        signals.append("high_volume_key_reversal")
    if churning_day:
        signals.append("high_volume_churning")
    if largest_down_day_in_63d:
        signals.append("largest_down_day_on_volume")
    if climax_warning:
        signals.append("late_stage_climax_run")
    if dd_atr is not None and dd_atr >= 3.5:
        signals.append("deep_atr_drawdown")

    high_triggers = (
        failed_breakout
        or ma50_heavy_volume_break
        or below_ma50_sessions >= 3
        or low_vol_out_high_vol_in
        or largest_down_day_in_63d
        or (key_reversal_bar and (climax_warning or below_ma10 or below_ma20_now))
        or len(post_breakout_violations) >= 2
    )
    elevated_triggers = (
        ma20_break_turning_down
        or below_ma50
        or ma10_break_steep_trend
        or key_reversal_bar
        or churning_day
        or climax_warning
        or normal_pivot_retest
        or (dd_atr is not None and dd_atr >= 3.5)
    )
    if high_triggers:
        severity = "high"
    elif elevated_triggers:
        severity = "elevated"
    else:
        severity = "low"

    if severity == "high":
        sell_posture = "defensive_exit_risk"
    elif climax_warning or (key_reversal_bar and not below_ma50) or churning_day:
        sell_posture = "trim_into_strength"
    elif severity == "elevated":
        sell_posture = "watch_closely"
    elif early_stage_power_move or tennis_ball_action:
        sell_posture = "hold_strong_leader"
    else:
        sell_posture = "hold_normal"

    return {
        "severity": severity,
        "sell_posture": sell_posture,
        "signals": signals,
        "below_ma10": below_ma10,
        "ma10_break_steep_trend": ma10_break_steep_trend,
        "below_ma50": below_ma50,
        "below_ma50_sessions": below_ma50_sessions,
        "weekly_below_ma50": weekly_below_ma50,
        "ma50_heavy_volume_break": ma50_heavy_volume_break,
        "ma20_break_turning_down": ma20_break_turning_down,
        "failed_breakout_below_pivot": failed_breakout,
        "normal_pivot_retest": normal_pivot_retest,
        "low_vol_out_high_vol_in": low_vol_out_high_vol_in,
        "tennis_ball_action": tennis_ball_action,
        "key_reversal_bar": key_reversal_bar,
        "churning_day": churning_day,
        "largest_down_day_in_63d": largest_down_day_in_63d,
        "climax_warning": climax_warning,
        "early_stage_power_move": early_stage_power_move,
        "post_breakout_violations": post_breakout_violations,
        "drawdown_from_63d_high_pct": None if dd_pct is None else round(dd_pct, 4),
        "drawdown_from_63d_high_atr": None if dd_atr is None else round(dd_atr, 2),
    }
