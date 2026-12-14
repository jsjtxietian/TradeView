from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from trenddeck import queries, universe
from trenddeck.indicators import AnalysisContext, add_indicators, build_sell_indicator_groups
from trenddeck.setups import queries as setup_queries
from trenddeck.setups.engine import score_setup
from trenddeck.setups.ipo import evaluate_ipo_base
from trenddeck.setups.risk import exit_risk_context, structure_risk
from trenddeck.setups.trend_pullback import evaluate_trend_pullback


def _make_frame(close: np.ndarray, *, high=None, low=None, open_=None, volume=None, start="2024-01-02") -> pd.DataFrame:
    c = np.asarray(close, dtype=float)
    o = c.copy() if open_ is None else np.asarray(open_, dtype=float)
    h = np.maximum(c, o) * 1.005 if high is None else np.asarray(high, dtype=float)
    lo = np.minimum(c, o) * 0.995 if low is None else np.asarray(low, dtype=float)
    v = np.full(len(c), 1_000_000.0) if volume is None else np.asarray(volume, dtype=float)
    return pd.DataFrame(
        {
            "Date": pd.bdate_range(start, periods=len(c)),
            "Open": o,
            "High": h,
            "Low": lo,
            "Close": c,
            "Volume": v,
            "PriceMode": "adjusted",
        }
    )


def test_exit_risk_distinguishes_normal_pivot_retest_from_heavy_failure():
    c = np.r_[np.linspace(100.0, 120.0, 60), [121.0, 120.5, 119.4]]
    h = c * 1.006
    lo = c * 0.994
    v = np.r_[np.full(60, 1_000_000.0), [2_000_000.0, 800_000.0, 750_000.0]]
    trp = np.full(len(c), 0.015)
    ma = {
        20: pd.Series(c).rolling(20).mean().to_numpy(),
        50: pd.Series(c).rolling(50).mean().to_numpy(),
    }
    # Quiet shallow retest just below pivot (120.0), above MA20/floor, low volume, mid/upper close
    lo[-1] = 118.8
    h[-1] = 120.0
    c[-1] = 119.5
    quiet = exit_risk_context(
        c, h, lo, v, trp, ma, len(c) - 1, pivot=120.0, recent_breakout=True, breakout_index=60, floor=115.0
    )
    assert quiet["normal_pivot_retest"] is True
    assert quiet["failed_breakout_below_pivot"] is False
    assert quiet["severity"] != "high"

    # Now turn it into heavy-volume weak close below pivot -> failed breakout & high severity
    v[-1] = 2_200_000.0
    c[-1] = 119.0
    heavy = exit_risk_context(
        c, h, lo, v, trp, ma, len(c) - 1, pivot=120.0, recent_breakout=True, breakout_index=60, floor=115.0
    )
    assert heavy["failed_breakout_below_pivot"] is True
    assert heavy["severity"] == "high"
    assert heavy["sell_posture"] == "defensive_exit_risk"


def test_exit_risk_detects_low_vol_out_high_vol_in_and_tennis_ball_and_key_reversal():
    # Low-volume breakout followed by heavy-volume reversal bar
    c = np.r_[np.linspace(100.0, 118.0, 60), [120.0, 117.5]]
    h = c * 1.008
    lo = c * 0.992
    h[-1] = 120.5
    lo[-1] = 117.0
    c[-1] = 117.2
    v = np.r_[np.full(60, 1_000_000.0), [950_000.0, 2_100_000.0]]
    trp = np.full(len(c), 0.012)
    ma = {
        20: pd.Series(c).rolling(20).mean().to_numpy(),
        50: pd.Series(c).rolling(50).mean().to_numpy(),
    }
    res = exit_risk_context(
        c, h, lo, v, trp, ma, len(c) - 1, pivot=119.0, recent_breakout=True, breakout_index=60, floor=114.0
    )
    assert res["low_vol_out_high_vol_in"] is True
    assert res["key_reversal_bar"] is True
    assert "low_vol_out_high_vol_in" in res["post_breakout_violations"]
    assert res["severity"] == "high"

    # Tennis ball action: breakout -> quiet 2-day pullback -> strong snapback above prior peak
    c2 = np.r_[np.linspace(100.0, 118.0, 60), [121.0, 120.0, 119.5, 122.0]]
    h2 = c2 * 1.005
    lo2 = c2 * 0.995
    lo2[-1] = 119.8
    h2[-1] = 122.2
    c2[-1] = 122.0
    v2 = np.r_[np.full(60, 1_000_000.0), [1_800_000.0, 700_000.0, 650_000.0, 1_700_000.0]]
    trp2 = np.full(len(c2), 0.012)
    ma2 = {
        20: pd.Series(c2).rolling(20).mean().to_numpy(),
        50: pd.Series(c2).rolling(50).mean().to_numpy(),
    }
    tb = exit_risk_context(
        c2, h2, lo2, v2, trp2, ma2, len(c2) - 1, pivot=119.0, recent_breakout=True, breakout_index=60, floor=115.0
    )
    assert tb["tennis_ball_action"] is True
    assert tb["sell_posture"] == "hold_strong_leader"


def test_exit_risk_early_stage_exception_vs_late_stage_climax():
    c = np.r_[np.linspace(100.0, 105.0, 50), np.linspace(106.0, 140.0, 12)]
    h = c * 1.008
    lo = c * 0.992
    v = np.full(len(c), 1_000_000.0)
    trp = np.full(len(c), 0.015)
    ma = {
        20: pd.Series(c).rolling(20).mean().to_numpy(),
        50: pd.Series(c).rolling(50).mean().to_numpy(),
    }
    early = exit_risk_context(c, h, lo, v, trp, ma, len(c) - 1, base_stage="early")
    late = exit_risk_context(c, h, lo, v, trp, ma, len(c) - 1, base_stage="late")
    assert early["early_stage_power_move"] is True
    assert early["climax_warning"] is False
    assert early["sell_posture"] == "hold_strong_leader"
    assert late["climax_warning"] is True
    assert late["sell_posture"] == "trim_into_strength"


def test_serial_gapper_detection_is_scale_invariant():
    c = np.full(140, 100.0)
    o = c.copy()
    h = c * 1.01
    lo = c * 0.99
    # Two >4% downside gaps within trailing 126 bars
    for idx in (40, 95):
        o[idx] = 94.0
        c[idx] = 93.0
        h[idx] = 95.0
        lo[idx] = 92.0
        c[idx + 1 :] = 100.0
        o[idx + 1 :] = 100.0
        h[idx + 1 :] = 101.0
        lo[idx + 1 :] = 99.0
    args = {
        "close": c,
        "high": h,
        "low": lo,
        "volume": np.full(len(c), 1_000_000.0),
        "trp": np.full(len(c), 0.015),
        "ma": {20: np.full(len(c), 100.0), 50: np.full(len(c), 100.0)},
        "swings": [],
        "dates": pd.bdate_range("2025-01-02", periods=len(c)).to_numpy(),
        "index": len(c) - 1,
        "geometry": {},
        "p": setup_queries.load_model().parameters,
        "open_prices": o,
    }
    base_res = structure_risk(**args)
    assert base_res["downside_gap_risk"]["is_serial_gapper"] is True
    assert base_res["downside_gap_risk"]["downside_gaps_126"] == 2
    scaled = {
        **args,
        "close": c * 5.0,
        "high": h * 5.0,
        "low": lo * 5.0,
        "open_prices": o * 5.0,
        "ma": {20: np.full(len(c), 500.0), 50: np.full(len(c), 500.0)},
    }
    scaled_res = structure_risk(**scaled)
    assert scaled_res["downside_gap_risk"] == base_res["downside_gap_risk"]


def test_trend_pullback_distinguishes_waiting_turn_and_turned_up():
    # Stage 2 uptrend -> 8% orderly pullback on low volume to MA20
    up = np.linspace(50.0, 120.0, 250)
    pb = np.array([118.0, 116.0, 114.5, 113.0, 112.0])
    c_wait = np.r_[up, pb]
    v_wait = np.r_[np.full(250, 2_000_000.0), np.full(5, 900_000.0)]
    f_wait = _make_frame(c_wait, volume=v_wait)
    res_wait = evaluate_trend_pullback(f_wait, market_rs_rating=90)
    assert res_wait["status"] == "waiting_turn"
    assert res_wait["turned_up"] is False
    assert res_wait["actionable"] is False
    assert res_wait["support_ma"] in {"MA10", "MA20", "MA50"}

    # Next session turns up decisively above prior day's high with strong close
    c_turn = np.r_[c_wait, [115.5]]
    o_turn = np.r_[c_wait, [112.5]]
    h_turn = np.r_[f_wait["High"].to_numpy(), [115.8]]
    lo_turn = np.r_[f_wait["Low"].to_numpy(), [112.2]]
    v_turn = np.r_[v_wait, [1_600_000.0]]
    f_turn = _make_frame(c_turn, high=h_turn, low=lo_turn, open_=o_turn, volume=v_turn)
    res_turn = evaluate_trend_pullback(f_turn, market_rs_rating=90)
    assert res_turn["status"] == "turned_up"
    assert res_turn["turned_up"] is True
    assert res_turn["actionable"] is True


def test_ipo_primary_base_is_causal_and_handles_short_history():
    # 35-bar IPO: rally to 50 -> 18% base -> tight right side -> breakout on heavy volume
    c = np.r_[
        np.linspace(35.0, 50.0, 10),
        np.linspace(49.0, 42.0, 8),
        np.linspace(43.0, 48.5, 7),
        [48.0, 47.6, 48.2, 48.5, 48.1, 48.7, 48.9, 49.0, 49.3, 51.5],
    ]
    v = np.r_[np.full(25, 2_000_000.0), np.full(9, 800_000.0), [3_800_000.0]]
    h = c * 1.005
    lo = c * 0.995
    h[-1] = 51.8
    lo[-1] = 49.5
    c[-1] = 51.6
    frame = _make_frame(c, high=h, low=lo, volume=v, start="2025-11-01")
    bench = _make_frame(np.full(len(c), 100.0), start="2025-11-01")

    ready = evaluate_ipo_base(frame.iloc[:-1], bench.iloc[:-1])
    assert ready["status"] == "ready"
    assert ready["actionable"] is False

    bo = evaluate_ipo_base(frame, bench)
    assert bo["status"] == "breakout_confirmed"
    assert bo["actionable"] is True
    # Causality check: truncating at -1 matches full replay with as_of cutoff
    cutoff = frame["Date"].iloc[-2].strftime("%Y-%m-%d")
    assert evaluate_ipo_base(frame, bench, as_of=cutoff) == ready


def test_index_action_expiring_distribution_and_ftd():
    # 70 bars: uptrend -> 8% pullback -> rally attempt -> Day 5 FTD (+2% on higher volume)
    up = np.linspace(100.0, 120.0, 50)
    corr = np.linspace(119.0, 109.0, 10)
    rally = np.array([110.0, 110.4, 110.8, 111.1, 113.5, 114.2])
    c = np.r_[up, corr, rally]
    v = np.full(len(c), 10_000_000.0)
    # One distribution day early in the pullback (close=117 -> later rallies? No, 114.2 < 117*1.05 so stays active)
    v[51] = 15_000_000.0
    # FTD on day 5 of rally (index 64): +2.16% on higher volume
    v[64] = 16_000_000.0
    frame = _make_frame(c, volume=v)
    action = queries.analyze_index_action(frame, window=25)
    assert action["followThroughDay"] is not None
    assert action["followThroughDay"]["attemptDay"] == 5
    assert action["ftdIntact"] is True

    # Test distribution day expiration after >= 5% subsequent rally
    c_exp = np.r_[np.full(40, 100.0), [99.0], np.linspace(100.0, 106.0, 10)]
    v_exp = np.full(len(c_exp), 10_000_000.0)
    v_exp[40] = 18_000_000.0
    exp_action = queries.analyze_index_action(_make_frame(c_exp, volume=v_exp), window=25)
    assert exp_action["distributionDays25"] == 1
    assert exp_action["activeDistributionDays25"] == 0


def test_market_environment_detects_choppy_whipsaw_and_guides_selectively():
    env = queries.build_market_environment(
        {"regime": "uptrend", "distributionDays25": 2},
        [
            {"symbol": "SPY", "regime": "uptrend", "activeDistributionDays25": 2, "stallingDays25": 0, "aboveMA50": True, "aboveMA200": True, "return21Pct": 0.02},
            {"symbol": "QQQ", "regime": "uptrend", "return21Pct": 0.03},
            {"symbol": "IWM", "regime": "mixed_or_weak", "return21Pct": -0.02},
        ],
        {
            "allMarket": {"aboveMA50Pct": 0.44, "aboveMA50Delta5d": -0.04, "netNewHighs": 5},
            "sp500": {"aboveMA50Pct": 0.62},
            "breakoutTraction": {"cohortCount": 25, "holdAboveBreakoutLowPct": 0.36, "positiveReturnPct": 0.28, "failedBelowBreakoutLowPct": 0.52, "freshBreakouts3d": 4, "regime": "failing_choppy"},
        },
        {"aboveMA50Pct": 0.50},
        {"leaders": [{"symbol": "SMH", "label": "半导体"}]},
    )
    assert env["trend"] == "choppy_range"
    assert env["style"] == "rotational_choppy"
    assert env["buyEnvironment"] == "selective_pullbacks"
    assert env["sellPosture"] == "tighten_stops_trim_extended"
    assert env["suggestedTactics"]


def test_sell_indicators_honor_early_stage_exception():
    c = np.r_[np.linspace(80.0, 100.0, 45), np.linspace(102.0, 136.0, 12)]
    f = add_indicators(_make_frame(c))
    ctx = AnalysisContext(stock=f, benchmark=pd.DataFrame(), latest=f.iloc[-1], rs_score=85.0, rs_detail="")
    late_groups = build_sell_indicator_groups(ctx, 10, base_stage_maturity="late")
    early_groups = build_sell_indicator_groups(ctx, 10, base_stage_maturity="early")
    late_strength = next(g for g in late_groups if g["key"] == "selling_into_strength")
    early_strength = next(g for g in early_groups if g["key"] == "selling_into_strength")
    late_climax = next(i for i in late_strength["items"] if "Climax Top" in i["name"])
    early_climax = next(i for i in early_strength["items"] if "Climax Top" in i["name"])
    assert late_climax["passed"] is False
    assert early_climax["passed"] is True
    assert "Early Stage Exception" in early_climax["detail"]


def test_setup_report_includes_guidance_and_supports_new_setup_types(cached_data):
    report = setup_queries.get_setup_report("NVDA")
    assert "guidance" in report
    assert {"trend", "buy_verdict", "buy_summary", "sell_verdict", "sell_summary", "risk_notes"} <= set(
        report["guidance"]
    )
    assert "base_stage" in report and "entry_signal" in report

    tp = setup_queries.get_setup_report("NVDA", setup_type="trend_pullback")
    assert tp["setup_type"] == "trend_pullback" and tp["score"] is None
    tp_rank = setup_queries.get_setup_rankings(symbols=["NVDA"], setup_type="trend_pullback")
    assert tp_rank["setup_type"] == "trend_pullback"

    ipo = setup_queries.get_setup_report("NVDA", as_of="2025-03-10", setup_type="ipo", include_chart=True)
    assert ipo["setup_type"] == "ipo" and ipo["score"] is None
    assert "chart" in ipo and ipo["chart"]["mimeType"] == "image/png"


def test_realtime_quote_includes_intraday_extrapolation(cached_data, monkeypatch):
    from trenddeck import market

    monkeypatch.setattr(
        market,
        "load_realtime_quote",
        lambda symbol, preferred_api_key=None: {
            "_feed": "consolidated",
            "ticker": symbol,
            "tngoLast": 125.0,
            "prevClose": 120.0,
            "open": 121.0,
            "high": 126.0,
            "low": 120.5,
            "volume": 500_000,
            "timestamp": "2026-01-28T16:45:00Z",  # 11:45 ET -> 135/390 elapsed
        },
    )
    quote = queries.get_realtime_quote("NVDA")
    ctx = quote["intraday_context"]
    assert ctx["session_elapsed_pct"] == pytest.approx(135 / 390, abs=0.01)
    assert ctx["projected_eod_volume"] > 500_000
    assert ctx["projected_volume_ratio_ma50"] is not None


def test_market_breadth_computes_breakout_traction_on_sqlite(tmp_path):
    db = tmp_path / "us_daily.sqlite"
    dates = [d.strftime("%Y-%m-%d") for d in pd.bdate_range("2025-01-02", periods=230)]
    symbols = ["LDRA", "LDRB", "LDRC", "LDRD", "LDRE", "LDRF"]
    # Save grouped daily bars efficiently
    for idx, day in enumerate(dates):
        rows = []
        for sym in symbols:
            if idx < 200:
                px = 50.0 + (35.0 * idx / 200.0)
            elif idx < 222:
                px = 85.0
            else:
                px = 88.0 + (idx - 222) * 0.8
            vol = 1_500_000.0 if idx == 222 else 500_000.0
            if idx == 222:
                rows.append({"T": sym, "o": 85.2, "h": px * 1.005, "l": 85.0, "c": px, "v": vol})
            else:
                rows.append({"T": sym, "o": px, "h": px * 1.004, "l": px * 0.996, "c": px, "v": vol})
        universe.save_grouped_daily(day, rows, db_path=db)

    breadth = universe.compute_market_breadth(dates[-1], db_path=db)
    assert breadth is not None
    bt = breadth["breakoutTraction"]
    assert bt["cohortCount"] == 6
    assert bt["holdAboveBreakoutLowPct"] == pytest.approx(1.0)
    assert bt["positiveReturnPct"] == pytest.approx(1.0)
    assert bt["regime"] == "strong"
    assert breadth["stage2Pct"] == pytest.approx(1.0)


def test_multiday_breakout_confirmation_and_dryup_pocket_and_weekly_3wt():
    # Stage 2 advance -> shallow base -> dry-up pocket -> quiet cross Day 1 -> heavy volume follow-through Day 2
    base_up = np.linspace(50.0, 100.0, 250)
    consol = np.array([100.0, 98.0, 96.5, 97.5, 98.8, 97.8, 98.5, 98.9, 99.1, 99.3])
    # Day 1 cross: slightly above 100.5 on light volume; Day 2: heavy volume follow-through
    c = np.r_[base_up, consol, [101.2, 103.5]]
    v = np.r_[np.full(250, 2_000_000.0), [1_200_000, 1_000_000, 900_000, 800_000, 850_000, 750_000, 600_000, 500_000, 450_000, 400_000], [1_600_000.0, 3_600_000.0]]
    h = c * 1.004
    lo = c * 0.996
    lo[-1] = 101.4
    h[-1] = 103.8
    c[-1] = 103.6
    frame = _make_frame(c, high=h, low=lo, volume=v)
    res_day1 = score_setup(frame.iloc[:-1])
    assert res_day1["geometry"]["dryup_days_below_50pct"] >= 1
    assert res_day1["risk_in_atr"] is not None

    res_day2 = score_setup(frame)
    assert res_day2["breakout"]["multi_day_confirmed"] is True or res_day2["status"] == "breakout_confirmed"
    assert res_day2["breakout"]["consecutive_high_vol_up_days"] >= 1
    assert "three_weeks_tight" in res_day2["shape_context"]["weekly_tightness"]


def test_guidance_reports_both_breakout_and_pullback_buyability():
    from trenddeck.setups.explanations import build_stock_guidance

    # Case 1: Breakout confirmed, not a pullback
    dummy_bo = {
        "status": "breakout_confirmed",
        "trend_phase": "stage2",
        "actionable": True,
        "close": 102.0,
        "invalidation_level": 96.0,
        "risk_to_structure": 0.058,
        "risk_in_atr": 2.0,
        "geometry": {"pivot": 100.0, "base_shakeout_observed": True},
        "base_context": {"stage": {"maturity": "early"}},
        "exit_risk": {"sell_posture": "hold_normal", "signals": []},
    }
    g_bo = build_stock_guidance(dummy_bo, trend_pullback={"status": "no_pullback", "actionable": False})
    assert g_bo["breakout_buyable"] is True
    assert g_bo["pullback_buyable"] is False
    assert g_bo["buy_verdict"] == "buy_breakout"
    assert "洗盘" in g_bo["breakout_summary"]

    # Case 2: Base still developing, but Stage 2 MA20 pullback has turned up -> pullback_buyable=True
    dummy_dev = {
        **dummy_bo,
        "status": "developing",
        "actionable": False,
        "early_entry_actionable": False,
    }
    tp_turn = {
        "status": "turned_up",
        "actionable": True,
        "support_ma": "MA20",
        "support_level": 98.0,
        "invalidation_level": 96.5,
        "risk_to_structure": 0.04,
    }
    g_pb = build_stock_guidance(dummy_dev, trend_pullback=tp_turn)
    assert g_pb["breakout_buyable"] is False
    assert g_pb["pullback_buyable"] is True
    assert g_pb["pullback_status"] == "turned_up"
    assert g_pb["buy_verdict"] == "buy_pullback"
    assert "MA20" in g_pb["pullback_summary"]



