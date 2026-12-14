import numpy as np
import pandas as pd
import pytest

from trenddeck.setups.price_volume import price_volume_evidence
from trenddeck.setups.risk import equity_stop_check
from trenddeck.setups.trend_pullback import evaluate_trend_pullback


def turn_frame(volumes):
    close = np.r_[np.linspace(50, 100, 260), 98, 96.5, 96, 99]
    opening = close + 0.2
    opening[-1] = 96.5
    return pd.DataFrame(
        {
            "Date": pd.bdate_range("2024-01-01", periods=len(close)),
            "Open": opening,
            "High": close + 0.5,
            "Low": np.minimum(opening, close) - 0.5,
            "Close": close,
            "Volume": np.r_[np.ones(260), volumes] * 1e6,
            "PriceMode": "adjusted",
        }
    )


def test_turn_volume_neither_penalizes_a_dry_leg_nor_hides_heavy_selling():
    frame = turn_frame([0.8, 0.6, 0.4, 2.5])
    before = evaluate_trend_pullback(frame.iloc[:-1])
    after = evaluate_trend_pullback(frame)
    assert before["status"] == "waiting_turn"
    assert before["pullback_volume_ratio"] == after["pullback_volume_ratio"] == 0.6
    assert before["pullback_range_ratio"] == after["pullback_range_ratio"]
    assert before["turn_volume_ratio"] is None
    assert after["turn_volume_ratio"] == 2.5
    assert after["turn_vs_pullback"] == pytest.approx(2.5 / 0.6)
    assert after["actionable"]
    evidence = price_volume_evidence(frame, after, "trend_pullback")
    assert evidence["pullback"]["state"] == "dry_without_tightening"
    heavy = evaluate_trend_pullback(turn_frame([1.6, 1.3, 0.9, 0.4]))
    assert heavy["status"] == "turned_up"
    assert not heavy["actionable"]
    assert heavy["pullback_volume_ratio"] == 1.27


@pytest.mark.parametrize("scale", [1, 10])
def test_large_volume_requires_displacement_for_advisory_only(scale):
    f = turn_frame([1, 1, 1, 3])
    f.loc[f.index[-1], ["Open", "High", "Low", "Close"]] = [96, 96.3, 95.9, 96.25]
    cols = ["Open", "High", "Low", "Close"]
    f[cols] *= scale
    r = {
        "status": "breakout_confirmed",
        "actionable": True,
        "geometry": {
            "base_id": "b",
            "pivot": 96.1 * scale,
            "terminal_available": True,
            "volume_ratio_to_prior50_median": 0.5,
            "true_range_ratio_to_prior30": 0.8,
        },
        "breakout": {"crossed_today": True},
    }
    weak = price_volume_evidence(f, r, "base")
    assert weak["pause"]["state"] == "dry_and_tight"
    assert weak["breakout"]["state"] == "high_volume_limited_progress"
    f.loc[f.index[-1], ["High", "Close"]] = [100 * scale, 99.5 * scale]
    strong = price_volume_evidence(f, r, "base")
    assert strong["breakout"]["state"] == "high_volume_progress"
    assert weak["atr20_pct"] == strong["atr20_pct"]
    assert r["actionable"] and r["status"] == "breakout_confirmed"
    r["breakout"] = {}
    assert price_volume_evidence(f, r, "base")["breakout"] is None


@pytest.mark.parametrize("bar", [[96.02, 96.3, 95.91, 96.25], [96.02, 99.3, 94.8, 99]])
def test_weak_bounce_or_deep_new_low_is_only_stabilizing(bar):
    f = turn_frame([0.8, 0.6, 0.4, 2.5])
    f.loc[f.index[-1], ["Open", "High", "Low", "Close"]] = bar
    r = evaluate_trend_pullback(f)
    assert r["prior_pullback_low"] == 95.5
    assert r["status"] == "stabilizing"
    assert not r["turned_up"] and not r["actionable"]
    assert r["pullback_volume_ratio"] == 0.6


def test_support_uses_touch_day_and_confirmation_requires_reclaim():
    f = turn_frame([0.8, 0.6, 0.4, 2.5])
    f.loc[f.index[-1], "Low"] = 95.6
    r = evaluate_trend_pullback(f)
    ma = f.Close.rolling(50).mean()
    assert r["support_ma"] == "MA50"
    assert r["support_level"] == round(ma.iloc[-2], 4)
    assert r["support_today"] == pytest.approx(ma.iloc[-1])
    assert r["turned_up"]


def test_actual_cost_and_hypothetical_stop_room_are_distinct():
    r = {
        "asset_type": "CS",
        "close": 100,
        "invalidation_level": 90,
        "price_volume": {"atr20_pct": 0.04, "pullback": {"invalidation_level": 95}},
    }
    check = equity_stop_check(r)
    assert check["structure_within_limit"] is False
    assert check["pullback_within_limit"] is True
    assert check["remaining_atr"] == 2
    assert check["high_volatility"] and not check["less_than_two_atr"]
    held = equity_stop_check(r, 105)
    assert held["remaining_atr"] == 0.85 and held["less_than_two_atr"]
    assert not held["pullback_within_limit"]
    crossed = equity_stop_check(r, 110)
    assert crossed["close_at_or_below_stop"] and crossed["less_than_two_atr"] is None
