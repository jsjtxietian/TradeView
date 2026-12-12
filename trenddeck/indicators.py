from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict, dataclass
from typing import Any

import numpy as np
import pandas as pd

from trenddeck.config import (
    DEFAULT_BENCHMARK,
    RELATIVE_MARKET_SCORE_THRESHOLD,
)
from trenddeck.utils import (
    fmt_pct,
    fmt_price,
    fmt_short_date,
    fmt_signed_pct,
    fmt_volume,
    require_values,
)


@dataclass
class CheckResult:
    name: str
    passed: bool | None
    detail: str


@dataclass(frozen=True)
class CheckSpec:
    key: str
    name: str
    evaluator: Callable[[AnalysisContext], tuple[bool | None, str]]


@dataclass
class AnalysisContext:
    stock: pd.DataFrame
    benchmark: pd.DataFrame
    latest: pd.Series
    rs_score: float | None
    rs_detail: str
    market_rs_rating: int | None = None


def add_indicators(frame: pd.DataFrame) -> pd.DataFrame:
    enriched = frame.copy()
    for window in (10, 20, 50, 150, 200):
        enriched[f"MA{window}"] = enriched["Close"].rolling(window).mean()
    enriched["PctFrom52WLow"] = enriched["Close"] / enriched["Low"].rolling(252).min() - 1
    enriched["PctFrom52WHigh"] = 1 - enriched["Close"] / enriched["High"].rolling(252).max()
    return enriched


def compute_rs_proxy(stock: pd.DataFrame, benchmark: pd.DataFrame) -> tuple[float | None, str]:
    horizons = [63, 126, 189, 252]
    merged = pd.merge(
        stock[["Date", "Close"]],
        benchmark[["Date", "Close"]],
        on="Date",
        how="inner",
        suffixes=("_stock", "_bench"),
    )
    if len(merged) < max(horizons) + 1:
        return None, "历史数据不足，无法计算相对 SPY 表现分"

    merged = merged.sort_values("Date").reset_index(drop=True)
    weights = [0.4, 0.2, 0.2, 0.2]
    excess_returns = []
    for days, weight in zip(horizons, weights):
        stock_return = merged["Close_stock"].iloc[-1] / merged["Close_stock"].iloc[-days - 1] - 1
        bench_return = merged["Close_bench"].iloc[-1] / merged["Close_bench"].iloc[-days - 1] - 1
        excess_returns.append((stock_return - bench_return) * weight)

    weighted_excess = float(sum(excess_returns))
    score = float(np.clip(50 + weighted_excess * 100, 1, 99))
    return score, f"相对 {DEFAULT_BENCHMARK} 表现分: {score:.1f}"


def evaluate_price_above_long_mas(context: AnalysisContext) -> tuple[bool | None, str]:
    latest = context.latest
    if not require_values(latest["Close"], latest["MA150"], latest["MA200"]):
        return None, "MA150 或 MA200 数据不足"
    passed = bool(latest["Close"] > latest["MA150"] and latest["Close"] > latest["MA200"])
    return passed, f"现价 {fmt_price(latest['Close'])} / MA150 {fmt_price(latest['MA150'])} / MA200 {fmt_price(latest['MA200'])}"


def evaluate_ma150_above_ma200(context: AnalysisContext) -> tuple[bool | None, str]:
    latest = context.latest
    if not require_values(latest["MA150"], latest["MA200"]):
        return None, "MA150 或 MA200 数据不足"
    passed = bool(latest["MA150"] > latest["MA200"])
    return passed, f"MA150 {fmt_price(latest['MA150'])} / MA200 {fmt_price(latest['MA200'])}"


def evaluate_ma200_uptrend(context: AnalysisContext) -> tuple[bool | None, str]:
    if len(context.stock) < 222:
        return None, "200 日均线历史不足，至少需要约 222 个交易日"
    latest = context.latest
    ma200_week_ago = context.stock["MA200"].iloc[-6]
    ma200_month_ago = context.stock["MA200"].iloc[-22]
    if not require_values(latest["MA200"], ma200_week_ago, ma200_month_ago):
        return None, "MA200 数据不足"
    passed = bool(latest["MA200"] > ma200_week_ago and ma200_week_ago > ma200_month_ago)
    return (
        passed,
        f"当前 MA200 {fmt_price(latest['MA200'])} / 1 周前 {fmt_price(ma200_week_ago)} / 约 1 个月前 {fmt_price(ma200_month_ago)}",
    )


def evaluate_ma50_above_long_mas(context: AnalysisContext) -> tuple[bool | None, str]:
    latest = context.latest
    if not require_values(latest["MA50"], latest["MA150"], latest["MA200"]):
        return None, "MA50、MA150 或 MA200 数据不足"
    passed = bool(latest["MA50"] > latest["MA150"] and latest["MA50"] > latest["MA200"])
    return passed, f"MA50 {fmt_price(latest['MA50'])} / MA150 {fmt_price(latest['MA150'])} / MA200 {fmt_price(latest['MA200'])}"


def evaluate_price_above_ma50(context: AnalysisContext) -> tuple[bool | None, str]:
    latest = context.latest
    if not require_values(latest["Close"], latest["MA50"]):
        return None, "MA50 数据不足"
    passed = bool(latest["Close"] > latest["MA50"])
    return passed, f"现价 {fmt_price(latest['Close'])} / MA50 {fmt_price(latest['MA50'])}"


def evaluate_above_52w_low(context: AnalysisContext) -> tuple[bool | None, str]:
    if len(context.stock) < 252:
        return None, "52 周低点所需历史不足"
    latest = context.latest
    low_52w = context.stock["Low"].tail(252).min()
    if not require_values(latest["Close"], low_52w):
        return None, "52 周低点数据不足"
    passed = bool(latest["Close"] >= low_52w * 1.3)
    return passed, f"现价 {fmt_price(latest['Close'])} / 52 周低点 {fmt_price(low_52w)}"


def evaluate_near_52w_high(context: AnalysisContext) -> tuple[bool | None, str]:
    if len(context.stock) < 252:
        return None, "52 周高点所需历史不足"
    latest = context.latest
    high_52w = context.stock["High"].tail(252).max()
    if not require_values(latest["Close"], high_52w):
        return None, "52 周高点数据不足"
    passed = bool(latest["Close"] >= high_52w * 0.75)
    return passed, f"现价 {fmt_price(latest['Close'])} / 52 周高点 {fmt_price(high_52w)}"


def evaluate_rs_proxy_threshold(context: AnalysisContext) -> tuple[bool | None, str]:
    if context.market_rs_rating is not None:
        return (
            bool(context.market_rs_rating >= 70),
            f"全美股横截面 RS Rating: {context.market_rs_rating}/99（门槛 70）",
        )
    if context.rs_score is None:
        return None, context.rs_detail
    return bool(context.rs_score >= RELATIVE_MARKET_SCORE_THRESHOLD), context.rs_detail


def evaluate_market_pullback_resilience(context: AnalysisContext) -> tuple[bool | None, str]:
    benchmark_tail = context.benchmark.tail(63).reset_index(drop=True)
    if len(benchmark_tail) < 30:
        return None, f"{DEFAULT_BENCHMARK} 历史不足，无法识别近期回调波段"

    rolling_peak = benchmark_tail["Close"].cummax()
    drawdowns = 1 - benchmark_tail["Close"] / rolling_peak
    if drawdowns.isna().all():
        return None, f"{DEFAULT_BENCHMARK} 回调段数据不足"

    trough_idx = int(drawdowns.idxmax())
    benchmark_drawdown = float(drawdowns.iloc[trough_idx])
    if benchmark_drawdown < 0.08:
        return None, f"近 3 个月 {DEFAULT_BENCHMARK} 最大回撤 {fmt_pct(benchmark_drawdown)}，回调不够明确"

    peak_idx = int(benchmark_tail["Close"].iloc[: trough_idx + 1].idxmax())
    bench_peak = benchmark_tail["Close"].iloc[peak_idx]
    bench_low = benchmark_tail["Close"].iloc[trough_idx]
    peak_date = benchmark_tail["Date"].iloc[peak_idx]
    trough_date = benchmark_tail["Date"].iloc[trough_idx]

    if not require_values(bench_peak, bench_low) or bench_peak == 0:
        return None, f"{DEFAULT_BENCHMARK} 回调段数据不足"

    stock_segment = context.stock[
        (context.stock["Date"] >= peak_date) & (context.stock["Date"] <= trough_date)
    ].copy().reset_index(drop=True)
    if len(stock_segment) < 5:
        return None, "个股与基准对齐后的样本不足"

    stock_rolling_peak = stock_segment["Close"].cummax()
    stock_drawdowns = 1 - stock_segment["Close"] / stock_rolling_peak
    if stock_drawdowns.isna().all():
        return None, "个股回调段数据不足"

    stock_trough_idx = int(stock_drawdowns.idxmax())
    stock_peak_idx = int(stock_segment["Close"].iloc[: stock_trough_idx + 1].idxmax())
    stock_peak = stock_segment["Close"].iloc[stock_peak_idx]
    stock_low = stock_segment["Close"].iloc[stock_trough_idx]
    if not require_values(stock_peak, stock_low) or stock_peak == 0:
        return None, "个股回调段数据不足"
    stock_drawdown = 1 - stock_low / stock_peak

    higher_low = False
    if len(context.stock) >= 30 and len(context.benchmark) >= 30:
        stock_recent_low = context.stock["Low"].tail(15).min()
        stock_prior_low = context.stock["Low"].tail(30).head(15).min()
        bench_recent_low = context.benchmark["Low"].tail(15).min()
        bench_prior_low = context.benchmark["Low"].tail(30).head(15).min()
        higher_low = bool(
            require_values(stock_recent_low, stock_prior_low, bench_recent_low, bench_prior_low)
            and stock_recent_low > stock_prior_low
            and bench_recent_low <= bench_prior_low
        )

    outperformed = stock_drawdown <= benchmark_drawdown * 0.75
    passed = bool(outperformed or higher_low)
    detail = (
        f"近 3 个月 {DEFAULT_BENCHMARK} 最大回撤 {fmt_pct(benchmark_drawdown)}"
        f"（{peak_date.strftime('%Y-%m-%d')} -> {trough_date.strftime('%Y-%m-%d')}）"
        f"\n个股同期最大回撤 {fmt_pct(stock_drawdown)}"
    )
    if higher_low:
        detail += "，个股近期低点高于上一轮低点"
    elif outperformed:
        detail += "，个股明显更抗跌"
    else:
        detail += "，暂未显示明显抗跌优势"
    return passed, detail


BUY_LOOKBACK_WINDOWS = {
    21: "近 1 个月",
    63: "近 3 个月",
    126: "近 6 个月",
}


def calculate_max_drawdown(frame: pd.DataFrame) -> dict[str, Any] | None:
    clean = frame[["Date", "Close"]].dropna().sort_values("Date").reset_index(drop=True)
    if len(clean) < 2:
        return None
    rolling_peak = clean["Close"].cummax()
    drawdowns = 1 - clean["Close"] / rolling_peak
    if drawdowns.isna().all():
        return None
    trough_idx = int(drawdowns.idxmax())
    prefix = clean["Close"].iloc[: trough_idx + 1]
    peak_idx = int(prefix[prefix == prefix.max()].index[-1])
    return {
        "drawdown": float(drawdowns.iloc[trough_idx]),
        "peak_date": clean["Date"].iloc[peak_idx],
        "trough_date": clean["Date"].iloc[trough_idx],
    }


def get_aligned_lookback_frames(
    context: AnalysisContext,
    lookback_days: int,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    common_dates = pd.merge(
        context.stock[["Date"]],
        context.benchmark[["Date"]],
        on="Date",
        how="inner",
    ).tail(lookback_days)["Date"]
    if common_dates.empty:
        return pd.DataFrame(), pd.DataFrame()
    dates = set(common_dates.tolist())
    stock = context.stock[context.stock["Date"].isin(dates)].sort_values("Date").reset_index(drop=True)
    benchmark = context.benchmark[context.benchmark["Date"].isin(dates)].sort_values("Date").reset_index(drop=True)
    return stock, benchmark


def evaluate_relative_max_drawdown(
    context: AnalysisContext,
    lookback_days: int,
) -> tuple[bool | None, str]:
    stock, benchmark = get_aligned_lookback_frames(context, lookback_days)
    window_label = BUY_LOOKBACK_WINDOWS[lookback_days]
    if len(stock) < min(lookback_days, 15) or len(benchmark) < min(lookback_days, 15):
        return None, f"{window_label}个股或 {DEFAULT_BENCHMARK} 数据不足"
    benchmark_result = calculate_max_drawdown(benchmark)
    if not benchmark_result:
        return None, f"{window_label}最大回撤数据不足"
    benchmark_drawdown = benchmark_result["drawdown"]
    if benchmark_drawdown < 0.03:
        return None, (
            f"{window_label} {DEFAULT_BENCHMARK} 最大回撤仅 {fmt_pct(benchmark_drawdown)}，"
            "回调幅度偏小，暂不作 2.5 倍回撤比较"
        )
    peak_date = benchmark_result["peak_date"]
    trough_date = benchmark_result["trough_date"]
    stock_episode = stock[(stock["Date"] >= peak_date) & (stock["Date"] <= trough_date)].copy()
    stock_result = calculate_max_drawdown(stock_episode)
    if not stock_result:
        return None, f"{window_label}大盘回调区间个股样本不足"
    stock_drawdown = stock_result["drawdown"]
    limit = benchmark_drawdown * 2.5
    passed = bool(stock_drawdown <= limit)
    detail = (
        f"{DEFAULT_BENCHMARK} {fmt_pct(benchmark_drawdown)} · "
        f"个股同期 {fmt_pct(stock_drawdown)} · 阈值 {fmt_pct(limit)}"
        f"\n{DEFAULT_BENCHMARK} {fmt_short_date(peak_date)}至"
        f"{fmt_short_date(trough_date)} · "
        f"个股 {fmt_short_date(stock_result['peak_date'])}至"
        f"{fmt_short_date(stock_result['trough_date'])}"
    )
    return passed, detail


def evaluate_absolute_max_drawdown(
    context: AnalysisContext,
    lookback_days: int,
) -> tuple[bool | None, str]:
    stock = context.stock.tail(lookback_days)
    window_label = BUY_LOOKBACK_WINDOWS[lookback_days]
    result = calculate_max_drawdown(stock)
    if not result:
        return None, f"{window_label}最大回撤数据不足"
    drawdown = result["drawdown"]
    return (
        bool(drawdown < 0.35),
        f"个股 {fmt_pct(drawdown)} · 上限 35%"
        f"\n{fmt_short_date(result['peak_date'])}至{fmt_short_date(result['trough_date'])}",
    )


def evaluate_leaders_bottom_first(
    context: AnalysisContext,
    lookback_days: int,
) -> tuple[bool | None, str]:
    stock, benchmark = get_aligned_lookback_frames(context, lookback_days)
    window_label = BUY_LOOKBACK_WINDOWS[lookback_days]
    benchmark_result = calculate_max_drawdown(benchmark)
    if not benchmark_result:
        return None, f"{window_label} {DEFAULT_BENCHMARK} 回撤数据不足"
    if benchmark_result["drawdown"] < 0.05:
        return None, (
            f"{window_label} {DEFAULT_BENCHMARK} 最大回撤仅 "
            f"{fmt_pct(benchmark_result['drawdown'])}，尚未形成明确调整"
        )

    peak_date = benchmark_result["peak_date"]
    trough_date = benchmark_result["trough_date"]
    correction = stock[(stock["Date"] >= peak_date) & (stock["Date"] <= trough_date)].copy()
    if len(correction) < 5 or correction["Low"].dropna().empty:
        return None, "个股与大盘调整区间对齐后的低点样本不足"

    stock_low_idx = correction["Low"].idxmin()
    stock_low_date = correction.loc[stock_low_idx, "Date"]
    stock_low = correction.loc[stock_low_idx, "Low"]
    later_lows = correction[correction["Date"] > stock_low_date]["Low"].dropna()
    bottomed_earlier = bool(stock_low_date < trough_date)
    held_higher_low = bool(
        bottomed_earlier
        and not later_lows.empty
        and later_lows.min() > stock_low
    )
    passed = bool(bottomed_earlier and held_higher_low)
    detail = (
        f"{DEFAULT_BENCHMARK} 低点 {fmt_short_date(trough_date)} · "
        f"个股低点 {fmt_short_date(stock_low_date)}"
    )
    if passed:
        detail += "\n个股见低后未再创新低"
    elif bottomed_earlier:
        detail += "\n较早见低，但随后再次触及或跌破"
    else:
        detail += "\n个股未早于大盘见低"
    return passed, detail


def evaluate_current_volume_below_ma50(context: AnalysisContext) -> tuple[bool | None, str]:
    if len(context.stock) < 50:
        return None, "50 日成交量历史不足"
    volume_ma50 = context.stock["Volume"].rolling(50).mean().iloc[-1]
    current_volume = context.latest["Volume"]
    if not require_values(volume_ma50, current_volume) or volume_ma50 == 0:
        return None, "近期成交量数据不足"
    ratio = float(current_volume / volume_ma50)
    return (
        bool(current_volume < volume_ma50),
        f"当前 {fmt_volume(current_volume)} · MA50 "
        f"{fmt_volume(volume_ma50)} · {ratio:.2f}x",
    )


def evaluate_latest_range_below_ma50(context: AnalysisContext) -> tuple[bool | None, str]:
    if len(context.stock) < 51:
        return None, "最新交易日振幅对比至少需要 51 个交易日数据"
    frame = context.stock.copy()
    frame["RangePct"] = (frame["High"] - frame["Low"]) / frame["Close"]
    latest_range = frame["RangePct"].iloc[-1]
    range_ma50 = frame["RangePct"].shift(1).rolling(50).mean().iloc[-1]
    if not require_values(latest_range, range_ma50) or range_ma50 == 0:
        return None, "最新交易日振幅数据不足"
    return (
        bool(latest_range < range_ma50),
        f"最新交易日振幅 {fmt_pct(latest_range)} / 前 50 日均振幅 {fmt_pct(range_ma50)}",
    )


def evaluate_price_not_extended_from_ma20(context: AnalysisContext) -> tuple[bool | None, str]:
    latest = context.latest
    if not require_values(latest["Close"], latest["MA20"]) or latest["MA20"] == 0:
        return None, "MA20 数据不足"
    extension = float(latest["Close"] / latest["MA20"] - 1)
    passed = bool(-0.02 <= extension <= 0.10)
    return (
        passed,
        f"现价 {fmt_price(latest['Close'])} / MA20 {fmt_price(latest['MA20'])} · 偏离 {fmt_signed_pct(extension)} / 合理区间 -2% 至 +10%",
    )


def evaluate_recent_volatility_contraction(context: AnalysisContext) -> tuple[bool | None, str]:
    if len(context.stock) < 15:
        return None, "近期波动区间至少需要 15 个交易日数据"
    tail = context.stock.tail(15).copy()
    tail["DailyRangePct"] = (tail["High"] - tail["Low"]) / tail["Close"]
    prior_average = tail.head(5)["DailyRangePct"].replace([np.inf, -np.inf], np.nan).mean()
    recent_average = tail.tail(10)["DailyRangePct"].replace([np.inf, -np.inf], np.nan).mean()
    recent_high_close = tail.tail(10)["Close"].max()
    recent_low_close = tail.tail(10)["Close"].min()
    total_range = (
        1 - recent_low_close / recent_high_close
        if recent_high_close
        else np.nan
    )
    if not require_values(prior_average, recent_average, total_range) or prior_average == 0:
        return None, "近期波动区间样本不足"
    passed = bool(total_range < 0.10 and recent_average < prior_average)
    return (
        passed,
        f"最高收盘至最低收盘 {fmt_pct(total_range)} · 上限 10%"
        f"\n近 10 日日均单日振幅 {fmt_pct(recent_average)}"
        f"（再前 5 日 {fmt_pct(prior_average)}，需收窄）",
    )


def _best_chronological_gain(window: pd.DataFrame) -> dict[str, Any] | None:
    best_gain = -np.inf
    best_low = np.nan
    best_high = np.nan
    best_low_date = None
    best_high_date = None
    running_low = np.inf
    running_low_date = None
    for _, row in window.iterrows():
        low = row["Low"]
        high = row["High"]
        if require_values(low) and low > 0 and low < running_low:
            running_low = float(low)
            running_low_date = row["Date"]
        if require_values(high) and running_low_date is not None and running_low > 0:
            gain = float(high / running_low - 1)
            if gain > best_gain:
                best_gain = gain
                best_low = running_low
                best_high = float(high)
                best_low_date = running_low_date
                best_high_date = row["Date"]
    if not require_values(best_gain, best_low, best_high) or best_low_date is None or best_high_date is None:
        return None
    return {
        "gain": best_gain,
        "low": best_low,
        "high": best_high,
        "low_date": best_low_date,
        "high_date": best_high_date,
    }


def evaluate_eight_week_explosive_gain(context: AnalysisContext) -> tuple[bool | None, str]:
    window = context.stock.tail(40).copy().reset_index(drop=True)
    if len(window) < 20:
        return None, "8 周爆发涨幅历史不足"
    best = _best_chronological_gain(window)
    if best is None:
        return None, "8 周先低后高涨幅数据不足"
    return (
        bool(best["gain"] >= 1.0),
        f"近 8 周最大先低后高涨幅 {fmt_pct(best['gain'])}"
        f"（{best['low_date'].strftime('%Y-%m-%d')} -> {best['high_date'].strftime('%Y-%m-%d')}）"
        " / 门槛 100%",
    )


def find_power_play_setup(context: AnalysisContext) -> dict[str, Any] | None:
    if len(context.stock) < 60:
        return None
    frame = context.stock.tail(110).reset_index(drop=True)
    best_candidate = None
    for base_len in range(15, 31):
        run_end = len(frame) - base_len
        run = frame.iloc[max(0, run_end - 40) : run_end]
        base = frame.iloc[run_end:]
        if len(run) < 30 or len(base) < 15:
            continue
        run_move = _best_chronological_gain(run)
        base_low_close = base["Close"].min()
        base_high_close = base["Close"].max()
        if (
            run_move is None
            or not require_values(base_low_close, base_high_close)
            or base_high_close == 0
        ):
            continue
        peak_reference = max(float(run_move["high"]), float(base_high_close))
        drawdown_from_peak = float(1 - base_low_close / peak_reference)
        base_drawdown = float(1 - base_low_close / base_high_close)
        candidate = {
            "base_len": base_len,
            "run_gain": float(run_move["gain"]),
            "base_drawdown": base_drawdown,
            "drawdown_from_peak": drawdown_from_peak,
        }
        candidate["passed"] = bool(
            candidate["run_gain"] >= 1.0
            and candidate["base_drawdown"] <= 0.20
            and candidate["drawdown_from_peak"] <= 0.25
        )
        if best_candidate is None:
            best_candidate = candidate
        elif candidate["passed"] and not best_candidate["passed"]:
            best_candidate = candidate
        elif candidate["passed"] == best_candidate["passed"]:
            if candidate["passed"]:
                current_key = (-candidate["base_drawdown"], candidate["run_gain"])
                best_key = (-best_candidate["base_drawdown"], best_candidate["run_gain"])
            else:
                current_key = (
                    min(candidate["run_gain"], 1.0) - candidate["drawdown_from_peak"] - candidate["base_drawdown"],
                    candidate["run_gain"],
                )
                best_key = (
                    min(best_candidate["run_gain"], 1.0)
                    - best_candidate["drawdown_from_peak"]
                    - best_candidate["base_drawdown"],
                    best_candidate["run_gain"],
                )
            if current_key > best_key:
                best_candidate = candidate
    return best_candidate


def build_buy_indicator_groups(
    context: AnalysisContext,
    lookback_days: int,
) -> list[dict[str, Any]]:
    def item(name: str, result: tuple[bool | None, str]) -> dict[str, Any]:
        return {"name": name, "passed": result[0], "detail": result[1]}

    context_items = [
        item("个股最大回撤不超过 SPY 的 2.5 倍", evaluate_relative_max_drawdown(context, lookback_days)),
        item("个股最大回撤小于 35%", evaluate_absolute_max_drawdown(context, lookback_days)),
        item("Leaders Bottom First", evaluate_leaders_bottom_first(context, lookback_days)),
    ]
    volume_item = item("当前成交量低于 50 日均量", evaluate_current_volume_below_ma50(context))
    extension_item = item("距 MA20 不超过 10%", evaluate_price_not_extended_from_ma20(context))
    contraction_item = item("近 10 日收盘区间小于 10%", evaluate_recent_volatility_contraction(context))
    mvp_item = item("MVP 动量量价共振", evaluate_mvp_burst(context))
    power_play = find_power_play_setup(context)
    if power_play is None:
        burst_item = {"name": "8 周涨幅达到 100%", "passed": None, "detail": "Power Play 样本不足"}
        base_item = {"name": "3-6 周收盘区间不超过 20%", "passed": None, "detail": "Power Play 样本不足"}
    else:
        burst_item = {
            "name": "8 周涨幅达到 100%",
            "passed": bool(power_play["run_gain"] >= 1.0),
            "detail": f"8 周涨幅 {fmt_pct(power_play['run_gain'])} · 门槛 100%",
        }
        base_item = {
            "name": "3-6 周收盘区间不超过 20%",
            "passed": bool(
                power_play["base_drawdown"] <= 0.20
                and power_play["drawdown_from_peak"] <= 0.25
            ),
            "detail": (
                f"整理 {power_play['base_len']} 日 · "
                f"最高收盘至最低收盘 {fmt_pct(power_play['base_drawdown'])} · 上限 20%"
                f"（距前段高点回撤 {fmt_pct(power_play['drawdown_from_peak'])}，上限 25%）"
            ),
        }

    pattern_a_items = [contraction_item]
    pattern_b_items = [burst_item, base_item]

    def group(key: str, title: str, subtitle: str, items: list[dict[str, Any]], observational: bool = False) -> dict[str, Any]:
        states = [entry["passed"] for entry in items]
        passed = None if any(state is None for state in states) else all(state is True for state in states)
        return {
            "key": key,
            "title": title,
            "subtitle": subtitle,
            "passed": passed,
            "observational": observational,
            "items": items,
        }

    return [
        group(
            "common_volume",
            "买入点推荐",
            "不追高 AND 当日缩量",
            [extension_item, volume_item],
        ),
        group(
            "pattern_a",
            "标准波动率收缩",
            "近期平台收紧",
            pattern_a_items,
        ),
        group(
            "market_context",
            "市场与抗跌背景",
            f"{BUY_LOOKBACK_WINDOWS[lookback_days]}窗口，仅作背景观察",
            context_items,
            observational=True,
        ),
        group(
            "mvp",
            "MVP 指标",
            "15 日动量 AND 量能扩张",
            [mvp_item],
        ),
        group(
            "pattern_b",
            "Power Play",
            "强势爆发 AND 紧凑整理",
            pattern_b_items,
        ),
    ]


def flatten_buy_indicator_groups(groups: list[dict[str, Any]]) -> list[dict[str, Any]]:
    flattened = []
    seen = set()
    for group in groups:
        for item in group["items"]:
            if item["name"] in seen:
                continue
            seen.add(item["name"])
            flattened.append(item)
    return flattened


def find_recent_breakout(stock: pd.DataFrame, lookback_days: int = 10, base_days: int = 20) -> dict[str, Any] | None:
    if len(stock) < max(55, base_days + lookback_days + 1):
        return None

    frame = stock.copy()
    frame["VolumeMA50"] = frame["Volume"].rolling(50).mean()
    start_idx = max(base_days, len(frame) - lookback_days)
    for idx in range(len(frame) - 1, start_idx - 1, -1):
        row = frame.iloc[idx]
        prior = frame.iloc[idx - base_days : idx]
        if len(prior) < base_days or pd.isna(row["VolumeMA50"]):
            continue
        prior_high = prior["High"].max()
        if not require_values(prior_high, row["Close"], row["Volume"], row["VolumeMA50"]):
            continue
        if row["Close"] > prior_high and row["Volume"] >= row["VolumeMA50"] * 1.2:
            return {
                "index": idx,
                "date": row["Date"],
                "prior_high": float(prior_high),
                "volume_ratio": float(row["Volume"] / row["VolumeMA50"]) if row["VolumeMA50"] else np.nan,
            }
    return None


def evaluate_mvp_burst(context: AnalysisContext) -> tuple[bool | None, str]:
    if len(context.stock) < 46:
        return None, "MVP 至少需要约 46 个交易日数据"

    recent_with_base = context.stock.tail(16).copy()
    recent = context.stock.tail(15).copy()
    prior = context.stock.iloc[-45:-15].copy()
    if len(recent_with_base) < 16 or recent.empty or prior.empty:
        return None, "MVP 样本不足"

    up_days = int((recent_with_base["Close"].diff().iloc[1:] > 0).sum())
    start_close = recent_with_base["Close"].iloc[0]
    end_close = recent_with_base["Close"].iloc[-1]
    prior_avg_volume = prior["Volume"].mean()
    recent_avg_volume = recent["Volume"].mean()
    if not require_values(start_close, end_close, prior_avg_volume, recent_avg_volume) or prior_avg_volume == 0:
        return None, "MVP 数据不足"

    price_move = float(end_close / start_close - 1)
    volume_ratio = float(recent_avg_volume / prior_avg_volume)
    passed = bool(up_days >= 12 and price_move >= 0.20 and volume_ratio >= 1.25)
    detail = (
        f"15 日上涨天数 {up_days}/15"
        f"\n15 日累计涨幅 {fmt_signed_pct(price_move)}"
        f"\n近 15 日均量 / 前 30 日均量 {volume_ratio:.2f}x"
    )
    return passed, detail


def evaluate_follow_through_count(context: AnalysisContext) -> tuple[bool | None, str]:
    breakout = find_recent_breakout(context.stock)
    if breakout is None:
        return None, "近 10 日未识别到有效放量突破"

    start_idx = breakout["index"]
    after_breakout = context.stock.iloc[start_idx + 1 : start_idx + 9].copy()
    if len(after_breakout) < 2:
        return None, f"突破日 {breakout['date'].strftime('%Y-%m-%d')}，后续样本还不足 2 天"

    after_breakout["PrevClose"] = after_breakout["Close"].shift(1)
    after_breakout.iloc[0, after_breakout.columns.get_loc("PrevClose")] = context.stock["Close"].iloc[start_idx]
    day_change = after_breakout["Close"] / after_breakout["PrevClose"] - 1
    first_four = day_change.head(4)
    first_eight = day_change.head(8)
    up4 = int((first_four > 0).sum())
    up8 = int((first_eight > 0).sum())

    if len(first_eight) >= 8:
        passed = bool(up8 >= 6)
        strength = "强机构吸筹特征" if up8 >= 7 else "达到 8 日至少 6 涨"
    elif len(first_four) >= 4:
        passed = bool(up4 >= 3)
        strength = "达到 4 日至少 3 涨" if passed else "未达到 4 日至少 3 涨"
    else:
        return None, (
            f"突破日 {breakout['date'].strftime('%Y-%m-%d')}"
            f"，后续样本还不足 4 天"
        )

    detail = (
        f"突破日 {breakout['date'].strftime('%Y-%m-%d')}"
        f"\n后续 4 日上涨 {up4}/{len(first_four)}"
        f"\n后续 8 日上涨 {up8}/{len(first_eight)}"
        f"\n{strength}"
    )
    return passed, detail


def evaluate_good_closes(context: AnalysisContext) -> tuple[bool | None, str]:
    if len(context.stock) < 10:
        return None, "好收盘统计至少需要近 10 个交易日"

    tail = context.stock.tail(10).copy()
    full_range = tail["High"] - tail["Low"]
    valid = full_range > 0
    if not valid.any():
        return None, "近期高低点区间不足"

    close_location = (tail["Close"] - tail["Low"]) / full_range.where(valid, np.nan)
    good_count = int((close_location >= 0.5).sum())
    bad_count = int((close_location < 0.5).sum())
    passed = bool(good_count > bad_count)
    detail = f"近 10 日上半区收盘 {good_count} 天\n近 10 日下半区收盘 {bad_count} 天"
    return passed, detail


def evaluate_no_three_lower_lows(context: AnalysisContext) -> tuple[bool | None, str]:
    if len(context.stock) < 25:
        return None, "三连阴破位至少需要约 25 个交易日数据"

    tail = context.stock.tail(8).reset_index(drop=True)
    lower_low_flags = (tail["Low"].diff() < 0).tolist()
    longest_run = 0
    run_end = 0
    current_run = 0
    for idx, is_lower in enumerate(lower_low_flags):
        current_run = current_run + 1 if is_lower else 0
        if current_run >= longest_run:
            longest_run = current_run
            run_end = idx

    danger_found = longest_run >= 3
    if not danger_found:
        return True, f"近 8 日最长连续更低低点 {longest_run} 天，未达到 3 天警戒线"

    run_start = run_end - longest_run
    segment = tail.iloc[run_start : run_end + 1]
    falling_closes = int((segment["Close"].diff().iloc[1:] < 0).sum())
    rising_volume_steps = int((segment["Volume"].diff().iloc[1:] > 0).sum())
    volume_steps = max(len(segment) - 1, 1)
    volume_expanding = rising_volume_steps == volume_steps
    last_bar = segment.iloc[-1]
    last_range = float(last_bar["High"] - last_bar["Low"])
    last_clv = float((last_bar["Close"] - last_bar["Low"]) / last_range) if last_range > 0 else 0.5
    vol_ma50 = context.stock["Volume"].rolling(50, min_periods=20).mean().iloc[-1]
    avg_run_vol = float(segment["Volume"].iloc[1:].mean())
    quiet_volume = bool(require_values(vol_ma50, avg_run_vol) and vol_ma50 > 0 and avg_run_vol < vol_ma50 * 0.85)
    supportive_close = bool(last_clv >= 0.6 and last_bar["Close"] >= segment["Close"].iloc[-2])
    if quiet_volume and supportive_close and not volume_expanding:
        detail = (
            f"{segment['Date'].iloc[0].strftime('%Y-%m-%d')} -> {segment['Date'].iloc[-1].strftime('%Y-%m-%d')}"
            f"\n连续 {longest_run} 天更低低点，但缩量且末日强收盘承接（CLV {last_clv:.0%}），暂不判为放量破位"
        )
        return True, detail
    severity = "量能逐日放大，风险更强" if volume_expanding else "量能未连续放大，仍需注意"
    detail = (
        f"{segment['Date'].iloc[0].strftime('%Y-%m-%d')} -> {segment['Date'].iloc[-1].strftime('%Y-%m-%d')}"
        f"\n连续 {longest_run} 天更低低点 · 收盘走低 {falling_closes}/{volume_steps} 天"
        f"\n{severity}"
    )
    return False, detail


def evaluate_price_above_ma20_follow_through(context: AnalysisContext) -> tuple[bool | None, str]:
    latest = context.latest
    if not require_values(latest["Close"], latest["MA20"]):
        return None, "MA20 数据不足"

    distance = float(latest["Close"] / latest["MA20"] - 1) if latest["MA20"] else np.nan
    passed = bool(latest["Close"] >= latest["MA20"])
    detail = (
        f"现价 {fmt_price(latest['Close'])} / MA20 {fmt_price(latest['MA20'])}"
        f" · 相差 {fmt_signed_pct(distance)}"
    )
    if not passed:
        detail += "\n收盘低于 MA20，突破后的支撑转弱"
    return passed, detail


SELL_LOOKBACK_WINDOWS = {
    5: "近 5 日",
    10: "近 10 日",
    20: "近 20 日",
}


def find_recent_climax_advance(
    context: AnalysisContext,
) -> tuple[bool | None, str]:
    if len(context.stock) < 16:
        return None, "高潮涨幅至少需要 16 个交易日数据"

    frame = context.stock.tail(16).reset_index(drop=True)
    best: dict[str, Any] | None = None
    end_index = len(frame) - 1
    for window in range(5, 16):
        start_index = end_index - window
        start_close = frame["Close"].iloc[start_index]
        end_close = frame["Close"].iloc[end_index]
        if not require_values(start_close, end_close) or start_close == 0:
            continue
        move = float(end_close / start_close - 1)
        candidate = {
            "window": window,
            "move": move,
            "start": frame["Date"].iloc[start_index],
            "end": frame["Date"].iloc[end_index],
        }
        if best is None or candidate["move"] > best["move"]:
            best = candidate

    if best is None:
        return None, "近期高潮涨幅数据不足"

    danger = bool(best["move"] >= 0.25)
    return (
        not danger,
        f"截至最新日最佳 {best['window']} 日涨幅 {fmt_signed_pct(best['move'])}"
        f" · 警戒线 25%"
        f"\n{fmt_short_date(best['start'])} 至 {fmt_short_date(best['end'])}",
    )


def find_accelerated_up_day_density(
    context: AnalysisContext,
) -> tuple[bool | None, str]:
    if len(context.stock) < 16:
        return None, "上涨日密度至少需要 16 个交易日数据"

    frame = context.stock.tail(16).copy().reset_index(drop=True)
    frame["UpDay"] = frame["Close"].diff() > 0
    best: dict[str, Any] | None = None
    end_index = len(frame) - 1
    for window in range(7, 16):
        start_index = end_index - window
        comparisons = frame["UpDay"].iloc[start_index + 1 : end_index + 1]
        up_days = int(comparisons.sum())
        down_days = int(window - up_days)
        up_ratio = float(up_days / window)
        start_close = frame["Close"].iloc[start_index]
        end_close = frame["Close"].iloc[end_index]
        move = (
            float(end_close / start_close - 1)
            if require_values(start_close, end_close) and start_close
            else np.nan
        )
        candidate = {
            "window": window,
            "up_days": up_days,
            "down_days": down_days,
            "up_ratio": up_ratio,
            "move": move,
            "end": frame["Date"].iloc[end_index],
        }
        candidate_rank = (
            candidate["up_ratio"],
            candidate["move"] if pd.notna(candidate["move"]) else -np.inf,
        )
        best_rank = (
            best["up_ratio"],
            best["move"] if best is not None and pd.notna(best["move"]) else -np.inf,
        ) if best is not None else None
        if best is None or candidate_rank > best_rank:
            best = candidate

    if best is None or not require_values(best["move"]):
        return None, "上涨日密度数据不足"

    danger = bool(best["up_ratio"] >= 0.70 and best["move"] >= 0.10)
    return (
        not danger,
        f"最佳 {best['window']} 日：上涨 {best['up_days']} 天 / 下跌 {best['down_days']} 天"
        f" · 上涨日占比 {best['up_ratio']:.0%}"
        f"\n截至 {fmt_short_date(best['end'])} · 同期涨幅 "
        f"{fmt_signed_pct(best['move'])} · 警戒线 70% 且涨幅至少 10%",
    )


def approximate_stage_two_advance(stock: pd.DataFrame) -> dict[str, Any] | None:
    frame = stock.tail(252).copy().reset_index(drop=True)
    if len(frame) < 30:
        return None

    search_end = max(1, len(frame) - 5)
    candidates: list[dict[str, Any]] = []
    for index in range(10, search_end):
        left = frame["Close"].iloc[max(0, index - 10) : index + 1]
        if frame["Close"].iloc[index] != left.min():
            continue
        subsequent_high = frame["Close"].iloc[index + 1 :].max()
        start_close = frame["Close"].iloc[index]
        if not require_values(start_close, subsequent_high) or start_close == 0:
            continue
        advance = float(subsequent_high / start_close - 1)
        if advance >= 0.30:
            candidates.append(
                {
                    "index": index,
                    "start_close": float(start_close),
                    "advance": advance,
                    "fallback": False,
                }
            )

    if candidates:
        selected = min(candidates, key=lambda candidate: (candidate["start_close"], candidate["index"]))
    else:
        fallback_frame = frame.tail(min(126, len(frame)))
        selected = {
            "index": int(fallback_frame["Close"].idxmin()),
            "advance": np.nan,
            "fallback": True,
        }

    move = frame.iloc[selected["index"] :].copy().reset_index(drop=True)
    if len(move) < 6:
        return None
    start_close = move["Close"].iloc[0]
    peak_close = move["Close"].max()
    advance = (
        float(peak_close / start_close - 1)
        if require_values(start_close, peak_close) and start_close
        else np.nan
    )
    return {
        "frame": move,
        "start_date": move["Date"].iloc[0],
        "advance": advance,
        "fallback": selected["fallback"],
    }


def find_long_move_exhaustion_signs(
    context: AnalysisContext,
    signal_days: int,
) -> list[dict[str, Any]]:
    def item(name: str, safe: bool | None, detail: str) -> dict[str, Any]:
        return {"name": name, "passed": safe, "detail": detail}

    names = [
        "长升段最大上涨日出现在观察期",
        "长升段最宽振幅日出现在观察期",
        "观察期内出现衰竭缺口",
    ]
    if len(context.stock) < 30:
        detail = "长升段末端观察至少需要 30 个交易日数据"
        return [item(name, None, detail) for name in names]

    stage = approximate_stage_two_advance(context.stock)
    if stage is None:
        detail = "近期低点之后的长升段样本不足"
        return [item(name, None, detail) for name in names]
    move = stage["frame"].copy()

    move["PrevClose"] = move["Close"].shift(1)
    move["PrevHigh"] = move["High"].shift(1)
    move["PrevMA20"] = move["MA20"].shift(1) if "MA20" in move.columns else np.nan
    move["PrevMA50"] = move["MA50"].shift(1) if "MA50" in move.columns else np.nan
    move["DayReturn"] = move["Close"] / move["PrevClose"] - 1
    move["DailySpread"] = (move["High"] - move["Low"]) / move["PrevClose"]
    move["GapUp"] = move["Open"] / move["PrevHigh"] - 1
    stage_start_close = move["Close"].iloc[0]
    move["PriorStageGain"] = (
        move["PrevClose"] / stage_start_close - 1
        if require_values(stage_start_close) and stage_start_close > 0
        else np.nan
    )
    move["ExtendedBeforeGap"] = (
        (move["PriorStageGain"] >= 0.30)
        & (
            (move["PrevMA50"].notna() & (move["PrevMA50"] > 0) & (move["PrevClose"] >= move["PrevMA50"] * 1.15))
            | (move["PrevMA20"].notna() & (move["PrevMA20"] > 0) & (move["PrevClose"] >= move["PrevMA20"] * 1.08))
        )
    )
    recent_start = max(0, len(move) - signal_days)

    largest_up_index = int(move["DayReturn"].idxmax()) if move["DayReturn"].notna().any() else -1
    widest_spread_index = int(move["DailySpread"].idxmax()) if move["DailySpread"].notna().any() else -1
    largest_up_recent = largest_up_index >= recent_start
    widest_spread_recent = widest_spread_index >= recent_start

    largest_up_detail = "长升段上涨日数据不足"
    if largest_up_index >= 0:
        row = move.iloc[largest_up_index]
        largest_up_detail = (
            f"最大上涨日 {fmt_short_date(row['Date'])} · {fmt_signed_pct(row['DayReturn'])}"
        )

    widest_spread_detail = "长升段振幅数据不足"
    if widest_spread_index >= 0:
        row = move.iloc[widest_spread_index]
        widest_spread_detail = (
            f"最宽振幅日 {fmt_short_date(row['Date'])} · {fmt_pct(row['DailySpread'])}"
        )

    recent = move.tail(signal_days)
    raw_gaps = recent[recent["GapUp"] >= 0.02]
    exhaustion_gaps = raw_gaps[raw_gaps["ExtendedBeforeGap"]]
    gap_danger = not exhaustion_gaps.empty
    if gap_danger:
        gap_row = exhaustion_gaps.sort_values("GapUp", ascending=False).iloc[0]
        gap_detail = (
            f"{SELL_LOOKBACK_WINDOWS[signal_days]}长升段延伸末端向上缺口 {fmt_short_date(gap_row['Date'])}"
            f" · {fmt_pct(gap_row['GapUp'])}"
            f"\n开盘价相对前一日最高价 · 警戒线 2%（缺口前已涨 {fmt_pct(gap_row['PriorStageGain'])}）"
        )
    elif not raw_gaps.empty:
        gap_row = raw_gaps.sort_values("GapUp", ascending=False).iloc[0]
        gap_detail = (
            f"{SELL_LOOKBACK_WINDOWS[signal_days]}最大向上缺口 {fmt_short_date(gap_row['Date'])}"
            f" · {fmt_pct(gap_row['GapUp'])}，但未处于显著延伸末端，不判为衰竭缺口"
        )
    else:
        max_gap = recent["GapUp"].replace([np.inf, -np.inf], np.nan).max()
        gap_detail = (
            f"{SELL_LOOKBACK_WINDOWS[signal_days]}最大向上缺口 "
            f"{fmt_pct(max_gap)} · 警戒线 2%"
        )

    return [
        item(names[0], not largest_up_recent, largest_up_detail),
        item(names[1], not widest_spread_recent, widest_spread_detail),
        item(names[2], not gap_danger, gap_detail),
    ]


def find_weakness_signals(
    context: AnalysisContext,
    signal_days: int,
) -> list[dict[str, Any]]:
    def item(
        name: str,
        safe: bool | None,
        detail: str,
        severity: str | None = None,
    ) -> dict[str, Any]:
        return {
            "name": name,
            "passed": safe,
            "detail": detail,
            "severity": severity if safe is False else None,
        }

    stage = approximate_stage_two_advance(context.stock)
    names = [
        "出现本轮最大单日 / 单周跌幅",
        "下跌日出现阶段高额成交量",
    ]
    if stage is None:
        return [item(name, None, "Stage 2 近似区间样本不足") for name in names]

    frame = stage["frame"].copy()
    frame["PrevClose"] = frame["Close"].shift(1)
    frame["DayReturn"] = frame["Close"] / frame["PrevClose"] - 1
    frame["WeekReturn"] = frame["Close"] / frame["Close"].shift(5) - 1
    frame["PriorWorstDay"] = frame["DayReturn"].shift(1).cummin()
    frame["PriorWorstWeek"] = frame["WeekReturn"].shift(1).cummin()
    frame["PriorMaxVolume"] = frame["Volume"].shift(1).cummax()
    frame["PriorVolumeMA20"] = frame["Volume"].shift(1).rolling(20, min_periods=10).mean()
    frame["PriorVolumeP90"] = (
        frame["Volume"].shift(1).expanding(min_periods=10).quantile(0.90)
    )
    recent = frame.tail(signal_days).copy()
    daily_hits = recent[
        (recent["DayReturn"] < 0)
        & recent["PriorWorstDay"].notna()
        & (recent["DayReturn"] <= recent["PriorWorstDay"])
    ]
    daily_danger = not daily_hits.empty
    daily_row = daily_hits.sort_values("DayReturn").iloc[0] if daily_danger else recent.loc[recent["DayReturn"].idxmin()]
    prior_day = daily_row["PriorWorstDay"]
    daily_detail = (
        f"{fmt_short_date(daily_row['Date'])} 跌幅 {fmt_signed_pct(daily_row['DayReturn'])}"
        f" · 此前最差 {fmt_signed_pct(prior_day)}"
    )

    weekly_hits = recent[
        (recent["WeekReturn"] < 0)
        & recent["PriorWorstWeek"].notna()
        & (recent["WeekReturn"] <= recent["PriorWorstWeek"])
    ]
    weekly_danger = not weekly_hits.empty
    weekly_row = weekly_hits.sort_values("WeekReturn").iloc[0] if weekly_danger else recent.loc[recent["WeekReturn"].idxmin()]
    prior_week = weekly_row["PriorWorstWeek"]
    weekly_detail = (
        f"截至 {fmt_short_date(weekly_row['Date'])} 的 5 日跌幅 "
        f"{fmt_signed_pct(weekly_row['WeekReturn'])} · 此前最差 {fmt_signed_pct(prior_week)}"
    )

    unusually_high_volume = (
        recent["PriorVolumeMA20"].notna()
        & (recent["Volume"] >= recent["PriorVolumeMA20"] * 1.5)
    )
    top_decile_volume = (
        recent["PriorVolumeP90"].notna()
        & (recent["Volume"] >= recent["PriorVolumeP90"])
    )
    volume_hits = recent[
        (recent["DayReturn"] < 0)
        & (unusually_high_volume | top_decile_volume)
    ]
    volume_danger = not volume_hits.empty
    if volume_danger:
        volume_row = volume_hits.sort_values("Volume", ascending=False).iloc[0]
    else:
        negative_recent = recent[recent["DayReturn"] < 0]
        volume_row = (
            negative_recent.sort_values("Volume", ascending=False).iloc[0]
            if not negative_recent.empty
            else recent.iloc[-1]
        )
    prior_max_volume = volume_row["PriorMaxVolume"]
    volume_ma20_ratio = (
        float(volume_row["Volume"] / volume_row["PriorVolumeMA20"])
        if require_values(volume_row["Volume"], volume_row["PriorVolumeMA20"])
        and volume_row["PriorVolumeMA20"]
        else np.nan
    )
    volume_p90_ratio = (
        float(volume_row["Volume"] / volume_row["PriorVolumeP90"])
        if require_values(volume_row["Volume"], volume_row["PriorVolumeP90"])
        and volume_row["PriorVolumeP90"]
        else np.nan
    )
    is_stage_high = bool(
        require_values(volume_row["Volume"], prior_max_volume)
        and volume_row["Volume"] >= prior_max_volume
    )
    volume_detail = (
        f"{fmt_short_date(volume_row['Date'])} 涨跌 {fmt_signed_pct(volume_row['DayReturn'])}"
        f" · 成交量 {fmt_volume(volume_row['Volume'])}"
    )
    if volume_danger:
        reasons = []
        if require_values(volume_ma20_ratio) and volume_ma20_ratio >= 1.5:
            reasons.append("高于 20 日均量 1.5 倍")
        if require_values(volume_p90_ratio) and volume_p90_ratio >= 1:
            reasons.append("进入阶段成交量前 10%")
        volume_detail += f"\n{'、'.join(reasons)}"
        if is_stage_high:
            volume_detail += " · 创阶段最高量"

    return [
        item(
            names[0],
            not (daily_danger or weekly_danger),
            f"单日：{daily_detail.splitlines()[0]}"
            f"\n单周：{weekly_detail.splitlines()[0]}",
            "critical",
        ),
        item(names[1], not volume_danger, volume_detail, "warning"),
    ]


def find_key_reversal_or_churning(
    context: AnalysisContext,
    signal_days: int,
) -> tuple[bool | None, str]:
    if len(context.stock) < 55:
        return None, "高位反转/滞涨检测至少需要 55 个交易日数据"
    frame = context.stock.copy().reset_index(drop=True)
    frame["PrevClose"] = frame["Close"].shift(1)
    frame["VolMA50"] = frame["Volume"].shift(1).rolling(50).mean()
    frame["High20"] = frame["High"].shift(1).rolling(20).max()
    start = max(50, len(frame) - signal_days)
    hits: list[str] = []
    for idx in range(start, len(frame)):
        row = frame.iloc[idx]
        if not require_values(row["PrevClose"], row["VolMA50"], row["High20"]) or row["VolMA50"] <= 0:
            continue
        vr = float(row["Volume"] / row["VolMA50"])
        ret = float(row["Close"] / row["PrevClose"] - 1)
        rng = float(row["High"] - row["Low"])
        clv = float((row["Close"] - row["Low"]) / rng) if rng > 0 else 0.5
        near_high = bool(row["High"] >= row["High20"] * 0.995)
        if near_high and vr >= 1.5 and ret < 0 and clv <= 0.30:
            hits.append(f"{fmt_short_date(row['Date'])} 高位放量反转（{vr:.1f}x量，收于日内{clv:.0%}）")
        elif near_high and vr >= 1.5 and -0.005 <= ret <= 0.012 and clv < 0.45:
            hits.append(f"{fmt_short_date(row['Date'])} 高位放量滞涨/Churning（{vr:.1f}x量，涨幅{fmt_signed_pct(ret)}）")
    if hits:
        return False, "\n".join(hits[-2:])
    return True, f"{SELL_LOOKBACK_WINDOWS.get(signal_days, f'近 {signal_days} 日')}未见高位巨量反转或放量滞涨"


def build_sell_indicator_groups(
    context: AnalysisContext,
    signal_days: int,
    *,
    base_stage_maturity: str | None = None,
) -> list[dict[str, Any]]:
    def item(name: str, result: tuple[bool | None, str]) -> dict[str, Any]:
        return {"name": name, "passed": result[0], "detail": result[1]}

    def group(
        key: str,
        title: str,
        subtitle: str,
        items: list[dict[str, Any]],
    ) -> dict[str, Any]:
        states = [entry["passed"] for entry in items]
        passed = None if any(state is None for state in states) else all(state is True for state in states)
        return {
            "key": key,
            "title": title,
            "subtitle": subtitle,
            "passed": passed,
            "attention": True,
            "items": items,
        }

    stage = approximate_stage_two_advance(context.stock)
    early_exception = bool(base_stage_maturity == "early")
    climax_res = find_recent_climax_advance(context)
    density_res = find_accelerated_up_day_density(context)
    if early_exception:
        if climax_res[0] is False:
            climax_res = (True, climax_res[1] + "\nEarly Stage Exception：早期基底强启动，优先持有观察而非急卖")
        if density_res[0] is False:
            density_res = (True, density_res[1] + "\nEarly Stage Exception：早期基底机构连续吸筹特征，优先持有")

    strength_items = [
        item(
            "Climax Top：近 1-3 周上涨至少 25%",
            climax_res,
        ),
        item(
            "上涨日密度：出现高密度加速上涨",
            density_res,
        ),
        item(
            "高位放量反转 / 放量滞涨（Churning）",
            find_key_reversal_or_churning(context, signal_days),
        ),
        *find_long_move_exhaustion_signs(context, signal_days),
    ]
    follow_through_items = [
        item("股价保持在 MA20 上方", evaluate_price_above_ma20_follow_through(context)),
        item("突破后 4 日 3 涨或 8 日 6 涨", evaluate_follow_through_count(context)),
        item("未出现连续 3-4 个更低低点", evaluate_no_three_lower_lows(context)),
        item("好收盘多于坏收盘", evaluate_good_closes(context)),
    ]
    if stage is None:
        stage_summary = "Stage 2 近似区间样本不足"
    else:
        stage_summary = (
            f"Stage 2 近似起点 {fmt_short_date(stage['start_date'])}"
            f" · 阶段最大涨幅 {fmt_signed_pct(stage['advance'])}"
        )
        if stage["fallback"]:
            stage_summary += " · 起点回退为近半年最低收盘"
        if early_exception:
            stage_summary += " · 早期周期豁免（Early Stage Exception）"
    return [
        group(
            "follow_through",
            "突破后跟进指标",
            "突破后的支撑与转弱信号",
            follow_through_items,
        ),
        group(
            "selling_into_strength",
            "Selling Into Strength",
            stage_summary,
            strength_items,
        ),
        group(
            "selling_into_weakness",
            "Selling Into Weakness",
            "",
            find_weakness_signals(context, signal_days),
        ),
    ]


BASE_TREND_SPECS = [
    CheckSpec("trend_1", "当前股价高于 150 日和 200 日均线", evaluate_price_above_long_mas),
    CheckSpec("trend_2", "150 日均线高于 200 日均线", evaluate_ma150_above_ma200),
    CheckSpec("trend_3", "200 日均线至少连续 1 个月上升", evaluate_ma200_uptrend),
    CheckSpec("trend_4", "50 日均线高于 150 日和 200 日均线", evaluate_ma50_above_long_mas),
    CheckSpec("trend_5", "当前股价高于 50 日均线", evaluate_price_above_ma50),
    CheckSpec("trend_6", "当前股价较 52 周低点至少高出 30%", evaluate_above_52w_low),
    CheckSpec("trend_7", "当前股价距离 52 周高点不超过 25%", evaluate_near_52w_high),
    CheckSpec("trend_8", "相对 SPY 表现分不低于 60", evaluate_rs_proxy_threshold),
]


TREND_TEMPLATE_VARIANT_EXCLUDED_NAMES = {"相对 SPY 表现分不低于 60"}


def build_checks(specs: list[CheckSpec], context: AnalysisContext) -> list[CheckResult]:
    results: list[CheckResult] = []
    for spec in specs:
        passed, detail = spec.evaluator(context)
        results.append(CheckResult(spec.name, passed, detail))
    return results


def summarize_check_group(checks: list[CheckResult]) -> tuple[int, int, str]:
    passed = sum(item.passed is True for item in checks)
    total = len(checks)
    if total and all(item.passed is True for item in checks):
        return passed, total, "是"
    if any(item.passed is None for item in checks) and not any(item.passed is False for item in checks):
        return passed, total, "待确认"
    return passed, total, "否"


def serialize_checks(checks: list[CheckResult]) -> list[dict[str, Any]]:
    return [asdict(check) for check in checks]


def build_trend_sparkline(frame: pd.DataFrame) -> dict[str, Any]:
    window = frame.tail(min(35, len(frame))).copy()
    if window.empty:
        return {"direction": "flat", "values": []}

    close = window["Close"].ffill().dropna().reset_index(drop=True)
    if close.empty:
        return {"direction": "flat", "values": []}

    close_values = np.array(close.tolist(), dtype=float)
    display_values = build_shape_preserving_sparkline_values(close_values)
    values = [round(float(value), 4) for value in display_values.tolist()]
    if len(values) < 2:
        return {"direction": "flat", "values": values}

    direction = classify_recent_sparkline_direction(display_values)
    return {
        "direction": direction,
        "values": values,
    }


def build_shape_preserving_sparkline_values(values: np.ndarray) -> np.ndarray:
    if len(values) < 4:
        return values

    ema = pd.Series(values).ewm(span=3, adjust=False).mean().to_numpy(dtype=float)
    shaped = ema * 0.6 + values * 0.4
    shaped[0] = values[0]
    shaped[-1] = values[-1]

    for index in range(1, len(values) - 1):
        previous_value = float(values[index - 1])
        current_value = float(values[index])
        next_value = float(values[index + 1])
        neighbor_midpoint = (previous_value + next_value) / 2
        if previous_value <= 0 or current_value <= 0 or next_value <= 0 or neighbor_midpoint <= 0:
            continue

        is_peak = current_value > previous_value and current_value > next_value
        is_trough = current_value < previous_value and current_value < next_value
        if not (is_peak or is_trough):
            continue

        local_deviation = abs(current_value / neighbor_midpoint - 1)
        left_move = abs(current_value / previous_value - 1)
        right_move = abs(next_value / current_value - 1)
        turn_size = max(left_move, right_move)
        if local_deviation >= 0.035 and turn_size >= 0.04:
            shaped[index] = current_value
        elif local_deviation >= 0.02 and turn_size >= 0.025:
            shaped[index] = current_value * 0.75 + ema[index] * 0.25

    return shaped


def classify_recent_sparkline_direction(values: np.ndarray) -> str:
    if len(values) < 2:
        return "flat"
    recent = values[-10:] if len(values) >= 10 else values
    start = float(recent[0])
    end = float(recent[-1])
    move_pct = 0.0 if start == 0 else float(end / start - 1)
    x = np.arange(len(recent), dtype=float)
    slope = float(np.polyfit(x, np.array(recent, dtype=float), 1)[0]) if len(recent) >= 2 else 0.0

    if move_pct >= 0.015 and slope > 0:
        return "up"
    if move_pct <= -0.015 and slope < 0:
        return "down"
    return "flat"


def evaluate_weinstein_stage(history: pd.DataFrame) -> dict[str, Any]:
    """Classify Weinstein/Minervini stage (Stage 1/2/2-pullback/3/4) using MA200 slope and MA stack."""
    if history.empty:
        return {
            "stage": "unknown",
            "ma200Slope20d": None,
            "ma200Slope60d": None,
            "maAlignment": "unknown",
            "closeAboveMA50": None,
            "closeAboveMA150": None,
            "closeAboveMA200": None,
        }
    frame = history if "MA200" in history.columns else add_indicators(history)
    latest = frame.iloc[-1]
    close = float(latest["Close"]) if pd.notna(latest.get("Close")) else np.nan
    ma50 = float(latest["MA50"]) if pd.notna(latest.get("MA50")) else np.nan
    ma150 = float(latest["MA150"]) if pd.notna(latest.get("MA150")) else np.nan
    ma200 = float(latest["MA200"]) if pd.notna(latest.get("MA200")) else np.nan

    close_above_50 = None if pd.isna(ma50) else bool(close > ma50)
    close_above_150 = None if pd.isna(ma150) else bool(close > ma150)
    close_above_200 = None if pd.isna(ma200) else bool(close > ma200)

    if pd.isna(ma200) or pd.isna(close):
        return {
            "stage": "unknown",
            "ma200Slope20d": None,
            "ma200Slope60d": None,
            "maAlignment": "unknown",
            "closeAboveMA50": close_above_50,
            "closeAboveMA150": close_above_150,
            "closeAboveMA200": close_above_200,
        }

    ma200_series = frame["MA200"].dropna()
    slope_20 = (
        float(ma200_series.iloc[-1] / ma200_series.iloc[-21] - 1)
        if len(ma200_series) >= 21 and ma200_series.iloc[-21] > 0
        else None
    )
    slope_60 = (
        float(ma200_series.iloc[-1] / ma200_series.iloc[-61] - 1)
        if len(ma200_series) >= 61 and ma200_series.iloc[-61] > 0
        else None
    )

    if not pd.isna(ma50) and not pd.isna(ma150):
        if ma50 > ma150 > ma200:
            alignment = "bullish"
        elif ma50 < ma150 < ma200:
            alignment = "bearish"
        else:
            alignment = "mixed"
    else:
        alignment = "unknown"

    rising_20 = slope_20 is not None and slope_20 > 0.002
    falling_20 = slope_20 is not None and slope_20 < -0.002
    flat_20 = slope_20 is not None and -0.002 <= slope_20 <= 0.002

    if alignment == "bullish" and close_above_50 and close_above_200 and rising_20:
        stage = "stage_2"
    elif (
        rising_20
        and not close_above_50
        and (alignment == "bullish" or (not pd.isna(ma150) and ma150 > ma200 and close >= ma200 * 0.98))
    ):
        stage = "stage_2_pullback"
    elif (not close_above_200 and falling_20) or (
        alignment == "bearish" and not close_above_200 and (slope_20 is None or slope_20 <= 0.0)
    ):
        stage = "stage_4"
    elif (
        (flat_20 or falling_20)
        and slope_60 is not None
        and slope_60 > 0.005
        and not close_above_50
    ) or (
        flat_20 and alignment == "bullish" and not close_above_50
    ):
        stage = "stage_3"
    elif alignment == "bullish" and close_above_200 and (slope_20 is None or slope_20 >= 0.0):
        stage = "stage_2"
    else:
        stage = "stage_1"

    return {
        "stage": stage,
        "ma200Slope20d": None if slope_20 is None else round(slope_20, 4),
        "ma200Slope60d": None if slope_60 is None else round(slope_60, 4),
        "maAlignment": alignment,
        "closeAboveMA50": close_above_50,
        "closeAboveMA150": close_above_150,
        "closeAboveMA200": close_above_200,
    }
