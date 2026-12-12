"""Agent services for market queries and explicit watchlist membership changes."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import date, datetime, timezone
from typing import Any

import numpy as np
import pandas as pd

from trenddeck import market, storage
from trenddeck import universe as market_universe
from trenddeck.alerts import load_alert_log, prune_alert_snapshot
from trenddeck.analysis import analyze_frames, build_summary_fields, serialize_history
from trenddeck.config import DEFAULT_BENCHMARK, DEFAULT_HISTORY_PERIOD, SECTOR_THEME_ETFS
from trenddeck.indicators import (
    BASE_TREND_SPECS,
    AnalysisContext,
    add_indicators,
    compute_rs_proxy,
)
from trenddeck.utils import normalize_symbol


def valid_symbol(value: str) -> str:
    symbol = normalize_symbol(value)
    if not re.fullmatch(r"[A-Z0-9^][A-Z0-9^\-]{0,31}", symbol):
        raise ValueError("Use a stock symbol such as NVDA or BRK-B (maximum 32 characters).")
    return symbol


def get_watchlist() -> dict[str, Any]:
    """Read membership, group IDs and manual holdings without price-cache dependencies."""
    with storage.WATCHLIST_LOCK:
        state = storage.load_watchlist_state()
        configured = state is not None
        if state is None:
            state = storage.normalize_watchlist_state(
                {"watchlist": storage.DEFAULT_WATCHLIST, "groups": storage.DEFAULT_WATCHLIST_GROUPS}
            )
        notes = storage.load_symbol_notes() or {}
    return {
        "schema_version": 1,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "read_only": True,
        "configured": configured,
        "watchlist": state["watchlist"],
        "groups": state["groups"],
        "total_symbols": len(state["watchlist"]),
        "items": [
            {
                "symbol": symbol,
                "group_ids": [group["id"] for group in state["groups"] if symbol in group["symbols"]],
                "isHolding": bool(notes.get(symbol, {}).get("isHolding")),
                "costBasis": notes.get(symbol, {}).get("costBasis"),
                "shares": notes.get(symbol, {}).get("shares"),
            }
            for symbol in state["watchlist"]
        ],
        "holding_source": "Current manually maintained notes, not live brokerage positions.",
    }


def _update_watchlist_symbol(symbol: str, *, remove: bool, group_id: str | None = None) -> dict[str, Any]:
    symbol = valid_symbol(symbol)
    with storage.WATCHLIST_LOCK:
        state, changed = storage.update_watchlist_symbol(symbol, remove=remove, group_id=group_id)
        if remove:
            prune_alert_snapshot(state["watchlist"])
    return {
        "schema_version": 1,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "read_only": False,
        "symbol": symbol,
        "action": "remove" if remove else "add",
        "changed": changed,
        "is_in_watchlist": symbol in state["watchlist"],
        "watchlist": state["watchlist"],
        "groups": state["groups"],
    }


def add_watchlist_symbol(symbol: str, group_id: str | None = None) -> dict[str, Any]:
    """Add membership and optionally assign an existing group; no market request."""
    return _update_watchlist_symbol(symbol, remove=False, group_id=group_id)


def remove_watchlist_symbol(symbol: str) -> dict[str, Any]:
    """Remove membership and group references, preserving notes and price history."""
    return _update_watchlist_symbol(symbol, remove=True)


def valid_date(value: str | None) -> str | None:
    if value is None:
        return None
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise ValueError("Dates must use YYYY-MM-DD.")
    return date.fromisoformat(value).isoformat()


def latest_date(frame: pd.DataFrame) -> str | None:
    return None if frame.empty else frame["Date"].iloc[-1].strftime("%Y-%m-%d")


def read_history(symbol: str, end_date: str | None = None) -> pd.DataFrame:
    # Prefer the local Massive SQLite store when fresh; fall back to Tiingo CSV cache.
    massive_frame = pd.DataFrame()
    if market_universe.get_market_db_path().exists():
        try:
            massive_frame = market_universe.load_market_history(symbol, end_date)
        except (OSError, ValueError):
            massive_frame = pd.DataFrame()

    csv_frame = pd.DataFrame()
    try:
        csv_frame = market.load_history_cache(symbol, "3y")
    except (OSError, ValueError, KeyError) as exc:
        if massive_frame.empty:
            raise ValueError(f"Cannot read the local price cache for {symbol}.") from exc
    if not csv_frame.empty:
        required = {"Date", "Open", "High", "Low", "Close", "Volume"}
        if not required.issubset(csv_frame.columns):
            if massive_frame.empty:
                raise ValueError(f"The local price cache for {symbol} is missing OHLCV columns.")
            csv_frame = pd.DataFrame()
        else:
            csv_frame = csv_frame.sort_values("Date").drop_duplicates("Date", keep="last")
            if end_date:
                csv_frame = csv_frame.loc[csv_frame["Date"] <= pd.Timestamp(end_date)]
            csv_frame = csv_frame.reset_index(drop=True)

    if not massive_frame.empty:
        if csv_frame.empty or massive_frame["Date"].iloc[-1] >= csv_frame["Date"].iloc[-1]:
            return massive_frame.reset_index(drop=True)
    return csv_frame


def context_for(
    frame: pd.DataFrame,
    benchmark: pd.DataFrame,
    *,
    market_rs_rating: int | None = None,
) -> AnalysisContext:
    history = add_indicators(frame)
    aligned_benchmark = (
        benchmark.loc[benchmark["Date"] <= frame["Date"].iloc[-1]] if not benchmark.empty else benchmark
    )
    enriched_benchmark = add_indicators(aligned_benchmark) if not aligned_benchmark.empty else pd.DataFrame()
    score, detail = (
        compute_rs_proxy(history, enriched_benchmark)
        if not enriched_benchmark.empty
        else (None, "SPY cache unavailable")
    )
    return AnalysisContext(history, enriched_benchmark, history.iloc[-1], score, detail, market_rs_rating)


def compact_summary(symbol: str, frame: pd.DataFrame, benchmark: pd.DataFrame) -> dict[str, Any]:
    rs_rating = market_universe.lookup_symbol_rs_rating(symbol, latest_date(frame))
    context = context_for(frame, benchmark, market_rs_rating=rs_rating)
    summary, checks = build_summary_fields(symbol, context.stock, context)
    keys = (
        "symbol",
        "latestDate",
        "latestClose",
        "dailyChangePct",
        "fiveDayChangePct",
        "latestVolumeRatioMA50",
        "latestMA50",
        "crossedAboveMA50",
        "crossedBelowMA50",
        "isSixMonthHigh",
        "isSixMonthLow",
        "trendPassCount",
        "trendTotal",
        "trendTemplateVariantMatch",
        "previousRangeBelowMA50",
    )
    result = {key: summary[key] for key in keys}
    result["rsScore"] = None if context.rs_score is None else round(context.rs_score, 1)
    result["rsRating"] = rs_rating
    result["checks"] = {
        spec.key: {"name": check.name, "passed": check.passed}
        for spec, check in zip(BASE_TREND_SPECS, checks)
    }
    return result


def session_changes(current: dict[str, Any], previous: dict[str, Any] | None) -> list[dict[str, Any]]:
    events = []

    def add(kind: str, value: Any = None) -> None:
        events.append({"type": kind, "value": value})

    if previous is not None:
        now_full = current["trendPassCount"] == current["trendTotal"]
        was_full = previous["trendPassCount"] == previous["trendTotal"]
        if now_full != was_full:
            add("trend_template_entered" if now_full else "trend_template_exited")
        for key, check in current["checks"].items():
            old = previous["checks"][key]["passed"]
            if check["passed"] != old:
                add(
                    "trend_check_changed",
                    {"key": key, "name": check["name"], "before": old, "after": check["passed"]},
                )
    for field, kind in (
        ("crossedAboveMA50", "crossed_above_ma50"),
        ("crossedBelowMA50", "crossed_below_ma50"),
        ("isSixMonthHigh", "six_month_closing_high"),
        ("isSixMonthLow", "six_month_closing_low"),
    ):
        if current[field]:
            add(kind)
    for field, threshold, kind in (
        ("dailyChangePct", 0.05, "large_daily_move"),
        ("fiveDayChangePct", 0.08, "large_five_session_move"),
    ):
        value = current[field]
        if value is not None and abs(value) >= threshold:
            add(kind, value)
    volume = current["latestVolumeRatioMA50"]
    if volume is not None and (volume >= 1.5 or volume <= 0.5):
        add("high_volume" if volume >= 1.5 else "low_volume", volume)
    return events


def metadata() -> dict[str, Any]:
    has_massive = market_universe.get_market_db_path().exists()
    source = (
        "local Massive US-equity SQLite (split-adjusted; Tiingo CSV fallback)"
        if has_massive
        else "local Tiingo daily cache"
    )
    limitations = (
        [
            "Store dates are data cutoffs, not proof that the latest scheduled refresh succeeded.",
            "rsRating is a 1-99 cross-sectional percentile across liquid US equities in the local Massive store; rsScore is the local weighted excess-return proxy versus SPY.",
            "Massive SQLite bars are causally split-adjusted (excluding cash dividends/ETF distributions) and omit OTC securities (include_otc=false).",
        ]
        if has_massive
        else [
            "Cache dates are data cutoffs, not proof that the latest scheduled refresh succeeded.",
            "RS is a local weighted excess-return score versus SPY, not the official IBD percentile.",
        ]
    )
    return {
        "schema_version": 2,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source": source,
        "read_only": True,
        "refresh_status": "not_tracked",
        "units": {
            "returns": "fraction: 0.05 = 5%",
            "volume": "shares",
            "volume_ratio": "multiple of 50-session average",
        },
        "limitations": limitations,
    }


def latest_alerts_by_symbol() -> dict[str, list[dict[str, Any]]]:
    """Keep all messages in each symbol's latest batch, comparing actual instants."""
    result: dict[str, list[dict[str, Any]]] = {}
    timestamps: dict[str, datetime] = {}
    for alert in load_alert_log():
        symbol = alert["symbol"]
        timestamp = datetime.fromisoformat(alert["createdAt"].replace("Z", "+00:00"))
        if timestamp.tzinfo is None:
            timestamp = timestamp.replace(tzinfo=timezone.utc)
        if symbol not in timestamps or timestamp > timestamps[symbol]:
            timestamps[symbol] = timestamp
            result[symbol] = [alert]
        elif timestamp == timestamps[symbol]:
            result[symbol].append(alert)
    return result


def count_distribution_days(frame: pd.DataFrame, window: int = 25) -> int | None:
    """Count O'Neil-style distribution days (-0.2% or worse on higher volume) in the last window sessions."""
    if len(frame) < 2:
        return None
    tail = frame[["Close", "Volume"]].tail(window + 1).copy()
    prev_close = tail["Close"].shift(1)
    prev_volume = tail["Volume"].shift(1)
    valid = prev_close.notna() & (prev_close > 0) & prev_volume.notna()
    daily_return = (tail["Close"] / prev_close - 1).where(valid)
    hits = (daily_return <= -0.002) & (tail["Volume"] > prev_volume)
    return int(hits.iloc[1:].sum())


def analyze_index_action(frame: pd.DataFrame, window: int = 25) -> dict[str, Any]:
    """Causal O'Neil index diagnostics: expiring distribution days, stalling days, and FTD."""
    n = len(frame)
    if n < 2:
        return {
            "distributionDays25": None,
            "activeDistributionDays25": None,
            "stallingDays25": None,
            "rallyAttemptDay": None,
            "followThroughDay": None,
            "ftdIntact": None,
        }
    c = frame["Close"].to_numpy(dtype=float)
    h = frame["High"].to_numpy(dtype=float)
    lo = frame["Low"].to_numpy(dtype=float)
    v = frame["Volume"].to_numpy(dtype=float)
    dates = frame["Date"].dt.strftime("%Y-%m-%d").to_numpy()

    start = max(1, n - window)
    raw_dist = 0
    active_dist = 0
    stalling = 0
    for j in range(start, n):
        if c[j - 1] <= 0:
            continue
        ret = float(c[j] / c[j - 1] - 1.0)
        if ret <= -0.002 and v[j] > v[j - 1]:
            raw_dist += 1
            # O'Neil expiration rule: distribution day expires if index later rallies >= 5% from its close
            future_max = float(np.max(c[j + 1 :])) if j + 1 < n else c[j]
            if future_max < c[j] * 1.05:
                active_dist += 1
        elif j >= 20:
            vol_avg20 = float(np.mean(v[j - 20 : j]))
            high20 = float(np.max(h[j - 20 : j]))
            clv = float((c[j] - lo[j]) / max(h[j] - lo[j], 1e-8))
            if (
                h[j] >= high20 * 0.995
                and 0.0 <= ret <= 0.004
                and clv < 0.40
                and v[j] >= v[j - 1] * 1.05
                and vol_avg20 > 0
                and v[j] >= vol_avg20
            ):
                stalling += 1

    # Rally Attempt & Follow-Through Day (FTD) after a >= 5% correction from 63d high
    rally_day: int | None = None
    ftd_info: dict[str, Any] | None = None
    ftd_intact: bool | None = None
    if n >= 30:
        lb_start = max(0, n - 63)
        peak_i = lb_start + int(np.argmax(h[lb_start:n]))
        peak_val = float(h[peak_i])
        trough_i = peak_i + int(np.argmin(lo[peak_i:n]))
        trough_val = float(lo[trough_i])
        corr_depth = 1.0 - trough_val / peak_val if peak_val > 0 else 0.0
        if corr_depth >= 0.05 and n - 1 - trough_i <= 35:
            # Find Day 1 of rally attempt after trough (up close or strong upper-half reversal close >= 0.60 on trough day)
            trough_clv = float((c[trough_i] - lo[trough_i]) / max(h[trough_i] - lo[trough_i], 1e-8))
            day1_i = trough_i if trough_clv >= 0.60 else None
            for j in range(trough_i + 1, n):
                if lo[j] < trough_val:
                    trough_val = float(lo[j])
                    day1_i = None
                    ftd_info = None
                    continue
                if day1_i is None:
                    j_clv = float((c[j] - lo[j]) / max(h[j] - lo[j], 1e-8))
                    if c[j] > c[j - 1] or j_clv >= 0.55:
                        day1_i = j
            if day1_i is not None:
                rally_day = (n - 1) - day1_i + 1
                # Scan Day 4..10 (or Day 3 strong multi-day) for FTD
                for j in range(day1_i + 2, min(n, day1_i + 12)):
                    attempt_num = j - day1_i + 1
                    ret = float(c[j] / c[j - 1] - 1.0) if c[j - 1] > 0 else 0.0
                    vol_up = bool(v[j] > v[j - 1])
                    vol_ma50 = float(np.mean(v[max(0, j - 50) : j])) if j >= 20 else 0.0
                    vol_ratio = round(float(v[j] / vol_ma50), 2) if vol_ma50 > 0 else None
                    is_ftd = False
                    if attempt_num >= 4 and ret >= 0.0125 and vol_up:
                        is_ftd = True
                    elif attempt_num == 3 and j >= 2:
                        r1 = float(c[day1_i] / c[day1_i - 1] - 1.0) if day1_i > 0 else 0.0
                        r2 = float(c[day1_i + 1] / c[day1_i] - 1.0)
                        if r1 >= 0.015 and r2 >= 0.015 and ret >= 0.015 and vol_up:
                            is_ftd = True
                    if is_ftd:
                        ftd_info = {
                            "date": str(dates[j]),
                            "attemptDay": attempt_num,
                            "returnPct": round(ret, 4),
                            "volumeRatio50": vol_ratio,
                        }
                        break
                if ftd_info is not None:
                    ftd_intact = bool(float(np.min(lo[day1_i:n])) >= trough_val)

    return {
        "distributionDays25": raw_dist,
        "activeDistributionDays25": active_dist,
        "stallingDays25": stalling,
        "rallyAttemptDay": rally_day,
        "followThroughDay": ftd_info,
        "ftdIntact": ftd_intact,
    }


def benchmark_market_regime(frame: pd.DataFrame) -> str:
    if len(frame) < 200:
        return "unknown"
    close = frame["Close"]
    return "uptrend" if close.iloc[-1] > close.tail(50).mean() > close.tail(200).mean() else "mixed_or_weak"


def build_indices_snapshot(session_date: str) -> list[dict[str, Any]]:
    """Summarize major US benchmark ETFs (SPY, QQQ, IWM) from local storage up to session_date."""
    snapshots: list[dict[str, Any]] = []
    for symbol, label in (("SPY", "标普500"), ("QQQ", "纳指100"), ("IWM", "罗素2000")):
        try:
            frame = read_history(symbol, session_date)
        except ValueError:
            continue
        if frame.empty or latest_date(frame) != session_date:
            continue
        c = frame["Close"].to_numpy(dtype=float)
        latest_close = float(c[-1])
        daily_chg = float(c[-1] / c[-2] - 1) if len(c) >= 2 and c[-2] > 0 else None
        five_chg = float(c[-1] / c[-6] - 1) if len(c) >= 6 and c[-6] > 0 else None
        ret21 = float(c[-1] / c[-22] - 1) if len(c) >= 22 and c[-22] > 0 else None
        action = analyze_index_action(frame, 25)
        snapshots.append(
            {
                "symbol": symbol,
                "label": label,
                "latestClose": round(latest_close, 4),
                "dailyChangePct": None if daily_chg is None else round(daily_chg, 4),
                "fiveDayChangePct": None if five_chg is None else round(five_chg, 4),
                "return21Pct": None if ret21 is None else round(ret21, 4),
                "aboveMA20": bool(len(c) >= 20 and latest_close > c[-20:].mean()),
                "aboveMA50": bool(len(c) >= 50 and latest_close > c[-50:].mean()),
                "aboveMA200": bool(len(c) >= 200 and latest_close > c[-200:].mean()),
                "regime": benchmark_market_regime(frame),
                **action,
            }
        )
    return snapshots


def build_market_environment(
    market_summary: dict[str, Any],
    indices: list[dict[str, Any]],
    market_breadth: dict[str, Any] | None,
    watchlist_breadth: dict[str, Any],
    sector_leadership: dict[str, Any],
) -> dict[str, Any]:
    """Synthesize full-market trend, style, choppiness/traction, and buy/sell posture."""
    idx_map = {item["symbol"]: item for item in indices}
    spy = idx_map.get("SPY") or {}
    qqq = idx_map.get("QQQ") or {}
    iwm = idx_map.get("IWM") or {}

    spy_regime = spy.get("regime") or market_summary.get("regime") or "unknown"
    spy_dist = spy.get("activeDistributionDays25")
    if spy_dist is None:
        spy_dist = market_summary.get("distributionDays25")
    spy_stalling = spy.get("stallingDays25") or 0
    spy_above_ma50 = bool(spy.get("aboveMA50", spy_regime == "uptrend"))
    spy_above_ma200 = bool(spy.get("aboveMA200", spy_regime == "uptrend"))
    any_ftd_intact = any(item.get("followThroughDay") and item.get("ftdIntact") for item in indices)

    all_m = (market_breadth or {}).get("allMarket") or {}
    sp500_b = (market_breadth or {}).get("sp500") or {}
    traction = (market_breadth or {}).get("breakoutTraction") or {}
    all_ma50_pct = all_m.get("aboveMA50Pct")
    sp500_ma50_pct = sp500_b.get("aboveMA50Pct")
    ma50_delta = all_m.get("aboveMA50Delta5d")
    net_new_highs = all_m.get("netNewHighs")
    traction_regime = traction.get("regime", "insufficient_sample")
    hold_rate = traction.get("holdAboveBreakoutLowPct")
    fresh_breakouts = traction.get("freshBreakouts3d")

    # 1. Trend & Choppiness classification
    heavy_dist = (spy_dist is not None and spy_dist >= 5) or ((spy_dist or 0) + spy_stalling >= 6)
    weak_breadth = all_ma50_pct is not None and all_ma50_pct < 0.40
    choppy_breakouts = traction_regime == "failing_choppy"

    if spy_regime == "uptrend" and not heavy_dist and not weak_breadth and not choppy_breakouts:
        trend = "confirmed_uptrend"
        trend_cn = "明确上升趋势：指数位于均线多头排列上方，派发压力可控，突破与宽度配合良好。"
    elif spy_regime == "uptrend" and (choppy_breakouts or weak_breadth):
        trend = "choppy_range"
        trend_cn = (
            "震荡分化/绞肉市特征：虽然标普指数维持上升结构，但全市场宽度偏弱或近两周突破股留存率偏低，"
            "追高突破容易反复止损（《Momentum Masters》反复警示的 Whipsaw 环境）。"
        )
    elif spy_regime == "uptrend" and heavy_dist:
        trend = "uptrend_under_pressure"
        trend_cn = f"上升趋势承压：SPY 近 25 日有效派发日 {spy_dist} 天（滞涨 {spy_stalling} 天），机构高位派发迹象升温。"
    elif any_ftd_intact:
        trend = "rally_attempt_ftd"
        trend_cn = "调整后已出现大盘跟进日（FTD）且尚未跌破低点，处于新上升周期试探窗口。"
    elif not spy_above_ma50 and not spy_above_ma200:
        trend = "correction_downtrend"
        trend_cn = "空头/深度调整环境：主要指数失守 MA50 与 MA200，多数突破失败率高，应以防守和现金为主。"
    else:
        trend = "choppy_range"
        trend_cn = "震荡整理或弱势修复期：指数均线交织、趋势尚未明朗，保持耐心与轻仓。"

    # 2. Style classification (Mega-cap growth vs Small-cap risk-on vs Broad bull vs Rotational/Defensive)
    qqq_vs_spy = (
        round(qqq["return21Pct"] - spy["return21Pct"], 4)
        if qqq.get("return21Pct") is not None and spy.get("return21Pct") is not None
        else None
    )
    iwm_vs_spy = (
        round(iwm["return21Pct"] - spy["return21Pct"], 4)
        if iwm.get("return21Pct") is not None and spy.get("return21Pct") is not None
        else None
    )
    breadth_spread = (
        round(sp500_ma50_pct - all_ma50_pct, 4)
        if sp500_ma50_pct is not None and all_ma50_pct is not None
        else None
    )
    top_sectors = [f"{s['label']}({s['symbol']})" for s in sector_leadership.get("leaders", [])[:3]]

    if trend == "correction_downtrend":
        style = "defensive_risk_off"
        style_cn = "防御避险风格：资金撤离风险资产，优先现金观望，仅跟踪抗跌且逆势构筑基底的极少数领涨股。"
    elif choppy_breakouts:
        style = "rotational_choppy"
        style_cn = "轮动震荡风格：热点切换快、突破缺乏持续性，更适合高胜率强势股缩量回踩支撑（trend_pullback）而非追突破。"
    elif iwm_vs_spy is not None and iwm_vs_spy >= 0.02 and (all_ma50_pct is None or all_ma50_pct >= 0.55):
        style = "small_cap_risk_on"
        style_cn = "中小盘风险偏好扩散风格：罗素2000显著跑赢标普且市场宽度健康，成长股与次新股弹性大。"
    elif (qqq_vs_spy is not None and qqq_vs_spy >= 0.015) or (breadth_spread is not None and breadth_spread >= 0.12):
        style = "mega_cap_growth_led"
        style_cn = "大盘科技/权重领涨风格：纳指100或大盘股宽度明显强于全市场中小盘，选股应紧扣高 RS 领涨主线，避开弱势边缘股。"
    elif trend == "confirmed_uptrend" and (all_ma50_pct is None or all_ma50_pct >= 0.55):
        style = "broad_bull_breakout"
        style_cn = "广谱牛市突破风格：指数、宽度与全市场突破留存率共振，是执行 VCP/基底突破和加仓赢家的黄金环境。"
    else:
        style = "rotational_choppy"
        style_cn = "结构轮动风格：局部行业有赚钱效应但全市场一致性一般，需精挑领涨行业内的头部标的。"

    # 3. Buy & Sell environment guidance (pure price-volume tactics; Hermes combines with real market cap)
    if trend == "confirmed_uptrend" and traction_regime != "mixed":
        buy_env = "favorable_breakouts"
        buy_cn = "适合买入：突破环境顺畅（中小盘龙头优先看靠近新高的 VCP/基底突破与次新股首基底，大盘龙头优先看回踩支撑拐头或洗盘后早买点）。"
        sell_posture = "hold_leaders_normal_stops"
        sell_cn = "持仓管理：盈利领涨股正常持有（尊重 MA20/MA50 与网球反弹），仅对后期高潮放量滞涨/反转标的逢强减仓。"
        tactics = [
            "突破可买扫描：`setup_type='base'`（VCP/基底突破）与 `setup_type='ipo'`（次新股首基底），适合结合外部市值筛选中小市值高 RS 龙头。",
            "回调可买扫描：`setup_type='trend_pullback'`（Stage 2 缩量回踩 MA10/20/50 拐头），适合结合外部市值筛选大市值领涨股。",
            "早期基底（Stage 1-2）强启动适用 Early Stage Exception，盈利后可用卖出一半 + 保本止损（Free Roll）放大收益。",
        ]
    elif trend in {"confirmed_uptrend", "uptrend_under_pressure", "choppy_range"} and spy_above_ma50:
        buy_env = "selective_pullbacks"
        buy_cn = "精选买入（控仓）：市场承压或突破易反复，优先选择回调拐头买点（trend_pullback / pullback）与紧缩右侧早买点，追突破需严控仓位且不追高超过枢轴 3–5%。"
        sell_posture = "tighten_stops_trim_extended"
        sell_cn = "偏谨慎卖点管理：优先砍掉亏损和滞涨弱股，对大幅延伸或出现放量反转/滞涨的盈利股逢强分批止盈，收紧移动保护线。"
        tactics = [
            "回调优先：重点扫 `setup_type='trend_pullback'`（缩量回踩均线拐头）与 `setup_type='pullback'`（深调第一修复基底），尤其契合大市值龙头。",
            "突破精选试单：`setup_type='base'` 只做最紧缩、极致缩量日清晰的头部标的（Pilot Buy），盈利跟进后再加码。",
            "重点检查个股 exit_risk 中的低量突破高量反杀、Churning 与 Key Reversal 信号，严守结构止损。",
        ]
    elif trend == "rally_attempt_ftd":
        buy_env = "pilot_buys_only"
        buy_cn = "轻仓试探（Pilot Buys）：大盘刚现 FTD 信号，深调后第一修复基底（pullback）与率先 RS 新高的首批突破股可轻仓试探，等待第二波领涨扩散再加码。"
        sell_posture = "tighten_stops_trim_extended"
        sell_cn = "严守初始止损：FTD 仍有失败概率，若试探仓位未能迅速脱离成本区或大盘跌破反弹低点，果断收缩仓位。"
        tactics = [
            "深调修复回调：用 `setup_type='pullback'` 寻找深调后率先站稳 MA200 的第一修复基底（契合大市值领涨股反转）。",
            "首批领涨突破：用 `setup_type='base'` 跟踪 `rs_new_high_before_price=true` 的首批紧缩基底轻仓试探。",
        ]
    else:
        buy_env = "defensive_cash"
        buy_cn = "不适合大举买入：大盘处于弱势/调整阶段，以现金防守为主；仅提前跟踪深调企稳候选（pullback）及极少数逆势站上 MA50/200 的高 RS 标的。"
        sell_posture = "defensive_raise_cash"
        sell_cn = "防守减仓：遵循从弱到强次序清理亏损股与边缘盈利股，对破位 MA50 放量标的果断离场，保住本金等待下一轮周期。"
        tactics = [
            "管住手避免接飞刀，每天跟踪 `netNewHighs`、`aboveMA50Delta5d` 与大盘 FTD 出现时机。",
            "提前备选：用 `setup_type='pullback'` 跟踪深调修复候选，用 `setup_type='base'` 收集逆势抗跌领涨股。",
        ]

    if top_sectors:
        style_cn += f" 当前领涨主线：{', '.join(top_sectors)}。"

    return {
        "trend": trend,
        "trendSummaryCn": trend_cn,
        "style": style,
        "styleSummaryCn": style_cn,
        "buyEnvironment": buy_env,
        "buySummaryCn": buy_cn,
        "sellPosture": sell_posture,
        "sellSummaryCn": sell_cn,
        "suggestedTactics": tactics,
        "metrics": {
            "spyRegime": spy_regime,
            "spyActiveDistributionDays25": spy_dist,
            "spyStallingDays25": spy_stalling,
            "anyFtdIntact": any_ftd_intact,
            "qqqVsSpy21d": qqq_vs_spy,
            "iwmVsSpy21d": iwm_vs_spy,
            "sp500MinusAllMarketMA50": breadth_spread,
            "allMarketAboveMA50Pct": all_ma50_pct,
            "allMarketAboveMA50Delta5d": ma50_delta,
            "allMarketNetNewHighs": net_new_highs,
            "breakoutTractionRegime": traction_regime,
            "breakoutHoldRate": hold_rate,
            "freshBreakouts3d": fresh_breakouts,
            "watchlistAboveMA50Pct": watchlist_breadth.get("aboveMA50Pct"),
            "leadingSectors": top_sectors,
        },
    }


def build_sector_leadership(benchmark: pd.DataFrame, session_date: str) -> dict[str, Any]:
    """Rank locally cached sector/theme ETFs versus SPY up to session_date (zero network calls)."""
    if benchmark.empty:
        return {"available": 0, "leaders": [], "laggards": []}
    bench = benchmark[["Date", "Close"]].rename(columns={"Close": "BenchClose"})
    rows: list[dict[str, Any]] = []
    for symbol, (label, category) in SECTOR_THEME_ETFS.items():
        try:
            frame = read_history(symbol, session_date)
        except ValueError:
            continue
        if frame.empty or latest_date(frame) != session_date:
            continue
        aligned = frame[["Date", "Close"]].merge(bench, on="Date", how="inner")
        if len(aligned) < 64:
            continue
        tail = aligned.tail(64)
        s = tail["Close"].to_numpy(dtype=float)
        b = tail["BenchClose"].to_numpy(dtype=float)
        if not (s[0] > 0 and s[-22] > 0 and s[-1] > 0 and b[0] > 0 and b[-22] > 0 and b[-1] > 0):
            continue
        ret21 = float(s[-1] / s[-22] - 1)
        ret63 = float(s[-1] / s[0] - 1)
        rel21 = float((s[-1] / s[-22]) / (b[-1] / b[-22]) - 1)
        rel63 = float((s[-1] / s[0]) / (b[-1] / b[0]) - 1)
        rs = s / b
        daily_chg = float(s[-1] / s[-2] - 1) if s[-2] > 0 else None
        above_ma50 = bool(len(frame) >= 50 and frame["Close"].iloc[-1] > frame["Close"].tail(50).mean())
        rows.append(
            {
                "symbol": symbol,
                "label": label,
                "category": category,
                "latestClose": round(float(s[-1]), 4),
                "dailyChangePct": None if daily_chg is None else round(daily_chg, 4),
                "return21": round(ret21, 4),
                "return63": round(ret63, 4),
                "relReturn21": round(rel21, 4),
                "relReturn63": round(rel63, 4),
                "aboveMA50": above_ma50,
                "regime": benchmark_market_regime(frame),
                "rsNewHigh63": bool(rs[-1] >= rs.max()),
            }
        )
    rows.sort(key=lambda item: (-item["relReturn63"], -item["relReturn21"], item["symbol"]))
    return {
        "available": len(rows),
        "leaders": rows[:5],
        "laggards": list(reversed(rows[-3:])) if len(rows) > 5 else [],
    }


def get_daily_changes(
    session_date: str | None = None,
    symbols: list[str] | None = None,
    include_unchanged: bool = True,
    limit: int = 30,
    offset: int = 0,
) -> dict[str, Any]:
    """Compare cached bars on one SPY trading session with the preceding session."""
    session_date = valid_date(session_date)
    if not 1 <= limit <= 100 or not 0 <= offset <= 10000:
        raise ValueError("limit must be 1..100; offset must be 0..10000.")
    benchmark = read_history(DEFAULT_BENCHMARK)
    if benchmark.empty:
        raise ValueError("SPY has no local cache. A reference trading session cannot be determined.")
    latest_reference = latest_date(benchmark)
    session_date = session_date or latest_reference
    benchmark = benchmark.loc[benchmark["Date"] <= pd.Timestamp(session_date)].reset_index(drop=True)
    if latest_date(benchmark) != session_date:
        raise ValueError(
            f"No cached SPY bar for {session_date}; latest cached session is {latest_reference}. Use a cached trading date."
        )
    previous_session = latest_date(benchmark.iloc[:-1])
    notes = storage.load_symbol_notes() or {}
    watchlist = storage.load_watchlist_state()
    configured = (
        watchlist["watchlist"] if watchlist is not None else storage.load_configured_watchlist_symbols()
    )
    configured = list(dict.fromkeys(valid_symbol(symbol) for symbol in configured))
    requested = symbols or configured
    if len(requested) > 200:
        raise ValueError("Query at most 200 symbols per call.")
    universe = list(dict.fromkeys(valid_symbol(symbol) for symbol in requested))
    if any(symbol not in configured for symbol in universe):
        raise ValueError("symbols must be in the current watchlist; use get_symbol_report for other stocks.")
    latest_alerts = latest_alerts_by_symbol()
    items, errors, behind_reference, session_gaps = [], [], [], []
    available = 0
    ma50_known_count = 0
    above_ma50_count = 0
    template_pass_count = 0
    six_month_high_count = 0
    six_month_low_count = 0
    for symbol in universe:
        try:
            frame = benchmark if symbol == DEFAULT_BENCHMARK else read_history(symbol, session_date)
            if frame.empty:
                errors.append(
                    {
                        "symbol": symbol,
                        "error": "no_cached_history_on_or_before_session",
                        "latestAlerts": latest_alerts.get(symbol, []),
                    }
                )
                continue
            if latest_date(frame) != session_date:
                behind_reference.append(
                    {
                        "symbol": symbol,
                        "latest_session": latest_date(frame),
                        "latestAlerts": latest_alerts.get(symbol, []),
                    }
                )
                continue
            current = compact_summary(symbol, frame, benchmark)
            previous_frame = frame.iloc[:-1]
            previous = (
                compact_summary(symbol, previous_frame, benchmark) if not previous_frame.empty else None
            )
            if latest_date(previous_frame) != previous_session:
                session_gaps.append(
                    {"symbol": symbol, "previous_available_session": latest_date(previous_frame)}
                )
            events = session_changes(current, previous)
            available += 1
            if current["latestClose"] is not None and current["latestMA50"] is not None:
                ma50_known_count += 1
                if current["latestClose"] > current["latestMA50"]:
                    above_ma50_count += 1
            if current["trendTotal"] > 0 and current["trendPassCount"] == current["trendTotal"]:
                template_pass_count += 1
            if current["isSixMonthHigh"]:
                six_month_high_count += 1
            if current["isSixMonthLow"]:
                six_month_low_count += 1
            if events or include_unchanged:
                current.pop("checks")
                items.append(
                    {
                        **current,
                        "isHolding": bool(notes.get(symbol, {}).get("isHolding")),
                        "previousSession": latest_date(previous_frame),
                        "priceMode": market.get_history_price_mode(frame),
                        "changes": events,
                        "latestAlerts": latest_alerts.get(symbol, []),
                    }
                )
        except (ValueError, KeyError, TypeError) as exc:
            errors.append(
                {"symbol": symbol, "error": str(exc), "latestAlerts": latest_alerts.get(symbol, [])}
            )
    items.sort(
        key=lambda item: (
            not item["isHolding"],
            -len(item["changes"]),
            -abs(item["dailyChangePct"] or 0),
            item["symbol"],
        )
    )
    fingerprint = hashlib.sha256(
        json.dumps(
            [session_date, universe, items, errors, behind_reference, session_gaps],
            sort_keys=True,
            ensure_ascii=False,
            allow_nan=False,
        ).encode()
    ).hexdigest()[:20]
    market_summary = compact_summary(DEFAULT_BENCHMARK, benchmark, benchmark)
    market_summary.pop("checks")
    market_summary["regime"] = benchmark_market_regime(benchmark)
    market_summary.update(analyze_index_action(benchmark, 25))
    breadth = {
        "available": available,
        "aboveMA50Count": above_ma50_count,
        "aboveMA50Pct": round(above_ma50_count / ma50_known_count, 4) if ma50_known_count else None,
        "trendTemplateCount": template_pass_count,
        "trendTemplatePct": round(template_pass_count / available, 4) if available else None,
        "sixMonthHighCount": six_month_high_count,
        "sixMonthLowCount": six_month_low_count,
    }
    indices_snapshot = build_indices_snapshot(session_date)
    market_breadth_snapshot = market_universe.get_cached_market_breadth(session_date)
    sector_leadership_snapshot = build_sector_leadership(benchmark, session_date)
    market_environment = build_market_environment(
        market_summary,
        indices_snapshot,
        market_breadth_snapshot,
        breadth,
        sector_leadership_snapshot,
    )
    return {
        **metadata(),
        "as_of_session": session_date,
        "previous_session": previous_session,
        "latest_reference_session": latest_reference,
        "snapshot_id": fingerprint,
        "market": market_summary,
        "indices": indices_snapshot,
        "breadth": breadth,
        "marketBreadth": market_breadth_snapshot,
        "sectorLeadership": sector_leadership_snapshot,
        "marketEnvironment": market_environment,
        "coverage": {
            "requested": len(universe),
            "available": available,
            "behind_reference": behind_reference,
            "session_gaps": session_gaps,
            "errors": errors,
        },
        "universe": universe,
        "total_items": len(items),
        "items": items[offset : offset + limit],
        "next_offset": offset + limit if offset + limit < len(items) else None,
        "comparison": "Changes are recalculated from cached daily bars, not alert creation timestamps. Historical queries use today's watchlist and manually maintained holding flags.",
        "alerts_note": "latestAlerts contains all messages at each symbol's latest saved alert timestamp (or []). These are current saved alerts, even for historical queries; createdAt is not a trading-session date.",
    }


def get_symbol_analysis(symbol: str, as_of: str | None = None) -> dict[str, Any]:
    symbol, as_of = valid_symbol(symbol), valid_date(as_of)
    frame = read_history(symbol, as_of)
    if frame.empty:
        raise ValueError(
            f"No local history for {symbol} on or before the requested date. Use refresh=true to fetch missing data."
        )
    session = latest_date(frame)
    benchmark = read_history(DEFAULT_BENCHMARK, session)
    rs_rating = market_universe.lookup_symbol_rs_rating(symbol, session)
    data = analyze_frames(symbol, frame, benchmark, market_rs_rating=rs_rating)
    # The report adds paginated OHLCV separately; retain all indicator windows
    # but omit duplicate chart payloads from the analysis section.
    for key in (
        "history",
        "benchmarkHistory",
        "trendSparklineValues",
        "sourceNotes",
    ):
        data.pop(key, None)
    notes = storage.load_symbol_notes() or {}
    return {
        **metadata(),
        "as_of_session": session,
        "requested_as_of": as_of,
        "benchmark_session": latest_date(benchmark),
        "price_mode": market.get_history_price_mode(frame),
        "analysis": data,
        "note": notes.get(symbol),
        "holding_source": "Current manually maintained notes; not a live brokerage position or a historical position snapshot.",
    }


def get_symbol_report(
    symbol: str,
    refresh: bool = False,
    as_of: str | None = None,
    history_limit: int = 60,
    before: str | None = None,
) -> dict[str, Any]:
    """Full technical evidence with opt-in refresh and paginated daily history."""
    symbol, as_of, before = valid_symbol(symbol), valid_date(as_of), valid_date(before)
    if not 1 <= history_limit <= 500:
        raise ValueError("history_limit must be 1..500.")
    cache_status = "cached"
    if refresh:
        cached_frame = market.load_history_cache(symbol, DEFAULT_HISTORY_PERIOD)
        cache_status = "fetched" if cached_frame.empty else "refreshed"
        market.load_history(
            symbol,
            DEFAULT_HISTORY_PERIOD,
            force_refresh=True,
            allow_network=True,
            tiingo_api_key=market.get_tiingo_api_key(),
            require_refresh_success=True,
            respect_refresh_cooldown=False,
        )
        market.clear_symbol_memory_cache(symbol)
    analysis_payload = get_symbol_analysis(symbol, as_of)
    history_payload = get_price_history(
        symbol,
        end_date=analysis_payload["as_of_session"],
        before=before,
        limit=history_limit,
    )
    return {
        **analysis_payload,
        "read_only": not refresh,
        "refresh_status": "succeeded" if refresh else "not_requested",
        "latestAlerts": latest_alerts_by_symbol().get(symbol, []),
        "alerts_note": "Current saved alerts, not restricted by as_of or regenerated by refresh.",
        "cache": {
            "status": cache_status,
            "fetch_policy": "Only refresh=true requests and saves this symbol's daily data, bypassing cooldown. SPY uses its existing cache; watchlist, notes and alerts are not changed. Daily data is not a live quote.",
        },
        "history": {
            "rows": history_payload["rows"],
            "order": history_payload["order"],
            "cached_range": history_payload["cached_range"],
            "has_more": history_payload["has_more"],
            "next_before": history_payload["next_before"],
            "range_note": history_payload["range_note"],
        },
    }


def get_realtime_quote(symbol: str) -> dict[str, Any]:
    """Return a consolidated reference quote with automatic IEX fallback."""
    symbol = valid_symbol(symbol)
    quote = market.load_realtime_quote(symbol, market.get_tiingo_api_key())

    def number(name: str) -> float | None:
        value = quote.get(name)
        if value is None:
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    tiingo_last = number("tngoLast")
    price_field = "tngoLast" if tiingo_last is not None else "last"
    price = tiingo_last if tiingo_last is not None else number("last")
    previous_close = number("prevClose")
    change = price - previous_close if price is not None and previous_close is not None else None
    change_pct = (
        price / previous_close - 1
        if price is not None and previous_close not in (None, 0)
        else None
    )
    timestamp = str(quote.get("timestamp") or "") or None
    quote_timestamp = str(quote.get("quoteTimestamp") or "") or None
    last_sale_timestamp = str(quote.get("lastSaleTimestamp") or "") or None
    age_basis_timestamp = timestamp or quote_timestamp or last_sale_timestamp
    age_seconds = None
    if age_basis_timestamp:
        try:
            parsed = datetime.fromisoformat(age_basis_timestamp.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            age_seconds = round((datetime.now(timezone.utc) - parsed).total_seconds(), 1)
        except ValueError:
            pass

    feed = str(quote.get("_feed") or "iex")
    consolidated = feed == "consolidated"

    # Intraday volume extrapolation (Momentum Masters S4-13: Minervini / Zanger ZVR / Ritchie II)
    intraday_context: dict[str, Any] = {
        "session_elapsed_pct": None,
        "avg_volume_50d": None,
        "projected_eod_volume": None,
        "projected_volume_ratio_ma50": None,
        "note": "Extrapolates provider-session volume linearly over US regular hours (09:30-16:00 ET); feed volume may differ from official consolidated tape.",
    }
    vol_val = number("volume")
    if age_basis_timestamp and vol_val is not None and vol_val > 0:
        try:
            from zoneinfo import ZoneInfo

            parsed_ts = datetime.fromisoformat(age_basis_timestamp.replace("Z", "+00:00"))
            if parsed_ts.tzinfo is None:
                parsed_ts = parsed_ts.replace(tzinfo=timezone.utc)
            et_ts = parsed_ts.astimezone(ZoneInfo("America/New_York"))
            minutes_since_open = (et_ts.hour * 60 + et_ts.minute) - (9 * 60 + 30)
            if 5 <= minutes_since_open <= 390:
                elapsed_pct = min(1.0, max(5.0 / 390.0, minutes_since_open / 390.0))
                intraday_context["session_elapsed_pct"] = round(elapsed_pct, 4)
                projected_vol = float(vol_val / elapsed_pct)
                intraday_context["projected_eod_volume"] = round(projected_vol, 0)
            elif minutes_since_open > 390:
                intraday_context["session_elapsed_pct"] = 1.0
                intraday_context["projected_eod_volume"] = round(float(vol_val), 0)
        except Exception:
            pass
    try:
        hist = read_history(symbol)
        if len(hist) >= 50:
            avg50 = float(hist["Volume"].tail(50).mean())
            if avg50 > 0:
                intraday_context["avg_volume_50d"] = round(avg50, 0)
                if intraday_context["projected_eod_volume"] is not None:
                    intraday_context["projected_volume_ratio_ma50"] = round(
                        float(intraday_context["projected_eod_volume"]) / avg50, 2
                    )
    except Exception:
        pass

    return {
        "schema_version": 1,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source": "Tiingo Consolidated Equity Beta" if consolidated else "Tiingo IEX",
        "feed": feed,
        "read_only": True,
        "symbol": symbol,
        "price": price,
        "price_field": price_field,
        "price_type": "derived_consolidated_reference" if consolidated else "iex_reference_or_last",
        "previous_close": previous_close,
        "change": None if change is None else round(change, 6),
        "change_pct": None if change_pct is None else round(change_pct, 6),
        "open": number("open"),
        "high": number("high"),
        "low": number("low"),
        "mid": number("mid") if not consolidated else None,
        "volume": vol_val,
        "volume_scope": (
            "consolidated_current_provider_session; not guaranteed full-day volume"
            if consolidated
            else "IEX intraday; may become official all-market volume after close"
        ),
        "intraday_context": intraday_context,
        "bid_price": number("bidPrice") if not consolidated else None,
        "bid_size": number("bidSize") if not consolidated else None,
        "ask_price": number("askPrice") if not consolidated else None,
        "ask_size": number("askSize") if not consolidated else None,
        "lq_reference_price": number("lqRefPrice") if consolidated else None,
        "lq_spread": number("lqSpread") if consolidated else None,
        "lq_bid_price": number("lqBidPrice") if consolidated else None,
        "lq_bid_size": number("lqBidSize") if consolidated else None,
        "lq_ask_price": number("lqAskPrice") if consolidated else None,
        "lq_ask_size": number("lqAskSize") if consolidated else None,
        "timestamp": timestamp,
        "quote_timestamp": quote_timestamp,
        "last_sale_timestamp": last_sale_timestamp,
        "age_basis_timestamp": age_basis_timestamp,
        "age_seconds": age_seconds,
        "venue": "consolidated US equity sources" if consolidated else "IEX",
        "fallback_used": not consolidated,
        "limitations": (
            [
                "Tiingo Consolidated Equity is a beta product.",
                "tngoLast is a derived consolidated reference price, not necessarily the last trade.",
                "lq* fields are derived liquidity estimates, not actual NBBO quotes.",
                "Volume can reflect the current provider session and is not guaranteed to be official full-day volume.",
                "Use cached daily closes for reports and historical conclusions; use this quote for immediate questions only.",
            ]
            if consolidated
            else [
                "The consolidated beta feed was unavailable, so this response fell back to IEX.",
                "IEX is a single US exchange, not consolidated whole-market tape.",
                "IEX volume is not total US-market volume during the session.",
                "Small-cap, pre-market and after-hours prices may differ from other venues.",
                "Use cached daily closes for reports and historical conclusions; use this quote for immediate questions only.",
            ]
        ),
    }


def get_price_history(
    symbol: str,
    start_date: str | None = None,
    end_date: str | None = None,
    before: str | None = None,
    limit: int = 60,
) -> dict[str, Any]:
    symbol = valid_symbol(symbol)
    start_date, end_date, before = valid_date(start_date), valid_date(end_date), valid_date(before)
    if not 1 <= limit <= 500:
        raise ValueError("limit must be 1..500.")
    if start_date and end_date and start_date > end_date:
        raise ValueError("start_date must be on or before end_date.")
    frame = read_history(symbol)
    if frame.empty:
        raise ValueError(
            f"{symbol} has no local history. Use get_symbol_report with refresh=true to fetch it."
        )
    cached_start, cached_end = frame["Date"].iloc[0].strftime("%Y-%m-%d"), latest_date(frame)
    mode = market.get_history_price_mode(frame)
    history = add_indicators(frame)
    if start_date:
        history = history.loc[history["Date"] >= pd.Timestamp(start_date)]
    if end_date:
        history = history.loc[history["Date"] <= pd.Timestamp(end_date)]
    if before:
        history = history.loc[history["Date"] < pd.Timestamp(before)]
    rows = serialize_history(history.tail(limit))
    return {
        **metadata(),
        "symbol": symbol,
        "price_mode": mode,
        "cached_range": {"start": cached_start, "end": cached_end},
        "as_of_session": cached_end,
        "rows": rows,
        "order": "oldest_to_newest",
        "has_more": len(history) > limit,
        "next_before": rows[0]["Date"] if len(history) > limit else None,
        "range_note": "start_date/end_date are inclusive; before is exclusive. Pagination returns the newest matching page first. No data beyond the local cache is fetched.",
    }
