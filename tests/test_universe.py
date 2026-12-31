from __future__ import annotations

from pathlib import Path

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


def test_leveraged_etf_detection_and_market_candidate_filtering(tmp_path: Path) -> None:
    # Verify leveraged/inverse ETF classifier keeps normal ETFs and blocks leveraged/inverse ones.
    assert universe.is_leveraged_or_inverse_etf("Direxion Daily Semiconductor Bull 3X Shares", "ETF") is True
    assert universe.is_leveraged_or_inverse_etf("ProShares UltraPro QQQ", "ETF") is True
    assert universe.is_leveraged_or_inverse_etf("ProShares Short QQQ", "ETF") is True
    assert universe.is_leveraged_or_inverse_etf("GraniteShares 2x Long NVDA Daily ETF", "ETF") is True
    assert universe.is_leveraged_or_inverse_etf("ProShares UltraShort QQQ", "ETF") is True
    assert universe.is_leveraged_or_inverse_etf("VanEck Semiconductor ETF", "ETF") is False
    assert universe.is_leveraged_or_inverse_etf("Vanguard Short-Term Treasury ETF", "ETF") is False
    assert universe.is_leveraged_or_inverse_etf("JPMorgan Ultra-Short Income ETF", "ETF") is False
    assert universe.is_leveraged_or_inverse_etf("2X Corp", "CS") is False

    db_path = tmp_path / "filter.sqlite"
    dates = [d.strftime("%Y-%m-%d") for d in pd.bdate_range("2025-01-02", periods=260)]
    for i, day in enumerate(dates):
        normal_close = 100.0 + i * 0.6
        # M&A buyout stock: surged earlier so high RS, then pinned dead-flat around 250 for last 20 sessions.
        buyout_close = 100.0 + i * 0.7 if i < 240 else 250.0 + (i % 2) * 0.05
        buyout_spread = 0.002 if i >= 240 else 0.015
        rows = [
            {"T": "SPY", "o": 100.0 + i * 0.1, "h": 101.0 + i * 0.1, "l": 99.0 + i * 0.1, "c": 100.0 + i * 0.1, "v": 2_000_000},
            {"T": "NVDA", "o": normal_close, "h": normal_close * 1.015, "l": normal_close * 0.985, "c": normal_close, "v": 1_500_000},
            {"T": "ASML", "o": normal_close, "h": normal_close * 1.015, "l": normal_close * 0.985, "c": normal_close, "v": 1_500_000},
            {"T": "SMH", "o": normal_close, "h": normal_close * 1.015, "l": normal_close * 0.985, "c": normal_close, "v": 1_500_000},
            {"T": "SOXL", "o": normal_close * 1.2, "h": normal_close * 1.23, "l": normal_close * 1.17, "c": normal_close * 1.2, "v": 2_000_000},
            {"T": "PREF", "o": normal_close, "h": normal_close * 1.015, "l": normal_close * 0.985, "c": normal_close, "v": 1_500_000},
            {
                "T": "MNA",
                "o": buyout_close,
                "h": buyout_close * (1 + buyout_spread),
                "l": buyout_close * (1 - buyout_spread),
                "c": buyout_close,
                "v": 1_500_000,
            },
        ]
        universe.save_grouped_daily(day, rows, db_path=db_path)

    universe.save_tickers(
        [
            {"ticker": "NVDA", "name": "NVIDIA Corp", "type": "CS", "primary_exchange": "XNAS"},
            {"ticker": "ASML", "name": "ASML Holding N.V.", "type": "ADRC", "primary_exchange": "XNAS"},
            {"ticker": "SMH", "name": "VanEck Semiconductor ETF", "type": "ETF", "primary_exchange": "XNAS"},
            {"ticker": "SOXL", "name": "Direxion Daily Semiconductor Bull 3X Shares", "type": "ETF", "primary_exchange": "ARCX"},
            {"ticker": "PREF", "name": "Some Preferred Stock", "type": "PFD", "primary_exchange": "XNYS"},
            {"ticker": "MNA", "name": "Acquired Target Inc.", "type": "CS", "primary_exchange": "XNYS"},
        ],
        db_path=db_path,
    )

    _, candidates, _ = universe.select_market_scan_candidates(dates[-1], min_rs_rating=1, db_path=db_path)
    assert "NVDA" in candidates
    assert "ASML" in candidates
    assert "SMH" in candidates
    assert "SOXL" not in candidates
    assert "PREF" not in candidates
    assert "MNA" not in candidates

    # RS percentile distribution uses pure CS+ADRC equities only:
    # SOXL (leveraged ETF with higher return than NVDA/ASML) must NOT push NVDA/ASML down from 99,
    # while SMH (normal ETF) still gets mapped to a valid 1-99 rating against the equity distribution.
    _, ratings = universe.compute_market_rs_ratings(dates[-1], db_path=db_path)
    assert ratings["NVDA"]["rs_benchmark_member"] is True
    assert ratings["ASML"]["rs_benchmark_member"] is True
    assert ratings["SMH"]["rs_benchmark_member"] is False
    assert ratings["SOXL"]["rs_benchmark_member"] is False
    assert ratings["NVDA"]["rs_rating"] >= 66  # top among the 3 CS/ADRC equities (NVDA, ASML, MNA)
    assert 1 <= ratings["SMH"]["rs_rating"] <= 99


def test_sync_default_end_date_and_empty_recent_session_guard(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import importlib.util

    spec = importlib.util.spec_from_file_location("sync_market_massive", Path("scripts/sync-market-massive.py"))
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    # Winter EST (UTC-5): 2026-12-04 07:00 CST = 2026-12-03 18:00 ET (< 20:15 ET) -> 2026-12-02
    assert mod._default_end_date(pd.Timestamp("2026-12-04 07:00:00", tz="Asia/Shanghai")) == "2026-12-02"
    # Winter EST: 2026-12-04 09:20 CST = 2026-12-03 20:20 ET (>= 20:15 ET) -> 2026-12-03
    assert mod._default_end_date(pd.Timestamp("2026-12-04 09:20:00", tz="Asia/Shanghai")) == "2026-12-03"
    # Summer EDT (UTC-4): 2026-07-07 09:20 CST = 2026-07-06 21:20 ET (>= 20:15 ET) -> 2026-07-06
    assert mod._default_end_date(pd.Timestamp("2026-07-07 09:20:00", tz="Asia/Shanghai")) == "2026-07-06"
    # Weekend: Saturday 2026-12-05 15:00 ET -> Friday 2026-12-04
    assert mod._default_end_date(pd.Timestamp("2026-12-05 15:00:00", tz="America/New_York")) == "2026-12-04"

    # Empty response for a freshly closed session must NOT be locked into sessions as bar_count=0.
    db_path = tmp_path / "recent_empty.sqlite"
    today_et = pd.Timestamp.now(tz="America/New_York").strftime("%Y-%m-%d")
    monkeypatch.setattr(universe, "fetch_grouped_daily_from_massive", lambda day, key: [])
    res = universe.sync_market_range(
        today_et,
        today_et,
        api_key="dummy",
        db_path=db_path,
        delay_seconds=0.0,
        sync_splits=False,
    )
    assert res["holidays_recorded"] == 0
    assert universe.list_trading_sessions(db_path=db_path) == []
    with universe._connect(db_path, read_only=True) as conn:
        assert conn.execute("SELECT COUNT(*) FROM sessions WHERE session_date = ?", (today_et,)).fetchone()[0] == 0


def test_load_index_constituents_prefers_local_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    local_dir = tmp_path / "universes"
    monkeypatch.setattr(config, "LOCAL_UNIVERSES_DIR", local_dir)

    # Without local override, falls back to bundled package resources.
    bundled = universe.load_index_constituents("ndx100")
    assert len(bundled) >= 90

    # With local override present, reads from local/market/universes instead.
    local_dir.mkdir(parents=True, exist_ok=True)
    (local_dir / "ndx100.json").write_text(
        '{"index":"NDX100","symbols":["NVDA","brk.b","INVALID.WS"]}\n',
        encoding="utf-8",
    )
    assert universe.load_index_constituents("ndx100") == ["NVDA", "BRK-B"]
    # Other index still falls back to bundled resources.
    assert len(universe.load_index_constituents("sp500")) >= 480
