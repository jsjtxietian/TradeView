from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from trenddeck import config, universe
from trenddeck.setups import queries as setup_queries


def test_ticker_normalization_and_clean_rows() -> None:
    assert universe.normalize_massive_ticker("brk.b") == "BRK-B"
    assert universe.normalize_massive_ticker("NVDA") == "NVDA"
    assert universe.normalize_massive_ticker("SPAC.WS") is None
    assert universe.normalize_massive_ticker("LONGNAME") is None

    rows = universe._clean_grouped_rows(
        "2026-01-02",
        [
            {"T": "BRK.B", "o": 400, "h": 405, "l": 398, "c": 402, "v": 1_000_000},
            {"T": "BAD.WS", "o": 1, "h": 2, "l": 1, "c": 2, "v": 100},
            {"T": "BROKEN", "o": 10, "h": 5, "l": 12, "c": 10, "v": 100},  # invalid OHLC
            {"T": "ZERO", "o": 0, "h": 1, "l": 0, "c": 1, "v": 100},
        ],
    )
    assert len(rows) == 1
    assert rows[0][0] == "BRK-B"


def test_causal_split_adjustment_and_resumable_sync(tmp_path, monkeypatch) -> None:
    db_path = tmp_path / "us_daily.sqlite"
    monkeypatch.setattr(config, "MARKET_DB_FILE", db_path)

    # 5 business days; NVDA has a 10-for-1 split effective 2026-01-07.
    daily_payloads = {
        "2026-01-05": [{"T": "NVDA", "o": 1000.0, "h": 1010.0, "l": 990.0, "c": 1000.0, "v": 1_000_000.0}],
        "2026-01-06": [{"T": "NVDA", "o": 1010.0, "h": 1020.0, "l": 1000.0, "c": 1020.0, "v": 1_000_000.0}],
        "2026-01-07": [{"T": "NVDA", "o": 102.0, "h": 105.0, "l": 101.0, "c": 104.0, "v": 10_000_000.0}],
        "2026-01-08": [],  # simulated holiday
    }
    calls: list[str] = []

    def fake_grouped(day: str, api_key: str | None = None, **kwargs):
        calls.append(day)
        return daily_payloads.get(day, [])

    def fake_splits(start: str, end: str, api_key: str | None = None, **kwargs):
        return [{"ticker": "NVDA", "execution_date": "2026-01-07", "split_from": 1, "split_to": 10}]

    monkeypatch.setattr(universe, "fetch_grouped_daily_from_massive", fake_grouped)
    monkeypatch.setattr(universe, "fetch_splits_from_massive", fake_splits)

    first = universe.sync_market_range(
        "2026-01-05",
        "2026-01-08",
        api_key="test-key",
        delay_seconds=0.0,
    )
    assert first["fetched_sessions"] == 3
    assert first["holidays_recorded"] == 1
    assert first["splits_saved"] == 1
    assert len(calls) == 4

    # Re-running the same range skips all already-fetched dates (including holidays).
    second = universe.sync_market_range(
        "2026-01-05",
        "2026-01-08",
        api_key="test-key",
        delay_seconds=0.0,
        sync_splits=False,
    )
    assert second["requests_used"] == 0
    assert second["skipped_existing"] == 4

    # Full history up to 2026-01-07 adjusts pre-split bars by 0.1x price and 10x volume.
    full = universe.load_market_history("NVDA")
    assert list(full["Close"]) == pytest.approx([100.0, 102.0, 104.0])
    assert list(full["Volume"]) == pytest.approx([10_000_000.0, 10_000_000.0, 10_000_000.0])
    assert (full["PriceMode"] == "adjusted").all()

    # Causal cutoff BEFORE the split must NOT apply the future 2026-01-07 split!
    before_split = universe.load_market_history("NVDA", end_date="2026-01-06")
    assert list(before_split["Close"]) == pytest.approx([1000.0, 1020.0])


def test_sync_retries_transient_timeout(tmp_path, monkeypatch) -> None:
    db_path = tmp_path / "us_daily.sqlite"
    monkeypatch.setattr(config, "MARKET_DB_FILE", db_path)
    attempts = {"n": 0}

    def flaky_grouped(day: str, api_key: str | None = None, **kwargs):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise TimeoutError("simulated read timeout")
        return [{"T": "SPY", "o": 500.0, "h": 505.0, "l": 498.0, "c": 502.0, "v": 10_000_000.0}]

    monkeypatch.setattr(universe, "fetch_grouped_daily_from_massive", flaky_grouped)
    monkeypatch.setattr(universe.time, "sleep", lambda _: None)

    result = universe.sync_market_range(
        "2026-01-05",
        "2026-01-05",
        api_key="test-key",
        delay_seconds=0.0,
        sync_splits=False,
    )
    assert attempts["n"] == 2
    assert result["fetched_sessions"] == 1
    assert result["bars_written"] == 1


def test_cross_sectional_rs_and_market_universe_setup_ranking(cached_data, tmp_path, monkeypatch) -> None:
    db_path = tmp_path / "us_daily.sqlite"
    monkeypatch.setattr(config, "MARKET_DB_FILE", db_path)

    dates = [d.strftime("%Y-%m-%d") for d in pd.bdate_range("2025-01-02", periods=270)]
    spy_c = np.linspace(500.0, 560.0, len(dates))
    # LEADER: strong uptrend + clean short base near highs + 2-for-1 split mid-year (raw prices unadjusted)
    leader_adj = np.r_[
        np.linspace(40.0, 98.0, 259),
        [100.0, 97.0, 94.0, 96.0, 98.0, 96.0, 97.0, 99.0, 98.0, 99.0, 99.2],
    ]
    split_idx = 200
    leader_raw = leader_adj.copy()
    leader_raw[:split_idx] *= 2.0
    leader_vol = np.r_[np.full(259, 1_500_000.0), np.full(11, 450_000.0)]
    leader_vol[:split_idx] /= 2.0

    mid_c = np.linspace(60.0, 68.0, len(dates))
    laggard_c = np.linspace(100.0, 65.0, len(dates))

    for idx, day in enumerate(dates):
        universe.save_grouped_daily(
            day,
            [
                {
                    "T": "SPY",
                    "o": spy_c[idx],
                    "h": spy_c[idx] * 1.003,
                    "l": spy_c[idx] * 0.997,
                    "c": spy_c[idx],
                    "v": 50_000_000.0,
                },
                {
                    "T": "LEAD",
                    "o": leader_raw[idx],
                    "h": leader_raw[idx] * 1.003,
                    "l": leader_raw[idx] * 0.997,
                    "c": leader_raw[idx],
                    "v": leader_vol[idx],
                },
                {
                    "T": "MID",
                    "o": mid_c[idx],
                    "h": mid_c[idx] * 1.003,
                    "l": mid_c[idx] * 0.997,
                    "c": mid_c[idx],
                    "v": 1_000_000.0,
                },
                {
                    "T": "LAG",
                    "o": laggard_c[idx],
                    "h": laggard_c[idx] * 1.003,
                    "l": laggard_c[idx] * 0.997,
                    "c": laggard_c[idx],
                    "v": 1_000_000.0,
                },
            ],
            db_path=db_path,
        )
    universe.save_splits(
        [{"ticker": "LEAD", "execution_date": dates[split_idx], "split_from": 1, "split_to": 2}],
        db_path=db_path,
    )

    target, ratings = universe.compute_market_rs_ratings(db_path=db_path)
    assert target == dates[-1]
    assert ratings["LEAD"]["rs_rating"] == 99
    assert ratings["LAG"]["rs_rating"] == 1
    assert ratings["LEAD"]["rs_rating"] > ratings["MID"]["rs_rating"] > ratings["LAG"]["rs_rating"]

    rankings = setup_queries.get_setup_rankings(universe="market", limit=10)
    assert rankings["universe_source"] == "market"
    assert rankings["as_of_session"] == dates[-1]
    assert rankings["market_rs_universe_size"] == 4
    assert rankings["items"][0]["symbol"] == "LEAD"
    assert rankings["items"][0]["rs_rating"] == 99

    # LEAD is NOT in Tiingo CSV cache, yet get_setup_report transparently falls back to SQLite!
    report = setup_queries.get_setup_report("LEAD")
    assert report["symbol"] == "LEAD"
    assert report["as_of_session"] == dates[-1]
    assert report["rs_rating"] == 99
    assert report["score"] is not None and report["score"] > 50

    # Market breadth computes allMarket, sp500, and ndx100 layers causally.
    breadth = universe.get_cached_market_breadth(dates[-1], db_path=db_path)
    assert breadth is not None
    assert breadth["as_of_session"] == dates[-1]
    assert breadth["allMarket"]["count"] == 4
    assert breadth["allMarket"]["aboveMA50Pct"] == pytest.approx(0.75)
    assert breadth["allMarket"]["aboveMA50Delta5d"] is not None

    # Repeat rankings call hits process cache and produces identical results.
    cached_rankings = setup_queries.get_setup_rankings(universe="market", limit=10)
    assert cached_rankings["items"] == rankings["items"]

    # Saved index constituent lists exist and have sensible sizes.
    assert len(universe.load_index_constituents("sp500")) >= 480
    assert len(universe.load_index_constituents("ndx100")) >= 90
