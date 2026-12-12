"""Causal Stage 2 trend pullback observation (Momentum Masters S4-7, S7-6, S7-9).

Observes orderly 3%-15% pullbacks to MA10, MA20, or MA50 inside an established
Stage 2 uptrend, strictly separating 'waiting_turn' (never catch falling knives)
from 'turned_up' (price turning higher off support with acceptable risk).
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from trenddeck.setups.engine import MIN_BARS, clean_history
from trenddeck.setups.model import SetupModel, load_model

RULES = {
    "peak_lookback": 40,
    "min_pullback": 0.03,
    "max_pullback": 0.15,
    "max_pullback_bars": 20,
    "ma_proximity_atr": 1.5,
    "max_risk": 0.10,
    "min_dollar_volume": 2_000_000.0,
}

STATUS_ORDER = {
    "turned_up": 0,
    "waiting_turn": 1,
    "extended": 2,
    "no_pullback": 3,
    "damaged": 4,
    "outside_stage2": 5,
    "insufficient_history": 6,
}

STATUS_TEXT = {
    "turned_up": "Stage 2 强势股缩量有序回踩关键均线后已出现向上拐头信号，可结合止损风险观察。",
    "waiting_turn": "Stage 2 强势股正在有序回踩均线支撑，但尚未看到向上拐头确认；按大师原则不接飞刀。",
    "extended": "处于上升趋势但偏离短期均线较远，不属于均线回踩买点。",
    "no_pullback": "上升趋势完好，但近期回撤不足 3% 或不在关键均线支撑附近。",
    "damaged": "回撤幅度超过 15% 或出现放量破位，不再属于温和趋势回踩。",
    "outside_stage2": "尚未满足 Stage 2 长期上升趋势，不适合做强势趋势回踩。",
    "insufficient_history": "历史不足 253 根日线，暂不判断 Stage 2 趋势回踩。",
}


def conditions_markdown() -> str:
    return (
        "### Stage 2 强势趋势回踩观察条件（trend_pullback）\n\n"
        "独立于深度修复分支（pullback >= 15%），专门识别上升趋势主升浪中向 MA10/MA20/MA50 的温和有序回踩（《Momentum Masters》S4-7 / S7-6 / S7-9）。\n\n"
        "- 长期趋势：收盘站上 MA150/MA200，MA50 > MA150 > MA200 且 MA200 较 21 日前上升。\n"
        f"- 有序回撤：自近 {RULES['peak_lookback']} 日高点回撤 {RULES['min_pullback']:.0%}–{RULES['max_pullback']:.0%}，"
        f"回踩持续不超过 {RULES['max_pullback_bars']} 个交易日，且回踩段均量低于回踩前 50 日均量。\n"
        f"- 均线支撑：回踩低点触及或靠近 MA10、MA20 或 MA50（{RULES['ma_proximity_atr']:g} 倍 20 日 ATR 内），且收盘未有效跌破 MA50。\n"
        "- 绝不接飞刀：区分 `waiting_turn`（仍在回落）与 `turned_up`（收阳且收盘站上前日高点或收盘位于日内上半区且收高于前日）。\n"
        f"- 风险控制：以回踩低点下方 0.5% 为结构止损参考，距止损不超过 {RULES['max_risk']:.0%} 且满足流动性与复权要求才标为 `actionable`。"
    )


def fingerprints(model: SetupModel) -> dict[str, str]:
    config = hashlib.sha256((model.config_hash + json.dumps(RULES, sort_keys=True)).encode()).hexdigest()[:16]
    engine = hashlib.sha256(model.engine_hash.encode() + Path(__file__).read_bytes()).hexdigest()[:16]
    return {"config_hash": config, "engine_hash": engine}


def evaluate_trend_pullback(
    frame: pd.DataFrame,
    benchmark: pd.DataFrame | None = None,
    as_of: str | None = None,
    model: SetupModel | None = None,
    *,
    market_rs_rating: int | None = None,
) -> dict[str, Any]:
    """Evaluate causal Stage 2 trend pullback on the latest bar at or before as_of."""
    model = model or load_model()
    if as_of is not None:
        frame = frame.loc[pd.to_datetime(frame.Date) <= pd.Timestamp(as_of)]
        if benchmark is not None and not benchmark.empty:
            benchmark = benchmark.loc[pd.to_datetime(benchmark.Date) <= pd.Timestamp(as_of)]
    f = clean_history(frame)
    if len(f) < MIN_BARS:
        return {
            "setup_type": "trend_pullback",
            "as_of_session": str(f.Date.iloc[-1])[:10] if len(f) else None,
            "score": None,
            "status": "insufficient_history",
            "actionable": False,
            "reasons": [STATUS_TEXT["insufficient_history"]],
            "close": float(f.Close.iloc[-1]) if len(f) else None,
            "support_ma": None,
            "support_level": None,
            "invalidation_level": None,
            "risk_to_structure": None,
            "risk_in_atr": None,
            "pullback_depth": None,
            "pullback_bars": None,
            "pullback_volume_ratio": None,
            "turned_up": False,
            "market_rs_rating": market_rs_rating,
        }

    o = f.Open.to_numpy(float)
    h = f.High.to_numpy(float)
    low = f.Low.to_numpy(float)
    c = f.Close.to_numpy(float)
    v = f.Volume.to_numpy(float)
    dates = f.Date.to_numpy()
    i = len(c) - 1
    close = float(c[i])

    ma10 = f.Close.rolling(10).mean().to_numpy()
    ma20 = f.Close.rolling(20).mean().to_numpy()
    ma50 = f.Close.rolling(50).mean().to_numpy()
    ma150 = f.Close.rolling(150).mean().to_numpy()
    ma200 = f.Close.rolling(200).mean().to_numpy()
    prev = f.Close.shift()
    tr = pd.concat([f.High - f.Low, (f.High - prev).abs(), (f.Low - prev).abs()], axis=1).max(axis=1)
    trp = (tr / prev).fillna(0.0).to_numpy()
    atr20 = float(np.mean(trp[max(0, i - 20) : i])) if i > 0 else 0.01

    price_mode = (
        "adjusted"
        if "PriceMode" in f and f.PriceMode.eq("adjusted").all()
        else "unknown_or_mixed"
    )
    liquid = bool(np.mean(c[i - 19 : i + 1] * v[i - 19 : i + 1]) >= RULES["min_dollar_volume"])
    stage2 = bool(
        close > max(ma150[i], ma200[i])
        and ma50[i] > ma150[i] > ma200[i]
        and ma200[i] > ma200[i - 21]
    )

    lookback_start = max(0, i - RULES["peak_lookback"])
    peak_i = lookback_start + int(np.argmax(h[lookback_start : i + 1]))
    peak = float(h[peak_i])
    pullback_bars = i - peak_i
    pullback_low_i = peak_i + int(np.argmin(low[peak_i : i + 1]))
    pullback_low = float(low[pullback_low_i])
    max_depth = float(1.0 - pullback_low / peak) if peak > 0 else 0.0
    current_depth = float(1.0 - close / peak) if peak > 0 else 0.0

    prior_vol = float(np.mean(v[max(0, peak_i - 50) : peak_i])) if peak_i >= 20 else float(np.mean(v[max(0, i - 50) : i]))
    pb_vol = float(np.mean(v[peak_i + 1 : i + 1])) if pullback_bars >= 1 else float(v[i])
    pb_vol_ratio = round(pb_vol / prior_vol, 2) if prior_vol > 0 else None
    volume_contracted = bool(pb_vol_ratio is not None and pb_vol_ratio <= 1.05)

    # Identify which rising moving average is supporting the pullback (MA10 / MA20 / MA50)
    support_ma: str | None = None
    support_level: float | None = None
    tol = max(0.025, RULES["ma_proximity_atr"] * atr20)
    for label, ma_arr in (("MA10", ma10), ("MA20", ma20), ("MA50", ma50)):
        val = float(ma_arr[i])
        if not np.isfinite(val) or val <= 0:
            continue
        dist_low = abs(pullback_low / val - 1.0)
        dist_close = close / val - 1.0
        if dist_low <= tol and dist_close >= -0.02:
            support_ma = label
            support_level = round(val, 4)
            break

    clv = float((close - low[i]) / max(h[i] - low[i], 1e-8))
    prev_high = float(h[i - 1])
    prev_close = float(c[i - 1])
    turned_up = bool(
        pullback_bars >= 2
        and (
            (close > prev_high and clv >= 0.55)
            or (close > prev_close and close > o[i] and clv >= 0.65 and low[i] >= pullback_low * 0.995)
        )
    )

    invalidation_level = round(pullback_low * 0.995, 4)
    risk = float(1.0 - invalidation_level / close) if close > 0 else None
    risk_in_atr = round(risk / max(atr20, 1e-8), 2) if risk is not None and atr20 > 0 else None

    heavy_breakdown = bool(
        close < ma50[i] * (1.0 - max(0.02, 1.0 * atr20))
        or max_depth > RULES["max_pullback"]
        or (pb_vol_ratio is not None and pb_vol_ratio > 1.35 and close < ma20[i])
    )
    extended_above_ma20 = bool(ma20[i] > 0 and close / ma20[i] - 1.0 > min(0.12, 3.5 * atr20))

    if not stage2:
        status = "outside_stage2"
    elif heavy_breakdown:
        status = "damaged"
    elif extended_above_ma20 and max_depth < RULES["min_pullback"]:
        status = "extended"
    elif (
        RULES["min_pullback"] <= max_depth <= RULES["max_pullback"]
        and 2 <= pullback_bars <= RULES["max_pullback_bars"]
        and support_ma is not None
    ):
        status = "turned_up" if turned_up else "waiting_turn"
    else:
        status = "no_pullback"

    rs_ok = market_rs_rating is None or market_rs_rating >= 70
    actionable = bool(
        status == "turned_up"
        and volume_contracted
        and liquid
        and price_mode == "adjusted"
        and rs_ok
        and risk is not None
        and 0 < risk <= RULES["max_risk"]
    )

    reasons = [STATUS_TEXT[status]]
    if stage2 and support_ma:
        reasons.append(
            f"近 {RULES['peak_lookback']} 日高点 {peak:.2f}（{str(dates[peak_i])[:10]}）回撤最大 {max_depth:.1%}，"
            f"当前回踩 {support_ma}（{support_level:.2f}）附近，止损参考 {invalidation_level:.2f}（风险 {risk:.1%}）。"
        )
    if pb_vol_ratio is not None and status in {"turned_up", "waiting_turn"}:
        reasons.append(
            f"回踩期均量为回踩前 50 日均量的 {pb_vol_ratio:.2f} 倍（{'缩量有序' if volume_contracted else '量能偏大，需警惕派发'}）。"
        )
    if risk_in_atr is not None and status == "turned_up" and risk_in_atr < 1.0:
        reasons.append(f"止损距离仅 {risk_in_atr:.2f}x ATR，低于正常日内波动噪音，易被洗盘触及。")
    if not liquid or price_mode != "adjusted":
        reasons.append("流动性或复权价格条件不足，暂不标为可操作。")
    if market_rs_rating is not None and market_rs_rating < 70:
        reasons.append(f"全市场 RS Rating 为 {market_rs_rating}（低于 70），领涨属性偏弱。")

    return {
        "setup_type": "trend_pullback",
        "as_of_session": str(dates[i])[:10],
        "score": None,
        "status": status,
        "actionable": actionable,
        "reasons": reasons,
        "close": close,
        "peak": peak,
        "peak_session": str(dates[peak_i])[:10],
        "pullback_low": pullback_low,
        "pullback_low_session": str(dates[pullback_low_i])[:10],
        "pullback_depth": round(max_depth, 4),
        "current_drawdown": round(current_depth, 4),
        "pullback_bars": pullback_bars,
        "pullback_volume_ratio": pb_vol_ratio,
        "volume_contracted": volume_contracted,
        "support_ma": support_ma,
        "support_level": support_level,
        "invalidation_level": invalidation_level,
        "risk_to_structure": None if risk is None else round(risk, 4),
        "risk_in_atr": risk_in_atr,
        "turned_up": turned_up,
        "market_rs_rating": market_rs_rating,
    }
