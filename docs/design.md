# TrendDeck Design Notes

## Overview

TrendDeck is a cache-first US stock trend analysis engine, trade review viewer, and Streamable HTTP MCP service.

Primary goals:

- offline-capable analysis and full-market setup scanning from local cached data
- controlled online refresh against rate-limited APIs
- structured technical, setup, price-volume, and stop evidence exposed to AI agents via MCP
- in-memory annotated PNG setup charts for visual verification (`trenddeck/setups/chart.py`)
- lightweight standalone web page for IBKR trade review statistics (`/` and `/review`)

Current runtime shape:

- backend: `FastAPI`
- agent access: Streamable HTTP MCP at `/mcp`; see [MCP setup and Hermes configuration](mcp.md)
- static setup charts: in-memory `matplotlib` PNG rendering (`include_chart=true` on MCP/HTTP setup report)
- web UI: standalone read-only trade review page (`trenddeck/web/review.{html,js,css}`) served at `/` and `/review`
- primary EOD market data: `Massive (Polygon.io) Grouped Daily -> local SQLite (local/market/us_daily.sqlite)`
- on-demand refresh & live quote fallback: `Tiingo` (`refresh=true` / `scripts/refresh-cache.py` -> Git-ignored `data/stock/*_3y_history.csv`; `get_realtime_quote` -> Consolidated/IEX)

## Data Source Strategy

### Primary EOD Store (Massive SQLite)

The primary source of truth for daily US-equity OHLCV history is the Git-ignored SQLite database `local/market/us_daily.sqlite` (managed by `trenddeck/universe.py` and `scripts/sync-market-massive.py`):

- stores ~2 years of immutable raw unadjusted Grouped Daily bars (`include_otc=false`) for ~11,000+ US stocks, ADRs, and ETFs, plus stock splits (`/v3/reference/splits`) and reference ticker metadata (`/v3/reference/tickers`)
- splits are applied causally up to the requested `as_of` cutoff date on read (note: split-adjusted price basis, excluding cash dividends / ETF distributions)
- powers 1–99 cross-sectional US-market RS Rating, 3-layer market breadth (`allMarket` / `sp500` / `ndx100`), 21-ETF sector leadership, and `universe="market" | "sp500" | "ndx100"` setup scans (`universe="market"` scores the top 300 liquid CS/ADRC/non-leveraged ETFs by RS ≥ 70 for `base`, or top 300 by 20-day dollar volume for `pullback`, excluding buyout flatliners)

### On-Demand Fallback & Live Quotes (Tiingo)

- normal reads (`refresh=false`) read local Massive SQLite first and fall back to local CSV under `data/stock/*_3y_history.csv` (Git-ignored) when a symbol is absent (e.g. OTC ADRs) or when SQLite is not initialized
- explicit `refresh=true` (MCP `get_symbol_report`) or `scripts/refresh-cache.py` fetches adjusted daily history on demand from Tiingo into the local CSV cache (`trenddeck/market.py`)
- `get_realtime_quote` always calls Tiingo Consolidated Equity Beta (falling back to IEX) and never writes local caches

## Symbol Normalization

Rules:

- uppercase everything
- whitespace and `.` become `-`
- repeated `-` collapse to one

Examples:

- `brk b` -> `BRK-B`
- `BRK.B` -> `BRK-B`
- ` msft ` -> `MSFT`

Reason:

- Tiingo commonly expects dash-separated share class symbols
- consistent normalization prevents cache and watchlist mismatches

## Server Storage Model

All persistent state lives on disk under `data/trade/` (or `TRENDDECK_DATA_DIR/trade/`):

- `watchlist.json`: saved watchlist symbols and custom groups (managed via MCP `add_watchlist_symbol` / `remove_watchlist_symbol`)
- `notes.json`: optional symbol notes and manual holding metadata (`isHolding`, `costBasis`, `shares`) read by MCP reports
- `alerts.json` & `alerts_snapshot.json`: Git-ignored server-generated alert log and comparison baseline
- `trades.json` & `ledger.json`: IBKR-imported closed trades and account income/fee ledger powering `/review`

## Trend Template & Indicator Logic

The trend template uses base checks `1-8`:

- trend `8` uses a local relative-to-SPY performance score alongside the cross-sectional Massive RS Rating
- benchmark is `SPY`
- the proxy aligns stock and benchmark closes by trading date, then compares weighted excess returns over `63`, `126`, `189`, and `252` trading days
- weights are `40%`, `20%`, `20%`, and `20%`, so the latest quarter has the largest influence
- formula: `clip(50 + 100 * weighted_excess_return, 1, 99)`
- trend `8` passes at `60`, which means about `+10%` weighted excess return versus SPY
- practical interpretation: `70` means about `+20%` weighted excess return versus SPY, `80` about `+30%`, and `90` about `+40%`

Indicator implementation notes:

- the breakout follow-through checks MA20 support, at least `3/4` or `6/8` up days after a breakout, consecutive lower lows, and upper-half closes versus lower-half closes
- `7/8` or `8/8` up days are called out as stronger institutional-accumulation behavior, while the pass threshold remains `6/8`
- three or more consecutive lower lows trigger attention even without expanding volume; sequentially rising volume raises the stated severity
- MVP requires at least `12/15` up days, a `20%` 15-day gain, and `1.25x` recent-versus-prior average volume

## Alerts Logic

Alerts are server-generated and summary-based:

- evaluated locally during daily sync (`scripts/sync-market-massive.py --evaluate-alerts`) or manual cache refresh
- comparison uses `data/trade/alerts_snapshot.json`
- the first evaluation establishes a baseline without emitting historical alerts

Alert types:

- newly satisfied full trend template
- no longer satisfies full trend template
- latest daily close changed at least `+/-5%`
- latest five-session close return reached at least `+/-8%`
- latest close crossed above or below its `50` day moving average
- latest volume reached at least `150%` or at most `50%` of its `50` day average
- latest close reaches recent `6` month closing high
- latest close reaches recent `6` month closing low

Storage behavior:

- alerts are appended to `data/trade/alerts.json`
- same-symbol, same-message alerts are deduplicated within a calendar day

## Trade Review Page

`/` and `/review` serve the standalone review page (`trenddeck/web/review.html`):

- reads only `GET /api/trades` and `GET /api/review/ledger`
- renders date-range filtered KPIs, closed-trade PnL timeline, return distribution histogram, largest wins/losses, and IBKR dividend/interest/fee breakdown
- trade data is imported offline via `scripts/import-ibkr.py`; the web page is strictly read-only
