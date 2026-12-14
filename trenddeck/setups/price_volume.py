"""Read-only evidence for single-symbol reports. Never used for scoring."""

from __future__ import annotations

import pandas as pd


def contraction(volume, ranges):
    if volume is None or ranges is None or volume <= 0:
        state = "insufficient"
    elif volume >= 1:
        state = "no_dryup"
    elif ranges < 1:
        state = "dry_and_tight"
    else:
        state = "dry_without_tightening"
    return {"state": state, "volume_ratio": volume, "range_ratio": ranges}


def price_volume_evidence(stock, result, setup_type, trend_pullback=None):
    # Use the previous 20 complete true ranges. A large signal bar must not
    # raise the baseline against which its own progress is measured.
    f = stock.tail(51)
    prev = f.Close.shift()
    tr = pd.concat([f.High - f.Low, (f.High - prev).abs(), (f.Low - prev).abs()], axis=1).max(axis=1)
    atr = float((tr / prev).iloc[-21:-1].mean()) if len(f) >= 22 else None
    evidence = {"atr20_pct": atr, "pause": None, "pullback": None, "breakout": None}
    g = result.get("geometry") or {}
    if g.get("terminal_available"):
        evidence["pause"] = contraction(
            g.get("volume_ratio_to_prior50_median"), g.get("true_range_ratio_to_prior30")
        )
    tp = result if setup_type == "trend_pullback" else trend_pullback
    if tp and tp.get("status") in {"waiting_turn", "stabilizing", "turned_up"}:
        evidence["pullback"] = {
            **contraction(tp.get("pullback_volume_ratio"), tp.get("pullback_range_ratio")),
            "turn_volume_ratio": tp.get("turn_volume_ratio"),
            "turn_vs_pullback": tp.get("turn_vs_pullback"),
            "turn_checks": tp.get("turn_checks"),
            "invalidation_level": tp.get("invalidation_level"),
        }

    event = result.get("breakout") or {}
    kind = None
    pivot = None
    if g.get("base_id") and (event.get("crossed_today") or event.get("multi_day_confirmed")):
        kind = "follow_through" if event.get("multi_day_confirmed") else "outer"
        pivot = g["pivot"]
    elif g.get("base_id") and event.get("tactical_crossed_today"):
        kind, pivot = "tactical", result["tactical_pivot"]
    elif setup_type == "ipo" and result["status"] in {"breakout_confirmed", "breakout_unconfirmed"}:
        kind, pivot = "ipo", result["pivot"]
    elif setup_type == "pullback" and result.get("base"):
        base = result["base"]
        if base.get("breakout_session") == result["as_of_session"]:
            kind, pivot = "repair", base["upper"] * (1 + base["zone"])
    if not pivot or not atr:
        return evidence

    last = f.iloc[-1]
    close, prior = float(last.Close), float(f.Close.iloc[-2])
    volume = f.Volume.iloc[:-1]
    ratio = float(last.Volume / volume.mean()) if volume.min() > 0 and last.Volume > 0 else None
    move = (close / prior - 1) / atr
    clearance = (close - pivot) / (prior * atr)
    location = float((close - last.Low) / (last.High - last.Low)) if last.High > last.Low else None
    # Advisory thresholds apply to the current session, even on a later confirmation.
    if ratio is None or location is None:
        state = "insufficient"
    elif ratio < 1.5:
        state = "no_volume_surge"
    elif move < 0.5 or clearance < 0.25 or location < 0.6:
        state = "high_volume_limited_progress"
    else:
        state = "high_volume_progress"
    evidence["breakout"] = {
        "kind": kind,
        "state": state,
        "volume_ratio": ratio,
        "close_location": location,
        "move_atr": round(move, 3),
        "above_pivot_atr": round(clearance, 3),
    }
    return evidence
