from __future__ import annotations

import numpy as np
import pandas as pd

from trenddeck.analysis import analyze_frames
from trenddeck.indicators import (
    AnalysisContext,
    add_indicators,
    approximate_stage_two_advance,
    evaluate_latest_range_below_ma50,
    evaluate_ma200_uptrend,
    evaluate_mvp_burst,
    evaluate_price_not_extended_from_ma20,
    evaluate_recent_volatility_contraction,
    evaluate_relative_max_drawdown,
    find_long_move_exhaustion_signs,
    find_power_play_setup,
)
from trenddeck.prompts import build_technical_summary


def _make_frame(
    closes: np.ndarray | list[float],
    *,
    highs: np.ndarray | list[float] | None = None,
    lows: np.ndarray | list[float] | None = None,
    opens: np.ndarray | list[float] | None = None,
    volumes: np.ndarray | list[float] | None = None,
    start: str = "2024-01-02",
) -> pd.DataFrame:
    c = np.asarray(closes, dtype=float)
    o = np.asarray(opens, dtype=float) if opens is not None else c.copy()
    h = np.asarray(highs, dtype=float) if highs is not None else np.maximum(o, c) * 1.01
    lo = np.asarray(lows, dtype=float) if lows is not None else np.minimum(o, c) * 0.99
    v = np.asarray(volumes, dtype=float) if volumes is not None else np.full(len(c), 1_000_000.0)
    return pd.DataFrame(
        {
            "Date": pd.bdate_range(start, periods=len(c)),
            "Open": o,
            "High": h,
            "Low": lo,
            "Close": c,
            "Volume": v,
        }
    )


def _context(stock_frame: pd.DataFrame, benchmark_frame: pd.DataFrame | None = None) -> AnalysisContext:
    stock = add_indicators(stock_frame)
    benchmark = add_indicators(benchmark_frame) if benchmark_frame is not None else pd.DataFrame()
    return AnalysisContext(
        stock=stock,
        benchmark=benchmark,
        latest=stock.iloc[-1],
        rs_score=None,
        rs_detail="",
    )


def test_power_play_requires_chronological_gain_and_upper_base() -> None:
    # A 50% crash from 100 -> 50 followed by a flat base must NOT pass as +100% run.
    crash_then_flat = np.r_[np.linspace(100.0, 50.0, 45), np.full(20, 50.0)]
    crash_candidate = find_power_play_setup(_context(_make_frame(crash_then_flat)))
    assert crash_candidate is not None
    assert crash_candidate["run_gain"] < 0.1
    assert crash_candidate["passed"] is False

    # A 100% surge that subsequently crashes back down before consolidating must NOT pass.
    boom_and_bust = np.r_[np.linspace(50.0, 110.0, 25), np.linspace(110.0, 55.0, 20), np.full(20, 55.0)]
    bust_candidate = find_power_play_setup(_context(_make_frame(boom_and_bust)))
    assert bust_candidate is not None
    assert bust_candidate["drawdown_from_peak"] > 0.25
    assert bust_candidate["passed"] is False

    # A genuine 120% surge followed by a tight 10% upper consolidation MUST pass.
    valid_power_play = np.r_[
        np.full(10, 50.0),
        np.linspace(50.0, 115.0, 35),
        np.tile([112.0, 108.0, 110.0, 113.0, 111.0], 4),
    ]
    valid_candidate = find_power_play_setup(_context(_make_frame(valid_power_play)))
    assert valid_candidate is not None
    assert valid_candidate["run_gain"] >= 1.0
    assert valid_candidate["base_drawdown"] <= 0.20
    assert valid_candidate["drawdown_from_peak"] <= 0.25
    assert valid_candidate["passed"] is True


def test_price_not_extended_from_ma20_rejects_broken_downtrend() -> None:
    # Stock 20% below MA20 must fail, not pass as "not extended".
    broken = np.r_[np.full(25, 100.0), [78.0]]
    passed, _ = evaluate_price_not_extended_from_ma20(_context(_make_frame(broken)))
    assert passed is False

    # Stock slightly above MA20 (+4%) passes.
    healthy = np.r_[np.full(25, 100.0), [104.0]]
    passed_ok, _ = evaluate_price_not_extended_from_ma20(_context(_make_frame(healthy)))
    assert passed_ok is True

    # Stock extended >10% above MA20 fails.
    extended = np.r_[np.full(25, 100.0), [115.0]]
    passed_ext, _ = evaluate_price_not_extended_from_ma20(_context(_make_frame(extended)))
    assert passed_ext is False


def test_volatility_contraction_requires_narrowing_daily_ranges() -> None:
    closes = np.full(20, 100.0)
    # Expanding daily range (1% -> 4%) with flat closes must FAIL contraction.
    highs_expand = np.r_[np.full(10, 100.5), np.full(10, 102.0)]
    lows_expand = np.r_[np.full(10, 99.5), np.full(10, 98.0)]
    passed_expand, _ = evaluate_recent_volatility_contraction(
        _context(_make_frame(closes, highs=highs_expand, lows=lows_expand))
    )
    assert passed_expand is False

    # Contracting daily range (5% -> 1.5%) with tight closes must PASS.
    highs_contract = np.r_[np.full(10, 102.5), np.full(10, 100.75)]
    lows_contract = np.r_[np.full(10, 97.5), np.full(10, 99.25)]
    passed_contract, _ = evaluate_recent_volatility_contraction(
        _context(_make_frame(closes, highs=highs_contract, lows=lows_contract))
    )
    assert passed_contract is True


def test_mvp_burst_counts_all_15_sessions() -> None:
    # 31 baseline sessions at 100, then 15 sessions: 12 up days and 3 tiny dips, total +25%, 1.5x volume.
    base = np.full(31, 100.0)
    steps = [
        1.025, 1.025, 1.025, 1.025, 0.998,
        1.025, 1.025, 1.025, 1.025, 0.998,
        1.025, 1.025, 1.025, 1.025, 0.998,
    ]
    recent = []
    price = 100.0
    for factor in steps:
        price *= factor
        recent.append(price)
    closes = np.r_[base, recent]
    volumes = np.r_[np.full(31, 1_000_000.0), np.full(15, 1_500_000.0)]

    passed, detail = evaluate_mvp_burst(_context(_make_frame(closes, volumes=volumes)))
    assert passed is True
    assert "15 日上涨天数 12/15" in detail


def test_exhaustion_gap_ignores_early_breakout_gap_and_flags_extended_gap() -> None:
    # Early breakout gap near MA50 (no prior extended advance) should NOT be flagged as exhaustion gap.
    early_closes = np.r_[np.full(70, 100.0), [106.0]]
    early_opens = np.r_[np.full(70, 100.0), [104.5]]
    early_highs = np.r_[np.full(70, 100.5), [106.5]]
    early_lows = np.r_[np.full(70, 99.5), [104.0]]
    early_items = find_long_move_exhaustion_signs(
        _context(_make_frame(early_closes, opens=early_opens, highs=early_highs, lows=early_lows)),
        signal_days=5,
    )
    gap_item_early = early_items[2]
    assert gap_item_early["passed"] is True
    assert "不判为衰竭缺口" in gap_item_early["detail"]

    # Mature extended advance (+80% from low, >20% above MA50) followed by >=2% gap up MUST be flagged.
    run = np.r_[np.full(15, 50.0), np.linspace(50.0, 95.0, 55)]
    ext_closes = np.r_[run, [100.0]]
    ext_opens = np.r_[run, [98.5]]
    ext_highs = np.r_[run * 1.005, [101.0]]
    ext_lows = np.r_[run * 0.995, [98.0]]
    ext_items = find_long_move_exhaustion_signs(
        _context(_make_frame(ext_closes, opens=ext_opens, highs=ext_highs, lows=ext_lows)),
        signal_days=5,
    )
    gap_item_ext = ext_items[2]
    assert gap_item_ext["passed"] is False


def test_stage_two_advance_anchors_at_deepest_valid_trough() -> None:
    # Rally 50 -> 90 -> shallow pullback 80 -> rally 120: start should anchor near 50, not 80.
    closes = np.r_[
        np.linspace(55.0, 50.0, 15),
        np.linspace(50.0, 90.0, 60),
        np.linspace(90.0, 80.0, 15),
        np.linspace(80.0, 120.0, 40),
    ]
    stage = approximate_stage_two_advance(_make_frame(closes))
    assert stage is not None
    assert stage["fallback"] is False
    assert stage["frame"]["Close"].iloc[0] <= 51.0


def test_relative_max_drawdown_requires_material_benchmark_pullback_and_aligns_episode() -> None:
    # Benchmark barely pulls back 1%: comparison must return None (not fail stock).
    bench_calm = np.r_[np.linspace(100.0, 105.0, 50), [104.0], np.linspace(104.2, 107.0, 12)]
    stock_normal = np.r_[np.linspace(100.0, 110.0, 40), np.linspace(110.0, 104.0, 10), np.linspace(104.0, 115.0, 13)]
    passed_calm, detail_calm = evaluate_relative_max_drawdown(
        _context(_make_frame(stock_normal), _make_frame(bench_calm)),
        lookback_days=63,
    )
    assert passed_calm is None
    assert "回调幅度偏小" in detail_calm

    # Benchmark pulls back 10% in bars 30..45; stock is flat during that episode (0% DD)
    # even though stock had an earlier 30% drop in bars 0..15 -> same-episode check should PASS.
    bench_dd = np.r_[np.full(30, 100.0), np.linspace(100.0, 90.0, 16), np.linspace(91.0, 96.0, 17)]
    stock_resilient = np.r_[np.linspace(100.0, 70.0, 16), np.linspace(70.0, 85.0, 14), np.full(16, 85.0), np.linspace(85.0, 92.0, 17)]
    passed_same, _ = evaluate_relative_max_drawdown(
        _context(_make_frame(stock_resilient), _make_frame(bench_dd)),
        lookback_days=63,
    )
    assert passed_same is True


def test_ma200_uptrend_rejects_recent_rollover() -> None:
    # Construct a series whose MA200 rises for 3 weeks then turns down in the final week
    # while still remaining above its level 21 trading days ago.
    closes = np.r_[np.linspace(100.0, 140.0, 217), np.linspace(90.0, 70.0, 5)]
    ctx = _context(_make_frame(closes))
    assert ctx.stock["MA200"].iloc[-1] > ctx.stock["MA200"].iloc[-22]
    assert ctx.stock["MA200"].iloc[-1] < ctx.stock["MA200"].iloc[-6]
    passed, _ = evaluate_ma200_uptrend(ctx)
    assert passed is False


def test_latest_range_below_ma50_excludes_latest_bar_from_baseline() -> None:
    closes = np.full(51, 100.0)
    # First 50 bars have 2% range, latest bar has 2% range: strictly < prior 50 mean must be False.
    highs = np.full(51, 101.0)
    lows = np.full(51, 99.0)
    passed_eq, _ = evaluate_latest_range_below_ma50(_context(_make_frame(closes, highs=highs, lows=lows)))
    assert passed_eq is False

    # Latest bar narrows to 1% while prior 50 bars are 2%: must be True.
    highs[-1] = 100.5
    lows[-1] = 99.5
    passed_lt, detail = evaluate_latest_range_below_ma50(_context(_make_frame(closes, highs=highs, lows=lows)))
    assert passed_lt is True
    assert "前 50 日均振幅 2.0%" in detail


def test_prompt_accumulation_distribution_counts_all_20_days_and_filters_noise() -> None:
    # 60 sessions total: day 40 (first day of recent_20) is an up +1% higher-volume day vs day 39;
    # day 41 is a tiny -0.05% higher-volume noise move that should NOT be counted as distribution.
    closes = np.full(60, 100.0)
    volumes = np.full(60, 1_000_000.0)
    closes[40:] = 101.0
    volumes[40] = 1_200_000.0  # first bar of recent_20: +1% on higher vol -> accumulation
    closes[41:] = 100.95       # -0.0495% noise dip on higher vol -> should be ignored
    volumes[41] = 1_300_000.0
    closes[42:] = 99.5         # -1.44% real down day on higher vol -> distribution
    volumes[42] = 1_400_000.0

    stock = _make_frame(closes, volumes=volumes)
    bench = _make_frame(np.linspace(100.0, 105.0, 60))
    data = analyze_frames("TEST", stock, bench)
    summary = build_technical_summary(data)
    assert "近 20 日疑似吸筹日 1 天；疑似派发日 1 天" in summary


def test_weinstein_stage_classification_distinguishes_stage2_pullback_and_stage4() -> None:
    from trenddeck.indicators import evaluate_weinstein_stage

    # Steady uptrend: Stage 2 with positive MA200 slope
    up = _make_frame(np.linspace(100.0, 220.0, 260))
    st_up = evaluate_weinstein_stage(up)
    assert st_up["stage"] == "stage_2"
    assert st_up["maAlignment"] == "bullish"
    assert st_up["ma200Slope20d"] is not None and st_up["ma200Slope20d"] > 0.002

    # Uptrend then sharp 2-week dip below MA50 while MA200 is still rising and stack remains bullish -> stage_2_pullback
    pb_closes = np.r_[np.linspace(100.0, 220.0, 245), np.linspace(215.0, 185.0, 15)]
    st_pb = evaluate_weinstein_stage(_make_frame(pb_closes))
    assert st_pb["stage"] == "stage_2_pullback"
    assert st_pb["ma200Slope20d"] is not None and st_pb["ma200Slope20d"] > 0.002

    # Persistent downtrend: Stage 4 with negative MA200 slope
    down = _make_frame(np.linspace(220.0, 100.0, 260))
    st_down = evaluate_weinstein_stage(down)
    assert st_down["stage"] == "stage_4"
    assert st_down["maAlignment"] == "bearish"
    assert st_down["ma200Slope20d"] is not None and st_down["ma200Slope20d"] < -0.002
