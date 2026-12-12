"""Causal IPO Primary Base observation (Momentum Masters S2-8 / Think & Trade Ch.7).

Evaluates recent IPOs (20-252 trading sessions) without requiring MA150/MA200,
checking post-IPO consolidation depth, right-side tightness, volume dry-up,
and support above the IPO base floor.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from trenddeck.setups.engine import clean_history
from trenddeck.setups.model import SetupModel, load_model

RULES = {
    "min_bars": 20,
    "max_bars_for_ipo_mode": 252,
    "min_base_bars": 10,
    "max_base_depth": 0.35,
    "max_right_side_width": 0.12,
    "ready_distance": 0.04,
    "max_risk": 0.10,
    "breakout_volume_ratio": 1.4,
    "min_dollar_volume": 2_000_000.0,
}

STATUS_ORDER = {
    "breakout_confirmed": 0,
    "ready": 1,
    "breakout_unconfirmed": 2,
    "developing": 3,
    "above_pivot": 4,
    "extended": 5,
    "invalidated": 6,
    "not_ipo_window": 7,
    "insufficient_history": 8,
}

STATUS_TEXT = {
    "breakout_confirmed": "次新股（IPO）首基底放量收强突破，具备机构建仓加速特征。",
    "ready": "次新股首基底右侧收紧缩量，价格临近 IPO 高点/枢轴位，进入准备状态。",
    "breakout_unconfirmed": "价格已越过 IPO 首基底枢轴位，但成交量或收盘强度尚未充分确认。",
    "developing": "次新股正在构筑上市后首基底，右侧收紧或临近度尚未完全到位。",
    "above_pivot": "次新股已站上首基底枢轴位上方，注意观察跟进量能与回踩支撑。",
    "extended": "次新股已明显偏离 10/20 日均线或枢轴位，当前不适合追高。",
    "invalidated": "次新股跌破首基底关键支撑或回撤超过 35%，需等待重新筑底。",
    "not_ipo_window": "交易历史已满 253 日，请直接使用标准 base 模型评估。",
    "insufficient_history": "上市交易不足 20 个交易日，历史过短暂不判断 IPO 首基底。",
}


def conditions_markdown() -> str:
    return (
        "### 次新股 IPO 首基底观察条件（ipo）\n\n"
        "针对上市满 20–252 个交易日、尚无完整 MA200 历史的新股（《Momentum Masters》S2-8 / *Think & Trade* Ch.7）。\n\n"
        f"- 交易历史：至少 {RULES['min_bars']} 个交易日，无需等待 253 日 MA200。\n"
        f"- 首基底结构：上市后形成高点并至少整理 {RULES['min_base_bars']} 日，最大回撤不超过 {RULES['max_base_depth']:.0%}，"
        "价格需站上 MA10/MA20 且右侧 5–10 日区间收窄至 12% 以内、成交量相对整理前萎缩。\n"
        f"- 枢轴与风险：以整理前高点为枢轴位，右侧低点下方 0.5% 为失效参考，距止损不超过 {RULES['max_risk']:.0%}。\n"
        "- 该分支返回阶段与结构证据，`score=null`；满 253 日后应切换至 `setup_type='base'`。"
    )


def fingerprints(model: SetupModel) -> dict[str, str]:
    config = hashlib.sha256((model.config_hash + json.dumps(RULES, sort_keys=True)).encode()).hexdigest()[:16]
    engine = hashlib.sha256(model.engine_hash.encode() + Path(__file__).read_bytes()).hexdigest()[:16]
    return {"config_hash": config, "engine_hash": engine}


def evaluate_ipo_base(
    frame: pd.DataFrame,
    benchmark: pd.DataFrame | None = None,
    as_of: str | None = None,
    model: SetupModel | None = None,
) -> dict[str, Any]:
    """Evaluate causal IPO primary base for stocks with 20..252 sessions."""
    model = model or load_model()
    if as_of is not None:
        frame = frame.loc[pd.to_datetime(frame.Date) <= pd.Timestamp(as_of)]
        if benchmark is not None and not benchmark.empty:
            benchmark = benchmark.loc[pd.to_datetime(benchmark.Date) <= pd.Timestamp(as_of)]
    f = clean_history(frame)
    n = len(f)
    if n < RULES["min_bars"]:
        return {
            "setup_type": "ipo",
            "as_of_session": str(f.Date.iloc[-1])[:10] if n else None,
            "score": None,
            "status": "insufficient_history",
            "actionable": False,
            "bars": n,
            "reasons": [STATUS_TEXT["insufficient_history"]],
            "close": float(f.Close.iloc[-1]) if n else None,
            "pivot": None,
            "invalidation_level": None,
            "risk_to_structure": None,
            "risk_in_atr": None,
            "ipo_base": None,
        }

    h = f.High.to_numpy(float)
    low = f.Low.to_numpy(float)
    c = f.Close.to_numpy(float)
    v = f.Volume.to_numpy(float)
    dates = f.Date.to_numpy()
    i = n - 1
    close = float(c[i])

    if n > RULES["max_bars_for_ipo_mode"]:
        return {
            "setup_type": "ipo",
            "as_of_session": str(dates[i])[:10],
            "score": None,
            "status": "not_ipo_window",
            "actionable": False,
            "bars": n,
            "reasons": [STATUS_TEXT["not_ipo_window"]],
            "close": close,
            "pivot": None,
            "invalidation_level": None,
            "risk_to_structure": None,
            "risk_in_atr": None,
            "ipo_base": None,
        }

    prev = f.Close.shift()
    tr = pd.concat([f.High - f.Low, (f.High - prev).abs(), (f.Low - prev).abs()], axis=1).max(axis=1)
    trp = (tr / prev).fillna(0.0).to_numpy()
    atr_win = trp[max(1, i - 20) : i]
    atr20 = float(np.mean(atr_win)) if len(atr_win) else 0.03

    ma10 = float(np.mean(c[max(0, i - 9) : i + 1]))
    ma20 = float(np.mean(c[max(0, i - 19) : i + 1]))
    price_mode = (
        "adjusted"
        if "PriceMode" in f and f.PriceMode.eq("adjusted").all()
        else "unknown_or_mixed"
    )
    liquid = bool(np.mean(c[max(0, i - 19) : i + 1] * v[max(0, i - 19) : i + 1]) >= RULES["min_dollar_volume"])

    # Freeze base geometry strictly BEFORE signal bar i (indices 0..i-1)
    prior_h = h[:i]
    prior_l = low[:i]
    prior_v = v[:i]
    peak_i = int(np.argmax(prior_h))
    pivot = float(prior_h[peak_i])
    base_bars = i - peak_i
    base_low = float(np.min(prior_l[peak_i:i]))
    base_depth = float(1.0 - base_low / pivot) if pivot > 0 else 1.0

    # Right-side tightness over last 5-10 sessions before signal bar
    rs_len = min(10, max(5, base_bars // 2)) if base_bars >= 5 else min(5, i)
    rs_start = max(peak_i, i - rs_len)
    rs_high = float(np.max(prior_h[rs_start:i]))
    rs_low = float(np.min(prior_l[rs_start:i]))
    rs_width = float(1.0 - rs_low / rs_high) if rs_high > 0 else 1.0
    vol_ref_end = max(5, rs_start)
    vol_ref = float(np.median(prior_v[:vol_ref_end])) if vol_ref_end > 0 else float(np.median(prior_v))
    rs_vol_ratio = round(float(np.mean(prior_v[rs_start:i]) / vol_ref), 2) if vol_ref > 0 else None

    vol_base_50 = float(np.mean(v[max(0, i - 50) : i]))
    today_vol_ratio = round(float(v[i] / vol_base_50), 2) if vol_base_50 > 0 else 0.0
    clv = float((close - low[i]) / max(h[i] - low[i], 1e-8))

    invalidation_level = round(rs_low * 0.995, 4)
    risk = float(1.0 - invalidation_level / close) if close > 0 else None
    risk_in_atr = round(risk / max(atr20, 1e-8), 2) if risk is not None and atr20 > 0 else None
    distance = float(close / pivot - 1.0) if pivot > 0 else 0.0

    crossed = bool(close > pivot and c[i - 1] <= pivot)
    confirmed = bool(crossed and today_vol_ratio >= RULES["breakout_volume_ratio"] and clv >= 0.6)
    base_valid = bool(
        base_bars >= RULES["min_base_bars"]
        and base_depth <= RULES["max_base_depth"]
        and rs_width <= RULES["max_right_side_width"]
        and close >= ma20
    )
    extended = bool((ma20 > 0 and close / ma20 - 1.0 > 0.18) or distance > 0.08)

    if base_depth > RULES["max_base_depth"] or close < base_low * 0.99:
        status = "invalidated"
    elif extended:
        status = "extended"
    elif confirmed and base_valid:
        status = "breakout_confirmed"
    elif crossed and base_valid:
        status = "breakout_unconfirmed"
    elif distance > 0:
        status = "above_pivot"
    elif (
        base_valid
        and close >= ma10
        and -RULES["ready_distance"] <= distance <= 0.0
        and (rs_vol_ratio is None or rs_vol_ratio <= 0.95)
    ):
        status = "ready"
    else:
        status = "developing"

    # Relative strength vs SPY over available IPO history
    rel_return = None
    if benchmark is not None and not benchmark.empty:
        b = clean_history(benchmark)
        aligned = f[["Date", "Close"]].merge(b[["Date", "Close"]], on="Date", how="inner")
        if len(aligned) >= 15 and aligned.Close_x.iloc[0] > 0 and aligned.Close_y.iloc[0] > 0:
            rel_return = round(
                float((aligned.Close_x.iloc[-1] / aligned.Close_x.iloc[0]) / (aligned.Close_y.iloc[-1] / aligned.Close_y.iloc[0]) - 1.0),
                4,
            )

    actionable = bool(
        status in {"ready", "breakout_confirmed"}
        and liquid
        and price_mode == "adjusted"
        and risk is not None
        and 0 < risk <= RULES["max_risk"]
    )
    reasons = [STATUS_TEXT[status]]
    reasons.append(
        f"上市已交易 {n} 日；首基底起于 {str(dates[peak_i])[:10]}（已整理 {base_bars} 日，深 {base_depth:.1%}），"
        f"枢轴 {pivot:.2f}，右侧宽 {rs_width:.1%}，止损参考 {invalidation_level:.2f}（风险 {risk:.1%}）。"
    )
    if rs_vol_ratio is not None:
        reasons.append(f"右侧整理均量为前期中位数的 {rs_vol_ratio:.2f} 倍。")
    if rel_return is not None:
        reasons.append(f"上市以来相对 SPY 超额收益 {rel_return:+.1%}。")
    if not liquid or price_mode != "adjusted":
        reasons.append("流动性或复权价格条件不足，暂不标为可操作。")

    return {
        "setup_type": "ipo",
        "as_of_session": str(dates[i])[:10],
        "score": None,
        "status": status,
        "actionable": actionable,
        "bars": n,
        "reasons": reasons,
        "close": close,
        "pivot": round(pivot, 4),
        "distance_to_pivot": round(distance, 4),
        "invalidation_level": invalidation_level,
        "risk_to_structure": None if risk is None else round(risk, 4),
        "risk_in_atr": risk_in_atr,
        "relative_return_since_ipo": rel_return,
        "ipo_base": {
            "peak_session": str(dates[peak_i])[:10],
            "base_bars": base_bars,
            "base_depth": round(base_depth, 4),
            "base_low": round(base_low, 4),
            "right_side_width": round(rs_width, 4),
            "right_side_volume_ratio": rs_vol_ratio,
            "today_volume_ratio": today_vol_ratio,
            "above_ma10": bool(close >= ma10),
            "above_ma20": bool(close >= ma20),
            "ipo_day_low_held": bool(float(np.min(low[1:])) >= float(low[0]) * 0.99) if n > 1 else True,
        },
    }
