"""Causal Stage 2 trend pullback observation (Momentum Masters S4-7, S7-6, S7-9).

Observes orderly 3%-15% pullbacks to MA10, MA20, or MA50 inside an established
Stage 2 uptrend, separating a first bounce from confirmed demand.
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
    "ma_slope_bars": 5,
    "turn_min_atr": 0.5,
    "low_tolerance": 0.005,
    "max_risk": 0.10,
    "min_dollar_volume": 2_000_000.0,
}

STATUS_ORDER = {
    "turned_up": 0,
    "stabilizing": 1,
    "waiting_turn": 2,
    "extended": 3,
    "no_pullback": 4,
    "damaged": 5,
    "outside_stage2": 6,
    "insufficient_history": 7,
}

STATUS_TEXT = {
    "turned_up": "回踩关键均线后价格已向上拐头，回踩段和拐头日的量能分开观察。",
    "stabilizing": "已有反弹迹象，仍待价格推进和支撑收复确认。",
    "waiting_turn": "正在回踩均线支撑，尚未看到价格向上拐头。",
    "extended": "处于上升趋势但偏离短期均线较远，不属于均线回踩买点。",
    "no_pullback": "回撤幅度、持续时间或走平上升的均线支撑条件尚未满足。",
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
        f"回踩持续不超过 {RULES['max_pullback_bars']} 个交易日。回踩均量不超过高点前 50 日均量的 1.05 倍，"
        "当日拐头时单列当日量，不参与回踩均量和波幅计算。\n"
        f"- 支撑：低点当日 MA10/20/50 不低于 {RULES['ma_slope_bars']} 日前，距离不超过 2.5% 和 "
        f"{RULES['ma_proximity_atr']:g} 倍事前波幅中的较大值。\n"
        "- 等待（waiting_turn）与初步止跌（stabilizing）仅观察。确认（turned_up）须收复当前均线，"
        f"收盘超过前日高点、涨幅至少 {RULES['turn_min_atr']:g} ATR、收盘位置至少 55%，"
        f"当天最低价不得低于此前回踩低点超过 {RULES['low_tolerance']:.1%}。\n"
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

    # Identify which rising moving average is supporting the pullback (MA10 / MA20 / MA50)
    support_ma: str | None = None
    support_level: float | None = None
    support_today = None
    touch = pullback_low_i
    touch_atr = float(trp[touch - 20 : touch].mean())
    tol = max(0.025, RULES["ma_proximity_atr"] * touch_atr)
    nearest = float("inf")
    for label, ma_arr in (("MA10", ma10), ("MA20", ma20), ("MA50", ma50)):
        val = float(ma_arr[touch])
        if not np.isfinite(val) or val <= 0 or val < ma_arr[touch - RULES["ma_slope_bars"]]:
            continue
        dist_low = abs(pullback_low / val - 1.0)
        if dist_low <= tol and dist_low < nearest and close >= ma_arr[i] * 0.98:
            nearest = dist_low
            support_ma = label
            support_level = round(val, 4)
            support_today = float(ma_arr[i])

    clv = float((close - low[i]) / max(h[i] - low[i], 1e-8))
    prev_high = float(h[i - 1])
    prev_close = float(c[i - 1])
    prior_low = float(low[peak_i:i].min()) if pullback_bars else None
    bounce = bool(
        pullback_bars >= 2
        and (
            (close > prev_high and clv >= 0.55)
            or (close > prev_close and close > o[i] and clv >= 0.65)
        )
    )
    turn_checks = {
        "above_prior_high": close > prev_high,
        "price_progress": close / prev_close - 1 >= RULES["turn_min_atr"] * atr20,
        "prior_low_held": bool(prior_low is not None and low[i] >= prior_low * (1 - RULES["low_tolerance"])),
        "support_reclaimed": support_today is not None and close >= support_today,
        "strong_close": clv >= 0.55,
    }
    confirmed = bounce and all(turn_checks.values())

    # Keep the turn bar out of both the volume gate and the heavy-breakdown check.
    leg = slice(peak_i + 1, i if bounce else i + 1)
    prior_vol = float(v[peak_i - 50 : peak_i].mean())
    pb_vol = float(v[leg].mean()) if v[leg].size else None
    pb_vol_ratio = round(pb_vol / prior_vol, 2) if pb_vol is not None and prior_vol > 0 else None
    volume_contracted = bool(pb_vol_ratio is not None and pb_vol_ratio <= 1.05)
    prior_range = float(trp[peak_i - 20 : peak_i].mean())
    range_ratio = float(trp[leg].mean() / prior_range) if v[leg].size >= 2 and prior_range > 0 else None
    turn_ratio = float(v[i] / prior_vol) if bounce and prior_vol > 0 else None
    turn_vs_leg = float(v[i] / pb_vol) if bounce and pb_vol else None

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
        status = "turned_up" if confirmed else "stabilizing" if bounce else "waiting_turn"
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
    if status == "stabilizing":
        missing = {
            "above_prior_high": "收盘越过前日高点",
            "price_progress": f"涨幅达到 {RULES['turn_min_atr']:g} ATR",
            "prior_low_held": "守住此前回踩低点容差带",
            "support_reclaimed": "收复当前均线",
            "strong_close": "收在日内区间 55% 及以上",
        }
        reasons.append("未满足" + "、".join(missing[k] for k, passed in turn_checks.items() if not passed) + "。")
    if stage2 and support_ma:
        reasons.append(
            f"近 {RULES['peak_lookback']} 日高点 {peak:.2f}（{str(dates[peak_i])[:10]}）回撤最大 {max_depth:.1%}，"
            f"低点当日 {support_ma} 为 {support_level:.2f}，当前为 {support_today:.2f}，"
            f"结构失效参考 {invalidation_level:.2f}（距离 {risk:.1%}）。"
        )
    if pb_vol_ratio is not None and status in {"turned_up", "stabilizing", "waiting_turn"}:
        reasons.append(
            f"回踩均量为高点前 50 日均量的 {pb_vol_ratio:.2f} 倍。"
        )
        if turn_vs_leg is not None:
            reasons.append(f"反弹日成交量为此前回踩均量的 {turn_vs_leg:.2f} 倍。")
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
        "pullback_range_ratio": range_ratio,
        "turn_volume_ratio": turn_ratio,
        "turn_vs_pullback": turn_vs_leg,
        "volume_contracted": volume_contracted,
        "support_ma": support_ma,
        "support_level": support_level,
        "support_today": support_today,
        "prior_pullback_low": prior_low,
        "turn_checks": turn_checks,
        "invalidation_level": invalidation_level,
        "risk_to_structure": None if risk is None else round(risk, 4),
        "risk_in_atr": risk_in_atr,
        "turned_up": status == "turned_up",
        "market_rs_rating": market_rs_rating,
    }
