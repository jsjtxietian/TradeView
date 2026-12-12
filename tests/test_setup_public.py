from __future__ import annotations

from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from trenddeck.setups import queries as setup_queries
from trenddeck.setups.explanations import conditions_markdown, score_reasons
from trenddeck.setups.model import load_model


def test_report_default_is_compact_and_details_are_opt_in(cached_data):
    compact = setup_queries.get_setup_report("NVDA")
    full = setup_queries.get_setup_report("NVDA", include_details=True)
    assert compact["schema_version"] == 2
    assert compact["as_of_session"] == cached_data["date"]
    assert compact["reasons"] and "###" in compact["conditions_markdown"]
    assert not {"details", "geometry", "components", "warnings", "risk_evidence", "model"} & compact.keys()
    assert {k: v for k, v in full.items() if k != "details"} == compact
    assert full["details"]["score"] == compact["score"]
    assert "geometry" in full["details"] and "parameters" in full["details"]["model"]
    assert any("流动性不足" in reason for reason in compact["reasons"])
    assert not any("average_dollar_volume" in reason for reason in compact["reasons"])


def test_rankings_share_conditions_and_do_not_leak_item_diagnostics(cached_data):
    compact = setup_queries.get_setup_rankings(symbols=["NVDA", "OLDER", "MISSING"])
    full = setup_queries.get_setup_rankings(symbols=["NVDA", "OLDER", "MISSING"], include_details=True)
    report = setup_queries.get_setup_report("NVDA")
    assert compact["schema_version"] == 2
    assert compact["conditions_markdown"] == report["conditions_markdown"]
    assert compact["coverage"]["scored"] == 1
    assert len(compact["coverage"]["excluded"]) == 2
    assert set(compact["items"][0]) == {
        "symbol",
        "rank",
        "score",
        "status",
        "actionable",
        "early_entry_actionable",
        "entry_signal",
        "pattern",
        "base_stage",
        "rs_rating",
        "rs_new_high_before_price",
        "close",
        "pivot",
        "invalidation_level",
        "risk_to_structure",
        "reasons",
    }
    assert "market_regime" in compact
    assert report["actionable"] == compact["items"][0]["actionable"]
    assert report["close"] == compact["items"][0]["close"]
    assert compact["items"][0]["reasons"] == report["reasons"]
    assert full["items"][0]["details"]["geometry"]
    assert full["details"]["universe"] == ["NVDA", "OLDER", "MISSING"]
    assert {k: v for k, v in full["items"][0].items() if k != "details"} == compact["items"][0]


def test_public_http_report_and_rankings_use_same_detail_option(cached_data):
    from app import app

    client = TestClient(app)
    try:
        for path, params in [("/api/setups/report/NVDA", {}),
                             ("/api/setups/rankings", {"symbols": ["NVDA"]})]:
            compact = client.get(path, params=params)
            full = client.get(path, params={**params, "include_details": True})
            assert compact.status_code == full.status_code == 200
            assert compact.json()["schema_version"] == 2
            assert "details" not in compact.json() and "details" in full.json()
            assert compact.json()["conditions_markdown"] == full.json()["conditions_markdown"]
    finally:
        client.close()


def test_conditions_use_selected_weights_and_enabled_rules():
    model = load_model()
    changed = replace(model, weights={**model.weights, "trend": 30, "structure": 15})
    text = conditions_markdown(changed)
    assert "| 上升趋势 | 30 |" in text
    assert "| 整理形态 | 15 |" in text
    assert "| 上升趋势 | 20 |" not in text
    assert "未修复的下降高低点" in text


def test_shape_conditions_describe_actual_weights_and_separate_entry_timing():
    model = load_model()
    text = conditions_markdown(model)
    assert f"| 上升趋势 | {model.weights['trend']:.2f} |" in text
    assert "| 接近突破位置 |" not in text and "| 结构距离 |" not in text
    assert "趋势修复路径" in text and "已确认波段连续" in text
    assert "三种状态不单独封顶" in text
    assert "超过阻力 5%" not in text


def test_repair_and_extension_explanations_do_not_claim_full_stage_two():
    report = {
        "status": "extended", "trend_phase": "repairing",
        "warnings": ["early_trend_repair", "extended_from_pivot_or_ma20"],
        "components": {"trend": {"points": 20, "maximum": 23.53}},
    }
    reasons = score_reasons(report, load_model())
    assert any("长期均线仍在修复" in reason for reason in reasons)
    assert any("自身波动尺度" in reason for reason in reasons)
    assert not any("整体排列向上" in reason or "远离突破位置" in reason for reason in reasons)


def test_shape_reason_requires_usable_boundaries_and_returns_at_most_one():
    model = load_model()
    usable = {"usable": True, "tentative_two_touch_line": False}
    window = {"upper_boundary": usable, "lower_boundary": usable,
              "geometry_evidence": ["converging_range", "ascending_triangle_geometry"]}
    report = {"status": "developing", "shape_context": {"windows": [window, window]}}
    reasons = score_reasons(report, model)
    assert len([reason for reason in reasons if "形态背景诊断" in reason]) == 1
    assert any("上沿较平、下沿抬高" in reason for reason in reasons)
    report["shape_context"]["windows"] = [{**window, "lower_boundary": {"available": False}}]
    assert not any("几何特征" in reason or "区间收敛" in reason for reason in score_reasons(report, model))
    report["shape_context"]["windows"] = [{**window, "flag_like_context": True,
                                         "upper_boundary": {**usable, "tentative_two_touch_line": True}}]
    assert any("初步观察到上沿下移" in reason for reason in score_reasons(report, model))


def test_reasons_describe_actual_damage_and_allow_new_engine_evidence():
    report = {
        "status": "damaged", "warnings": ["failed_rebound_below_prior_low"],
        "reason_texts": ["右侧整理比左侧更加松散。"],
        "components": {"volume": {"points": 1, "maximum": 15}},
    }
    reasons = score_reasons(report, load_model())
    assert any("反弹后再次跌破前低" in reason for reason in reasons)
    assert "右侧整理比左侧更加松散。" in reasons
    assert any("量能收缩不足" in reason for reason in reasons)
    assert not any("明显减少" in reason for reason in reasons)


def test_insufficient_history_is_not_presented_as_zero_score(cached_data):
    result = setup_queries.get_setup_report("NVDA", as_of="2025-02-03")
    assert result["score"] is None
    assert result["status"] == "insufficient_history"
    assert "暂不评分" in result["reasons"][0]
    assert "details" not in result


def test_base_rubric_explains_base_first_and_uses_selected_thresholds():
    model = load_model("base-v4")
    changed = replace(model, parameters={**model.parameters, "base_min_bars": 8,
                                        "base_late_ordinal": 5, "base_count_min_advance": .25})
    text = conditions_markdown(changed)
    assert "VCP 是基底的一类特征" in text
    assert "基底可以存在而没有 VCP 特征" in text
    assert "短期基底不等同于平底" in text
    assert "至少观察 8 日整理" in text and "至少 5 个独立基底" in text
    assert "25% 的工程门槛" in text
    assert "末端平台宽度不超过 10%" in text
    assert "不额外加分，也不放宽追价限制" in text


@pytest.mark.parametrize(("stage", "expected"), [
    ({"maturity": "early", "history_left_censored": False}, "新周期的早期基底"),
    ({"maturity": "mature"}, "周期逐渐成熟"),
    ({"maturity": "late", "history_left_censored": True}, "呈偏后期特征"),
    ({"maturity": "unknown", "history_left_censored": True}, "不能因观察到的基底较少"),
    ({"maturity": "unknown"}, "阶段暂记为未知"),
    ({"maturity": "late", "reset_pending": True}, "新周期尚未确认"),
])
def test_base_stage_explanation_is_context_not_a_score_reward(stage, expected):
    report = {"status": "developing", "pattern": "range_base",
              "geometry": {"base_id": "base:2025-01-01"}, "base_context": {"stage": stage}}
    reasons = score_reasons(report, load_model("base-v4"))
    assert any(expected in reason for reason in reasons)
    assert any("区间基底" in reason for reason in reasons)
    assert not any("base:2025" in reason for reason in reasons)
    without_context = {key: value for key, value in report.items() if key != "base_context"}
    assert not any(expected in reason for reason in score_reasons(without_context, load_model()))


def test_short_base_is_not_presented_as_flat_or_vcp():
    report = {"status": "ready", "pattern": "short_base",
              "geometry": {"base_id": "example", "lifecycle": "forming"},
              "components": {"structure": {"points": 29, "maximum": 30}}}
    reasons = score_reasons(report, load_model("base-v4"))
    assert any("短期基底" in reason and "尚不能称为平底" in reason for reason in reasons)
    assert not any("多轮波动收缩" in reason or "识别到平底" in reason for reason in reasons)
    report["pattern"] = "vcp"
    assert any("缺少完整的 VCP" in reason for reason in score_reasons(report, load_model("base-v4")))
    report['geometry']['vcp_evidence'] = {'qualified': True, 'depths': [.15, .08, .04]}
    assert any("先识别出基底" in reason for reason in score_reasons(report, load_model("base-v4")))


def test_late_context_remains_visible_in_compact_reasons_with_many_warnings():
    report = {"status": "damaged", "warnings": [
        "failed_rebound_below_prior_low", "material_lower_low_sequence", "repeated_unrepaired_selloffs",
        "falling_intermediate_trend", "failed_frozen_pivot", "early_trend_repair",
    ], "base_context": {"stage": {"maturity": "late"}}}
    reasons = score_reasons(report, load_model("base-v4"))
    assert len(reasons) <= 6
    assert "反弹后再次跌破前低" in reasons[0]
    assert any("偏后期" in reason and "不加分" in reason for reason in reasons)


def test_base_api_preserves_compact_schema_and_hides_catalogue(cached_data):
    compact = setup_queries.get_setup_report("NVDA", model_version="base-v4")
    details = setup_queries.get_setup_report("NVDA", model_version="base-v4", include_details=True)
    rankings = setup_queries.get_setup_rankings(symbols=["NVDA"], model_version="base-v4")
    assert compact["schema_version"] == rankings["schema_version"] == 2
    assert not {"base_context", "base_id", "geometry"} & compact.keys()
    assert {
        "actionable",
        "pattern",
        "trend_phase",
        "leadership",
        "rs_rating",
        "rs_new_high_before_price",
        "close",
        "pivot",
        "distance_to_pivot",
        "invalidation_level",
        "risk_to_structure",
        "market_regime",
        "exit_risk",
    }.issubset(compact.keys())
    assert "base_context" in details["details"]
    assert compact["conditions_markdown"] == rankings["conditions_markdown"]
    assert {k: v for k, v in details.items() if k != "details"} == compact


def test_actionable_requires_prior_advance_leadership():
    import numpy as np
    import pandas as pd

    from trenddeck.setups.engine import score_setup

    # Flat gentle drift (no meaningful prior advance relative to own volatility)
    # followed by a tight shelf must NOT be marked actionable.
    base_prices = np.r_[
        np.linspace(98.0, 100.0, 250),
        [100.0, 99.6, 99.2, 99.6, 99.8, 99.5, 99.7, 99.9, 99.7, 99.8, 99.9],
    ]
    frame = pd.DataFrame(
        {
            "Date": pd.bdate_range("2024-01-02", periods=len(base_prices)),
            "Open": base_prices,
            "High": base_prices * 1.004,
            "Low": base_prices * 0.996,
            "Close": base_prices,
            "Volume": np.r_[np.full(len(base_prices) - 11, 1_000_000.0), np.full(11, 300_000.0)],
            "PriceMode": "adjusted",
        }
    )
    bench = frame.copy()
    result = score_setup(frame, bench)
    assert result["leadership"] is False
    assert result["actionable"] is False


def test_chart_helpers_compute_vol_ma50_and_causal_rs_line():
    import numpy as np
    import pandas as pd

    from trenddeck.setups.chart import compute_chart_rs_line, compute_chart_volume_ma50

    dates = pd.bdate_range("2024-01-02", periods=60)
    stock = pd.DataFrame(
        {
            "Date": dates,
            "Open": np.linspace(100.0, 120.0, 60),
            "High": np.linspace(101.0, 121.0, 60),
            "Low": np.linspace(99.0, 119.0, 60),
            "Close": np.linspace(100.0, 120.0, 60),
            "Volume": np.full(60, 2_000_000.0),
        }
    )
    bench = stock.copy()
    bench["Close"] = np.full(60, 100.0)
    bench["Open"] = np.full(60, 100.0)
    bench["High"] = np.full(60, 101.0)
    bench["Low"] = np.full(60, 99.0)

    vol_ma50 = compute_chart_volume_ma50(stock, start=40)
    assert len(vol_ma50) == 20
    assert np.isnan(vol_ma50[:9]).all()
    assert np.allclose(vol_ma50[9:], 2.0)

    cutoff = dates[-1].strftime("%Y-%m-%d")
    rs = compute_chart_rs_line(stock.iloc[40:].reset_index(drop=True), bench, cutoff, "NVDA")
    assert rs is not None and len(rs) == 20
    assert rs[0] == pytest.approx(100.0)
    assert rs[-1] > rs[0]
    assert compute_chart_rs_line(stock.iloc[40:].reset_index(drop=True), bench, cutoff, "SPY") is None

    # Adding future benchmark rows beyond cutoff must not change the RS line.
    future_bench = pd.concat(
        [
            bench,
            pd.DataFrame(
                {
                    "Date": [dates[-1] + pd.Timedelta(days=3)],
                    "Open": [500.0],
                    "High": [505.0],
                    "Low": [495.0],
                    "Close": [500.0],
                    "Volume": [1_000_000.0],
                }
            ),
        ],
        ignore_index=True,
    )
    rs_replay = compute_chart_rs_line(stock.iloc[40:].reset_index(drop=True), future_bench, cutoff, "NVDA")
    assert rs_replay is not None and np.allclose(rs_replay, rs)


def test_rs_new_high_before_price_and_exit_risk_facts():
    import numpy as np
    import pandas as pd

    from trenddeck.setups.risk import exit_risk_context, relative_context

    # Stock holds -4% below its 63d peak while SPY drops -12%: RS hits new high before price.
    dates = pd.bdate_range("2024-01-02", periods=64)
    stock_c = np.r_[np.linspace(100.0, 120.0, 40), np.linspace(120.0, 115.0, 24)]
    bench_c = np.r_[np.linspace(100.0, 108.0, 40), np.linspace(108.0, 95.0, 24)]
    aligned = pd.DataFrame({"Date": dates, "Close_x": stock_c, "Close_y": bench_c})
    rel = relative_context(aligned, {"rs_drawdown_floor": 0.03, "rs_drawdown_multiplier": 2.5})
    assert rel["rs_at_63_high"] is True
    assert rel["rs_new_high_before_price"] is True

    # Exit risk flags heavy-volume MA50 breakdown and failed breakout below pivot.
    c = np.r_[np.linspace(100.0, 120.0, 60), [118.0, 115.0, 107.0]]
    h = c * 1.01
    lo = c * 0.99
    # Weak close on latest bar + heavy volume
    h[-1] = 112.0
    lo[-1] = 106.5
    c[-1] = 107.0
    v = np.r_[np.full(62, 1_000_000.0), [2_000_000.0]]
    trp = np.full(len(c), 0.02)
    ma = {
        20: pd.Series(c).rolling(20).mean().to_numpy(),
        50: pd.Series(c).rolling(50).mean().to_numpy(),
    }
    risk = exit_risk_context(c, h, lo, v, trp, ma, len(c) - 1, pivot=119.0, recent_breakout=True)
    assert risk["severity"] == "high"
    assert risk["ma50_heavy_volume_break"] is True
    assert risk["failed_breakout_below_pivot"] is True
    assert "ma50_heavy_volume_break" in risk["signals"]
    assert "failed_breakout_below_pivot" in risk["signals"]


def test_slow_low_vol_drift_scores_lower_leadership_than_real_advance():
    import numpy as np
    import pandas as pd

    from trenddeck.setups.engine import SetupSeries

    def make_series(end_price: float) -> SetupSeries:
        c = np.r_[np.linspace(100.0, end_price, 70)]
        f = pd.DataFrame(
            {
                "Date": pd.bdate_range("2024-01-02", periods=len(c)),
                "Open": c,
                "High": c * 1.003,
                "Low": c * 0.997,
                "Close": c,
                "Volume": np.full(len(c), 1_000_000.0),
                "PriceMode": "adjusted",
            }
        )
        return SetupSeries(f)

    slow = make_series(106.0).prior_advance(69)
    strong = make_series(125.0).prior_advance(69)
    assert slow["prior_advance_quality"] < strong["prior_advance_quality"]
    assert slow["prior_advance_quality"] < 0.75
    assert strong["prior_advance_quality"] >= 0.9


def test_vcp_recalls_terminal_contraction_from_right_side_pause():
    import numpy as np
    import pandas as pd

    from trenddeck.setups.engine import SetupSeries

    # Prior strong advance, deep 18% first contraction, recovery, then a tight 4.5%
    # right-side pause on drying volume that might be too shallow for coarse swings alone.
    c = np.r_[
        np.linspace(50.0, 100.0, 220),
        np.linspace(100.0, 82.0, 14),
        np.linspace(82.0, 99.0, 16),
        [99.0, 97.0, 95.5, 96.5, 97.5, 96.2, 97.8, 98.2, 98.5],
    ]
    vol = np.r_[np.full(250, 1_500_000.0), np.full(9, 450_000.0)]
    f = pd.DataFrame(
        {
            "Date": pd.bdate_range("2023-01-02", periods=len(c)),
            "Open": c,
            "High": c * 1.004,
            "Low": c * 0.996,
            "Close": c,
            "Volume": vol,
            "PriceMode": "adjusted",
        }
    )
    report = SetupSeries(f).score()
    g = report["geometry"]
    assert g["base_id"]
    assert len(g["contractions"]) >= 2
    assert g["vcp_evidence"]["qualified"] is True
    assert report["pattern"] == "vcp"
