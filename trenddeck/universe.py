"""Local US-equity daily bar store powered by Massive (formerly Polygon.io) Grouped Daily.

Raw unadjusted daily OHLCV bars are immutable once fetched and stored in SQLite under
local/market/us_daily.sqlite (gitignored). Stock splits are stored separately and
applied causally up to the requested cutoff date on read, so split events never require
redownloading historical bars.
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from trenddeck import config, market

VALID_US_TICKER_RE = re.compile(r"^[A-Z]{1,5}(?:-[A-Z])?$")
UNIVERSES_DIR = config.PACKAGE_ROOT / "resources" / "universes"
ALLOWED_MARKET_ASSET_TYPES = frozenset({"CS", "ADRC", "ETF"})
EQUITY_RS_BENCHMARK_TYPES = frozenset({"CS", "ADRC"})

_LEVERAGED_INVERSE_ETF_RE = re.compile(
    r"(?:"
    r"(?:^|[\s(\-])[-+]?(?:1\.25|1\.5|1\.75|2|2\.5|3|4)x(?:$|[\s)\-,/])"
    r"|\b(?:leveraged|inverse|ultrapro|proshares\s+ultra|proshares\s+short"
    r"|direxion\s+daily|graniteshares\s+\d+(?:\.\d+)?x|t-rex\s+\d+(?:\.\d+)?x"
    r"|defiance\s+daily\s+target|tradr\s+\d+(?:\.\d+)?x|leverage\s+shares)\b"
    r"|\bultrashort\b(?!\s+(?:bond|income|treasury|municipal|fixed|cash|duration))"
    r"|\bdaily\s+(?:bull|bear)\b"
    r"|\b(?:bull|bear)\s+(?:1\.5x|2x|3x|shares)\b"
    r"|\b(?:1x|2x|3x)\s+(?:short|long|bull|bear)\b"
    r"|\bshort\s+(?:s&p|qqq|nasdaq|dow|russell|bitcoin|ether|innovation|semiconductor|20\+|7-10)\b"
    r")",
    re.IGNORECASE,
)

_rs_cache: dict[tuple[Any, ...], tuple[str, dict[str, dict[str, float | int]], np.ndarray]] = {}
_breadth_cache: dict[tuple[Any, ...], dict[str, Any]] = {}
_ticker_meta_cache: dict[tuple[str, int], dict[str, dict[str, Any]]] = {}


def is_leveraged_or_inverse_etf(name: str, asset_type: str) -> bool:
    """Return True when a ticker is a leveraged or inverse ETF (excluding normal ETFs)."""
    if str(asset_type or "").strip().upper() != "ETF":
        return False
    return bool(_LEVERAGED_INVERSE_ETF_RE.search(str(name or "")))


def clear_market_caches() -> None:
    _rs_cache.clear()
    _breadth_cache.clear()
    _ticker_meta_cache.clear()


def _db_mtime_ns(path: Path) -> int:
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return 0


def load_index_constituents(name: str) -> list[str]:
    """Load saved constituent tickers for 'sp500' or 'ndx100'.

    Prefers locally refreshed lists under local/market/universes/ when present,
    falling back to the bundled package resources.
    """
    key = name.strip().lower()
    if key not in {"sp500", "ndx100"}:
        raise ValueError("Index universe must be sp500 or ndx100")
    local_path = config.LOCAL_UNIVERSES_DIR / f"{key}.json"
    path = local_path if local_path.exists() else UNIVERSES_DIR / f"{key}.json"
    if not path.exists():
        return []
    payload = json.loads(path.read_text(encoding="utf-8"))
    raw = payload.get("symbols", []) if isinstance(payload, dict) else []
    return [sym for item in raw if (sym := normalize_massive_ticker(str(item)))]


def get_market_db_path() -> Path:
    return config.MARKET_DB_FILE


def get_massive_api_key() -> str:
    for name in ("MASSIVE_API_KEY", "POLYGON_API_KEY"):
        value = market.get_secret(name)
        if value:
            return value
    return ""


def normalize_massive_ticker(raw: str) -> str | None:
    symbol = str(raw or "").strip().upper().replace(".", "-")
    if not VALID_US_TICKER_RE.fullmatch(symbol):
        return None
    return symbol


def _connect(db_path: Path | None = None, *, read_only: bool = False) -> sqlite3.Connection:
    path = db_path or get_market_db_path()
    if read_only:
        if not path.exists():
            raise FileNotFoundError(str(path))
        conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=30)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(path), timeout=30)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        _init_schema(conn)
    return conn


def _init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS sessions (
            session_date TEXT PRIMARY KEY,
            bar_count INTEGER NOT NULL,
            fetched_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS daily_bars (
            symbol TEXT NOT NULL,
            session_date TEXT NOT NULL,
            open REAL NOT NULL,
            high REAL NOT NULL,
            low REAL NOT NULL,
            close REAL NOT NULL,
            volume REAL NOT NULL,
            PRIMARY KEY (symbol, session_date)
        ) WITHOUT ROWID;
        CREATE INDEX IF NOT EXISTS idx_daily_bars_date ON daily_bars (session_date);
        CREATE TABLE IF NOT EXISTS splits (
            symbol TEXT NOT NULL,
            execution_date TEXT NOT NULL,
            split_from REAL NOT NULL,
            split_to REAL NOT NULL,
            PRIMARY KEY (symbol, execution_date)
        ) WITHOUT ROWID;
        CREATE TABLE IF NOT EXISTS tickers (
            symbol TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            asset_type TEXT NOT NULL,
            primary_exchange TEXT NOT NULL DEFAULT '',
            is_leveraged_etf INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL
        ) WITHOUT ROWID;
        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        """
    )


def fetch_grouped_daily_from_massive(
    session_date: str,
    api_key: str | None = None,
    *,
    base_url: str | None = None,
) -> list[dict[str, Any]]:
    """Fetch one day's raw unadjusted US-equity grouped daily bars (1 HTTP call)."""
    key = (api_key or get_massive_api_key()).strip()
    if not key:
        raise ValueError("未配置 MASSIVE_API_KEY（或 POLYGON_API_KEY）。")
    root = (base_url or config.MASSIVE_API_BASE_URL).rstrip("/")
    response = market.get_session().get(
        f"{root}/v2/aggs/grouped/locale/us/market/stocks/{session_date}",
        params={"adjusted": "false", "include_otc": "false"},
        headers={"Authorization": f"Bearer {key}"},
        timeout=90,
    )
    if response.status_code in (401, 403):
        raise ValueError("Massive API key 无效或当前账户无权限访问 Grouped Daily 接口。")
    if response.status_code == 429:
        retry_after = str(response.headers.get("Retry-After", "")).strip()
        hint = f"，Retry-After: {retry_after}" if retry_after else ""
        raise market.MarketDataRateLimitError(f"Massive API 限流: HTTP 429{hint}。")
    if response.status_code == 404:
        return []
    if response.status_code >= 500:
        raise ConnectionError(f"Massive Grouped Daily 服务端临时错误: HTTP {response.status_code}")
    if response.status_code >= 400:
        raise ValueError(f"Massive Grouped Daily 请求失败: HTTP {response.status_code}")

    payload = response.json()
    if not isinstance(payload, dict):
        raise ValueError("Massive Grouped Daily 返回了无效 JSON。")
    results = payload.get("results") or []
    return results if isinstance(results, list) else []


def fetch_splits_from_massive(
    start_date: str,
    end_date: str,
    api_key: str | None = None,
    *,
    base_url: str | None = None,
    delay_seconds: float = 0.0,
) -> list[dict[str, Any]]:
    """Fetch US stock split events in [start_date, end_date], following pagination."""
    key = (api_key or get_massive_api_key()).strip()
    if not key:
        raise ValueError("未配置 MASSIVE_API_KEY（或 POLYGON_API_KEY）。")
    root = (base_url or config.MASSIVE_API_BASE_URL).rstrip("/")
    url: str | None = f"{root}/v3/reference/splits"
    params: dict[str, str] | None = {
        "execution_date.gte": start_date,
        "execution_date.lte": end_date,
        "limit": "1000",
    }
    headers = {"Authorization": f"Bearer {key}"}
    collected: list[dict[str, Any]] = []
    page = 0
    while url:
        if page > 0 and delay_seconds > 0:
            time.sleep(delay_seconds)
        response = _request_with_retries(
            lambda u=url, p=params: market.get_session().get(u, params=p, headers=headers, timeout=90),
            delay_seconds=delay_seconds,
        )
        if response.status_code in (401, 403):
            raise ValueError("Massive API key 无效或当前账户无权限访问 Splits 接口。")
        if response.status_code == 429:
            retry_after = str(response.headers.get("Retry-After", "")).strip()
            hint = f"，Retry-After: {retry_after}" if retry_after else ""
            raise market.MarketDataRateLimitError(f"Massive Splits API 限流: HTTP 429{hint}。")
        if response.status_code >= 400:
            raise ValueError(f"Massive Splits 请求失败: HTTP {response.status_code}")
        payload = response.json()
        if not isinstance(payload, dict):
            break
        results = payload.get("results") or []
        if isinstance(results, list):
            collected.extend(item for item in results if isinstance(item, dict))
        next_url = str(payload.get("next_url") or "").strip()
        url = next_url or None
        params = None
        page += 1
    return collected


def fetch_tickers_from_massive(
    api_key: str | None = None,
    *,
    base_url: str | None = None,
    delay_seconds: float = 12.5,
    progress: Callable[[str], None] | None = None,
) -> list[dict[str, Any]]:
    """Fetch active US stock/ADR/ETF reference metadata from Massive (/v3/reference/tickers)."""
    key = (api_key or get_massive_api_key()).strip()
    if not key:
        raise ValueError("未配置 MASSIVE_API_KEY（或 POLYGON_API_KEY）。")
    root = (base_url or config.MASSIVE_API_BASE_URL).rstrip("/")
    url: str | None = f"{root}/v3/reference/tickers"
    params: dict[str, str] | None = {
        "market": "stocks",
        "active": "true",
        "limit": "1000",
    }
    headers = {"Authorization": f"Bearer {key}"}
    collected: list[dict[str, Any]] = []
    page = 0
    while url:
        if page > 0 and delay_seconds > 0:
            time.sleep(delay_seconds)
        response = _request_with_retries(
            lambda u=url, p=params: market.get_session().get(u, params=p, headers=headers, timeout=90),
            delay_seconds=delay_seconds,
            label=f"tickers page {page + 1}",
            progress=progress,
        )
        if response.status_code in (401, 403):
            raise ValueError("Massive API key 无效或当前账户无权限访问 Tickers 接口。")
        if response.status_code == 429:
            retry_after = str(response.headers.get("Retry-After", "")).strip()
            hint = f"，Retry-After: {retry_after}" if retry_after else ""
            raise market.MarketDataRateLimitError(f"Massive Tickers API 限流: HTTP 429{hint}。")
        if response.status_code >= 400:
            raise ValueError(f"Massive Tickers 请求失败: HTTP {response.status_code}")
        payload = response.json()
        if not isinstance(payload, dict):
            break
        results = payload.get("results") or []
        if isinstance(results, list):
            collected.extend(item for item in results if isinstance(item, dict))
        if progress:
            progress(f"tickers page {page + 1}: +{len(results)} (total {len(collected)})")
        next_url = str(payload.get("next_url") or "").strip()
        url = next_url or None
        params = None
        page += 1
    return collected


def save_tickers(
    raw_tickers: list[dict[str, Any]],
    *,
    db_path: Path | None = None,
) -> int:
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    rows: list[tuple[Any, ...]] = []
    for item in raw_tickers:
        symbol = normalize_massive_ticker(item.get("ticker", ""))
        if not symbol:
            continue
        name = str(item.get("name") or "").strip()
        asset_type = str(item.get("type") or "").strip().upper()
        primary_exchange = str(item.get("primary_exchange") or "").strip().upper()
        leveraged = 1 if is_leveraged_or_inverse_etf(name, asset_type) else 0
        rows.append((symbol, name, asset_type, primary_exchange, leveraged, now))
    with _connect(db_path) as conn:
        if rows:
            conn.executemany(
                """
                INSERT OR REPLACE INTO tickers
                    (symbol, name, asset_type, primary_exchange, is_leveraged_etf, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                rows,
            )
            conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('tickers_synced_at', ?)",
                (now,),
            )
    clear_market_caches()
    return len(rows)


def sync_tickers(
    *,
    api_key: str | None = None,
    db_path: Path | None = None,
    delay_seconds: float = 12.5,
    max_age_days: int | None = None,
    progress: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Sync Massive active US ticker reference metadata, optionally skipping if fresh."""
    path = db_path or get_market_db_path()
    if max_age_days is not None and path.exists():
        status = get_market_store_status(path)
        synced_at = status.get("tickers_synced_at")
        if synced_at and status.get("tickers_count", 0) > 0:
            try:
                age_days = (datetime.now(timezone.utc) - datetime.fromisoformat(synced_at)).total_seconds() / 86400.0
                if age_days < max_age_days:
                    return {
                        "skipped": True,
                        "reason": f"tickers synced {age_days:.1f}d ago (< {max_age_days}d)",
                        "tickers_count": status["tickers_count"],
                    }
            except ValueError:
                pass
    raw = fetch_tickers_from_massive(api_key=api_key, delay_seconds=delay_seconds, progress=progress)
    saved = save_tickers(raw, db_path=path)
    return {"skipped": False, "tickers_saved": saved}


def load_ticker_metadata(
    db_path: Path | None = None,
) -> dict[str, dict[str, Any]]:
    """Load cached ticker metadata (symbol -> {name, asset_type, is_leveraged_etf})."""
    path = db_path or get_market_db_path()
    if not path.exists():
        return {}
    cache_key = (str(path), _db_mtime_ns(path))
    cached = _ticker_meta_cache.get(cache_key)
    if cached is not None:
        return cached
    try:
        with _connect(path, read_only=True) as conn:
            has_table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='tickers'"
            ).fetchone()
            if not has_table:
                return {}
            rows = conn.execute(
                "SELECT symbol, name, asset_type, primary_exchange, is_leveraged_etf FROM tickers"
            ).fetchall()
    except sqlite3.Error:
        return {}
    meta = {
        str(sym): {
            "name": str(name or ""),
            "asset_type": str(asset_type or ""),
            "primary_exchange": str(exchange or ""),
            "is_leveraged_etf": bool(leveraged),
        }
        for sym, name, asset_type, exchange, leveraged in rows
    }
    if len(_ticker_meta_cache) > 4:
        _ticker_meta_cache.clear()
    _ticker_meta_cache[cache_key] = meta
    return meta


def _request_with_retries(
    fn: Callable[[], Any],
    *,
    delay_seconds: float = 12.5,
    max_retries: int = 4,
    label: str = "Massive request",
    progress: Callable[[str], None] | None = None,
) -> Any:
    """Retry transient network timeouts, connection resets, 5xx and 429 errors."""
    for attempt in range(max_retries + 1):
        try:
            return fn()
        except market.MarketDataRateLimitError as exc:
            if attempt >= max_retries:
                raise
            wait = max(delay_seconds, 60.0)
            if progress:
                progress(f"{label}: {exc} retrying in {wait:.0f}s ({attempt + 1}/{max_retries})")
            time.sleep(wait)
        except ValueError:
            raise
        except Exception as exc:
            if attempt >= max_retries:
                raise
            wait = min(120.0, max(delay_seconds, 10.0) * (attempt + 1))
            if progress:
                progress(
                    f"{label}: transient {type(exc).__name__} ({exc}); retrying in {wait:.0f}s ({attempt + 1}/{max_retries})"
                )
            time.sleep(wait)


def _clean_grouped_rows(session_date: str, raw_rows: list[dict[str, Any]]) -> list[tuple[Any, ...]]:
    rows: list[tuple[Any, ...]] = []
    for item in raw_rows:
        symbol = normalize_massive_ticker(item.get("T", ""))
        if not symbol:
            continue
        try:
            o = float(item["o"])
            h = float(item["h"])
            lo = float(item["l"])
            c = float(item["c"])
            v = float(item["v"])
        except (KeyError, TypeError, ValueError):
            continue
        if not np.isfinite([o, h, lo, c, v]).all():
            continue
        if o <= 0 or h <= 0 or lo <= 0 or c <= 0 or v < 0:
            continue
        if h < max(o, c, lo) or lo > min(o, c, h):
            continue
        rows.append((symbol, session_date, o, h, lo, c, v))
    return rows


def save_grouped_daily(
    session_date: str,
    raw_rows: list[dict[str, Any]],
    *,
    db_path: Path | None = None,
    record_empty: bool = True,
) -> int:
    rows = _clean_grouped_rows(session_date, raw_rows)
    if not rows and not record_empty:
        return 0
    fetched_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with _connect(db_path) as conn:
        if rows:
            conn.executemany(
                """
                INSERT OR REPLACE INTO daily_bars (symbol, session_date, open, high, low, close, volume)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )
        conn.execute(
            """
            INSERT OR REPLACE INTO sessions (session_date, bar_count, fetched_at)
            VALUES (?, ?, ?)
            """,
            (session_date, len(rows), fetched_at),
        )
    return len(rows)


def save_splits(
    raw_splits: list[dict[str, Any]],
    *,
    db_path: Path | None = None,
) -> int:
    rows: list[tuple[Any, ...]] = []
    for item in raw_splits:
        symbol = normalize_massive_ticker(item.get("ticker", ""))
        execution_date = str(item.get("execution_date") or "").strip()[:10]
        if not symbol or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", execution_date):
            continue
        try:
            split_from = float(item["split_from"])
            split_to = float(item["split_to"])
        except (KeyError, TypeError, ValueError):
            continue
        if not np.isfinite([split_from, split_to]).all() or split_from <= 0 or split_to <= 0:
            continue
        rows.append((symbol, execution_date, split_from, split_to))
    with _connect(db_path) as conn:
        if rows:
            conn.executemany(
                """
                INSERT OR REPLACE INTO splits (symbol, execution_date, split_from, split_to)
                VALUES (?, ?, ?, ?)
                """,
                rows,
            )
    return len(rows)


def get_market_store_status(db_path: Path | None = None) -> dict[str, Any]:
    path = db_path or get_market_db_path()
    if not path.exists():
        return {
            "available": False,
            "path": str(path),
            "trading_sessions": 0,
            "earliest_session": None,
            "latest_session": None,
            "splits_count": 0,
            "tickers_count": 0,
            "tickers_synced_at": None,
        }
    with _connect(path, read_only=True) as conn:
        row = conn.execute(
            "SELECT COUNT(*), MIN(session_date), MAX(session_date) FROM sessions WHERE bar_count > 0"
        ).fetchone()
        splits_count = conn.execute("SELECT COUNT(*) FROM splits").fetchone()[0]
        has_tickers = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='tickers'"
        ).fetchone()
        tickers_count = conn.execute("SELECT COUNT(*) FROM tickers").fetchone()[0] if has_tickers else 0
        synced_row = conn.execute("SELECT value FROM meta WHERE key = 'tickers_synced_at'").fetchone()
    return {
        "available": bool(row and row[0] > 0),
        "path": str(path),
        "trading_sessions": int(row[0] or 0) if row else 0,
        "earliest_session": row[1] if row else None,
        "latest_session": row[2] if row else None,
        "splits_count": int(splits_count or 0),
        "tickers_count": int(tickers_count or 0),
        "tickers_synced_at": str(synced_row[0]) if synced_row else None,
    }


def list_trading_sessions(
    end_date: str | None = None,
    *,
    db_path: Path | None = None,
) -> list[str]:
    path = db_path or get_market_db_path()
    if not path.exists():
        return []
    with _connect(path, read_only=True) as conn:
        if end_date:
            rows = conn.execute(
                "SELECT session_date FROM sessions WHERE bar_count > 0 AND session_date <= ? ORDER BY session_date ASC",
                (end_date,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT session_date FROM sessions WHERE bar_count > 0 ORDER BY session_date ASC"
            ).fetchall()
    return [str(r[0]) for r in rows]


def load_market_history(
    symbol: str,
    end_date: str | None = None,
    *,
    db_path: Path | None = None,
) -> pd.DataFrame:
    """Load one symbol's history from the Massive SQLite store with causal split adjustment."""
    path = db_path or get_market_db_path()
    if not path.exists():
        return pd.DataFrame()
    normalized = normalize_massive_ticker(symbol)
    if not normalized:
        return pd.DataFrame()
    with _connect(path, read_only=True) as conn:
        if end_date:
            bars = conn.execute(
                """
                SELECT session_date, open, high, low, close, volume
                FROM daily_bars
                WHERE symbol = ? AND session_date <= ?
                ORDER BY session_date ASC
                """,
                (normalized, end_date),
            ).fetchall()
        else:
            bars = conn.execute(
                """
                SELECT session_date, open, high, low, close, volume
                FROM daily_bars
                WHERE symbol = ?
                ORDER BY session_date ASC
                """,
                (normalized,),
            ).fetchall()
        if not bars:
            return pd.DataFrame()
        cutoff = str(bars[-1][0])
        splits = conn.execute(
            """
            SELECT execution_date, split_from, split_to
            FROM splits
            WHERE symbol = ? AND execution_date <= ?
            ORDER BY execution_date ASC
            """,
            (normalized, cutoff),
        ).fetchall()

    frame = pd.DataFrame(bars, columns=["Date", "Open", "High", "Low", "Close", "Volume"])
    if splits:
        date_strings = frame["Date"].to_numpy(dtype=str)
        factor = np.ones(len(frame), dtype=float)
        for execution_date, split_from, split_to in splits:
            if split_from > 0 and split_to > 0:
                mask = date_strings < str(execution_date)
                factor[mask] *= float(split_from) / float(split_to)
        for col in ("Open", "High", "Low", "Close"):
            frame[col] = frame[col].to_numpy(dtype=float) * factor
        frame["Volume"] = frame["Volume"].to_numpy(dtype=float) / factor
    frame["Date"] = pd.to_datetime(frame["Date"]).dt.tz_localize(None)
    frame["PriceMode"] = "adjusted"
    return frame.reset_index(drop=True)


def sync_market_range(
    start_date: str,
    end_date: str,
    *,
    api_key: str | None = None,
    db_path: Path | None = None,
    delay_seconds: float = 12.5,
    max_requests: int | None = None,
    sync_splits: bool = True,
    progress: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Resumably sync business days in [start_date, end_date] (newest first) + splits."""
    key = (api_key or get_massive_api_key()).strip()
    if not key:
        raise ValueError("未配置 MASSIVE_API_KEY（或 POLYGON_API_KEY）。")
    path = db_path or get_market_db_path()
    with _connect(path) as conn:
        existing = {str(r[0]) for r in conn.execute("SELECT session_date FROM sessions").fetchall()}

    dates = [d.strftime("%Y-%m-%d") for d in pd.bdate_range(start_date, end_date)]
    pending = [d for d in reversed(dates) if d not in existing]

    requests_used = 0
    fetched_sessions = 0
    holidays = 0
    bars_written = 0
    # Only cache empty responses as holidays once the date is >1 day old in US/Eastern,
    # so a slightly delayed Massive EOD publication is never permanently skipped.
    holiday_cache_cutoff = (
        pd.Timestamp.now(tz="America/New_York").normalize() - pd.Timedelta(days=1)
    ).strftime("%Y-%m-%d")

    for day in pending:
        if max_requests is not None and requests_used >= max_requests:
            break
        if requests_used > 0 and delay_seconds > 0:
            time.sleep(delay_seconds)
        raw = _request_with_retries(
            lambda d=day: fetch_grouped_daily_from_massive(d, key),
            delay_seconds=delay_seconds,
            label=day,
            progress=progress,
        )
        requests_used += 1
        allow_empty_record = day < holiday_cache_cutoff
        count = save_grouped_daily(day, raw, db_path=path, record_empty=allow_empty_record)
        bars_written += count
        if count > 0:
            fetched_sessions += 1
        elif allow_empty_record:
            holidays += 1
        if progress:
            suffix = "" if (count > 0 or allow_empty_record) else " (not yet published; will retry)"
            progress(f"{day}: {count} bars saved{suffix} (requests={requests_used})")

    splits_saved = 0
    if sync_splits and (max_requests is None or requests_used < max_requests):
        if requests_used > 0 and delay_seconds > 0:
            time.sleep(delay_seconds)
        raw_splits = _request_with_retries(
            lambda: fetch_splits_from_massive(
                start_date,
                end_date,
                key,
                delay_seconds=delay_seconds,
            ),
            delay_seconds=delay_seconds,
            label="splits",
            progress=progress,
        )
        requests_used += 1
        splits_saved = save_splits(raw_splits, db_path=path)
        with _connect(path) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('last_splits_sync_end', ?)",
                (end_date,),
            )
        if progress:
            progress(f"Splits [{start_date}..{end_date}]: {splits_saved} events saved")

    return {
        "start_date": start_date,
        "end_date": end_date,
        "requests_used": requests_used,
        "fetched_sessions": fetched_sessions,
        "holidays_recorded": holidays,
        "skipped_existing": len(dates) - len(pending),
        "remaining_dates": max(0, len(pending) - fetched_sessions - holidays),
        "bars_written": bars_written,
        "splits_saved": splits_saved,
        "status": get_market_store_status(path),
    }


def _cumulative_split_factors(
    conn: sqlite3.Connection,
    cutoff_date: str,
) -> dict[str, list[tuple[str, float]]]:
    rows = conn.execute(
        """
        SELECT symbol, execution_date, split_from, split_to
        FROM splits
        WHERE execution_date <= ?
        ORDER BY execution_date ASC
        """,
        (cutoff_date,),
    ).fetchall()
    by_symbol: dict[str, list[tuple[str, float]]] = {}
    for symbol, execution_date, split_from, split_to in rows:
        if split_from > 0 and split_to > 0:
            by_symbol.setdefault(str(symbol), []).append(
                (str(execution_date), float(split_from) / float(split_to))
            )
    return by_symbol


def _split_factor_between(
    events: list[tuple[str, float]] | None,
    bar_date: str,
) -> float:
    if not events:
        return 1.0
    factor = 1.0
    for execution_date, ratio in events:
        if bar_date < execution_date:
            factor *= ratio
    return factor


def compute_market_rs_ratings(
    session_date: str | None = None,
    *,
    min_price: float = 5.0,
    min_dollar_volume: float = 10_000_000.0,
    db_path: Path | None = None,
) -> tuple[str, dict[str, dict[str, float | int]]]:
    """Compute cross-sectional IBD-style 1-99 RS percentiles across the local US market store."""
    path = db_path or get_market_db_path()
    sessions = list_trading_sessions(session_date, db_path=path)
    if len(sessions) < 253:
        raise ValueError(
            f"Local market store needs at least 253 trading sessions (currently {len(sessions)}). "
            "Run scripts/sync-market-massive.py first."
        )
    target = sessions[-1]
    checkpoints = {
        63: sessions[-64],
        126: sessions[-127],
        189: sessions[-190],
        252: sessions[-253],
    }
    vol_window_start = sessions[-20]
    needed_dates = [target, *checkpoints.values()]
    placeholders = ",".join("?" for _ in needed_dates)

    with _connect(path, read_only=True) as conn:
        splits_by_symbol = _cumulative_split_factors(conn, target)
        # Filter to liquid stocks over the latest 20 sessions (dollar volume is split-invariant).
        liquid_rows = conn.execute(
            """
            SELECT symbol, AVG(close * volume) AS avg_dv, COUNT(*) AS n
            FROM daily_bars
            WHERE session_date >= ? AND session_date <= ?
            GROUP BY symbol
            HAVING n >= 18 AND avg_dv >= ?
            """,
            (vol_window_start, target, float(min_dollar_volume)),
        ).fetchall()
        liquid_dv = {str(sym): float(dv) for sym, dv, _ in liquid_rows}
        if not liquid_dv:
            return target, {}

        price_rows = conn.execute(
            f"""
            SELECT symbol, session_date, close
            FROM daily_bars
            WHERE session_date IN ({placeholders})
            """,
            needed_dates,
        ).fetchall()

    prices_by_symbol: dict[str, dict[str, float]] = {}
    for symbol, day, close in price_rows:
        sym = str(symbol)
        if sym in liquid_dv:
            prices_by_symbol.setdefault(sym, {})[str(day)] = float(close)

    scored: list[tuple[str, float, float, float]] = []
    weights = ((63, 0.4), (126, 0.2), (189, 0.2), (252, 0.2))
    for sym, price_map in prices_by_symbol.items():
        latest_close = price_map.get(target)
        if latest_close is None or latest_close < min_price:
            continue
        events = splits_by_symbol.get(sym)
        weighted = 0.0
        complete = True
        for horizon, weight in weights:
            day = checkpoints[horizon]
            raw_base = price_map.get(day)
            if raw_base is None or raw_base <= 0:
                complete = False
                break
            adj_base = raw_base * _split_factor_between(events, day)
            if adj_base <= 0:
                complete = False
                break
            weighted += (latest_close / adj_base - 1.0) * weight
        if complete and np.isfinite(weighted):
            scored.append((sym, weighted, latest_close, liquid_dv[sym]))

    if not scored:
        return target, {}

    ticker_meta = load_ticker_metadata(db_path=path)
    if ticker_meta:
        equity_scored = [
            item
            for item in scored
            if (info := ticker_meta.get(item[0])) is not None
            and info["asset_type"] in EQUITY_RS_BENCHMARK_TYPES
        ]
    else:
        equity_scored = []
    if not equity_scored:
        equity_scored = list(scored)

    equity_scored.sort(key=lambda item: (item[1], item[0]))
    total_eq = len(equity_scored)
    eq_returns = np.array([item[1] for item in equity_scored], dtype=float)
    equity_symbols = {item[0] for item in equity_scored}

    ratings: dict[str, dict[str, float | int]] = {}
    for rank_idx, (sym, weighted, latest_close, dv) in enumerate(equity_scored):
        pct = 99 if total_eq == 1 else int(np.clip(np.floor(rank_idx / (total_eq - 1) * 98) + 1, 1, 99))
        ratings[sym] = {
            "rs_rating": pct,
            "weighted_return": round(float(weighted), 4),
            "close": round(float(latest_close), 4),
            "avg_dollar_volume_20": round(float(dv), 2),
            "rs_benchmark_member": True,
        }

    # Score non-benchmark instruments (e.g. normal ETFs) against the pure CS+ADRC equity distribution
    # so leveraged/inverse/bond ETFs never dilute stock RS percentiles.
    for sym, weighted, latest_close, dv in scored:
        if sym in equity_symbols:
            continue
        if total_eq == 1:
            pct = 99 if weighted >= eq_returns[0] else 1
        else:
            pos = int(np.searchsorted(eq_returns, weighted, side="right"))
            pct = int(np.clip(np.floor(pos / total_eq * 98) + 1, 1, 99))
        ratings[sym] = {
            "rs_rating": pct,
            "weighted_return": round(float(weighted), 4),
            "close": round(float(latest_close), 4),
            "avg_dollar_volume_20": round(float(dv), 2),
            "rs_benchmark_member": False,
        }
    return target, ratings


def get_cached_market_rs_ratings(
    session_date: str | None = None,
    *,
    min_price: float = 5.0,
    min_dollar_volume: float = 10_000_000.0,
    db_path: Path | None = None,
) -> tuple[str, dict[str, dict[str, float | int]], np.ndarray]:
    path = db_path or get_market_db_path()
    cache_key = (str(path), _db_mtime_ns(path), session_date, min_price, min_dollar_volume)
    cached = _rs_cache.get(cache_key)
    if cached is not None:
        return cached
    target, ratings = compute_market_rs_ratings(
        session_date,
        min_price=min_price,
        min_dollar_volume=min_dollar_volume,
        db_path=path,
    )
    benchmark_vals = [
        float(v["weighted_return"])
        for v in ratings.values()
        if v.get("rs_benchmark_member", True)
    ]
    sorted_returns = np.sort(np.array(benchmark_vals, dtype=float))
    entry = (target, ratings, sorted_returns)
    if len(_rs_cache) > 16:
        _rs_cache.clear()
    _rs_cache[cache_key] = entry
    return entry


def lookup_symbol_rs_rating(
    symbol: str,
    session_date: str | None = None,
    *,
    db_path: Path | None = None,
) -> int | None:
    """Return 1-99 cross-sectional US-market RS Rating for symbol, or None if unavailable."""
    path = db_path or get_market_db_path()
    if not path.exists():
        return None
    normalized = normalize_massive_ticker(symbol)
    if not normalized:
        return None
    try:
        target, ratings, sorted_returns = get_cached_market_rs_ratings(session_date, db_path=path)
    except (ValueError, FileNotFoundError, sqlite3.Error):
        return None
    if normalized in ratings:
        return int(ratings[normalized]["rs_rating"])
    if len(sorted_returns) == 0:
        return None
    # Fallback for symbols outside the $10M liquid pool: rank against the liquid distribution.
    frame = load_market_history(normalized, target, db_path=path)
    if len(frame) < 253 or frame["Date"].iloc[-1].strftime("%Y-%m-%d") != target:
        return None
    c = frame["Close"].to_numpy(dtype=float)
    latest = c[-1]
    weights = ((63, 0.4), (126, 0.2), (189, 0.2), (252, 0.2))
    weighted = 0.0
    for horizon, weight in weights:
        base = c[-horizon - 1]
        if base <= 0:
            return None
        weighted += (latest / base - 1.0) * weight
    if not np.isfinite(weighted):
        return None
    if len(sorted_returns) == 1:
        return 99 if weighted >= sorted_returns[0] else 1
    pos = int(np.searchsorted(sorted_returns, weighted, side="right"))
    return int(np.clip(np.floor(pos / len(sorted_returns) * 98) + 1, 1, 99))


def compute_market_breadth(
    session_date: str | None = None,
    *,
    min_price: float = 5.0,
    min_dollar_volume: float = 10_000_000.0,
    db_path: Path | None = None,
) -> dict[str, Any] | None:
    """Compute causal 3-layer market breadth (allMarket, sp500, ndx100) from local SQLite."""
    path = db_path or get_market_db_path()
    if not path.exists():
        return None
    sessions = list_trading_sessions(session_date, db_path=path)
    if len(sessions) < 200:
        return None
    target = sessions[-1]
    window_start = sessions[max(0, len(sessions) - 258)]
    vol_start = sessions[max(0, len(sessions) - 20)]
    sp500_set = set(load_index_constituents("sp500"))
    ndx100_set = set(load_index_constituents("ndx100"))

    with _connect(path, read_only=True) as conn:
        splits_by_symbol = _cumulative_split_factors(conn, target)
        liquid_rows = conn.execute(
            """
            SELECT symbol
            FROM daily_bars
            WHERE session_date >= ? AND session_date <= ?
            GROUP BY symbol
            HAVING COUNT(*) >= 18 AND AVG(close * volume) >= ?
            """,
            (vol_start, target, float(min_dollar_volume)),
        ).fetchall()
        liquid_set = {str(r[0]) for r in liquid_rows}
        all_symbols = sorted(liquid_set | sp500_set | ndx100_set)
        if not all_symbols:
            return None

        buckets: dict[str, dict[str, int]] = {
            name: {
                "count": 0,
                "ma20_n": 0,
                "above_ma20": 0,
                "ma50_n": 0,
                "above_ma50": 0,
                "ma50_prev_n": 0,
                "above_ma50_prev": 0,
                "ma200_n": 0,
                "above_ma200": 0,
                "high52w": 0,
                "low52w": 0,
            }
            for name in ("allMarket", "sp500", "ndx100")
        }

        def record(bucket_name: str, stats: dict[str, Any]) -> None:
            b = buckets[bucket_name]
            b["count"] += 1
            if stats["above_ma20"] is not None:
                b["ma20_n"] += 1
                b["above_ma20"] += int(stats["above_ma20"])
            if stats["above_ma50"] is not None:
                b["ma50_n"] += 1
                b["above_ma50"] += int(stats["above_ma50"])
            if stats["above_ma50_prev"] is not None:
                b["ma50_prev_n"] += 1
                b["above_ma50_prev"] += int(stats["above_ma50_prev"])
            if stats["above_ma200"] is not None:
                b["ma200_n"] += 1
                b["above_ma200"] += int(stats["above_ma200"])
            if stats["high52w"]:
                b["high52w"] += 1
            if stats["low52w"]:
                b["low52w"] += 1

        breakout_stats = {
            "cohort": 0,
            "held_low": 0,
            "positive": 0,
            "failed_low": 0,
            "fresh_3d": 0,
            "stage2_n": 0,
            "stage2_pass": 0,
        }
        chunk_size = 250
        for offset in range(0, len(all_symbols), chunk_size):
            chunk = all_symbols[offset : offset + chunk_size]
            placeholders = ",".join("?" for _ in chunk)
            rows = conn.execute(
                f"""
                SELECT symbol, session_date, high, low, close, volume
                FROM daily_bars
                WHERE symbol IN ({placeholders}) AND session_date >= ? AND session_date <= ?
                ORDER BY symbol ASC, session_date ASC
                """,
                (*chunk, window_start, target),
            ).fetchall()
            grouped: dict[str, list[tuple[str, float, float, float, float]]] = {}
            for sym, day, h, lo, c, vol in rows:
                grouped.setdefault(str(sym), []).append((str(day), float(h), float(lo), float(c), float(vol)))

            for sym, bars in grouped.items():
                if not bars or bars[-1][0] != target:
                    continue
                dates_arr = [b[0] for b in bars]
                h_arr = np.array([b[1] for b in bars], dtype=float)
                lo_arr = np.array([b[2] for b in bars], dtype=float)
                c_arr = np.array([b[3] for b in bars], dtype=float)
                v_arr = np.array([b[4] for b in bars], dtype=float)
                events = splits_by_symbol.get(sym)
                if events:
                    factor = np.ones(len(bars), dtype=float)
                    dates_np = np.array(dates_arr, dtype=str)
                    for exec_date, ratio in events:
                        factor[dates_np < exec_date] *= ratio
                    h_arr *= factor
                    lo_arr *= factor
                    c_arr *= factor
                    v_arr /= factor

                n = len(c_arr)
                latest_close = float(c_arr[-1])
                ma50_now = float(c_arr[-50:].mean()) if n >= 50 else np.nan
                ma150_now = float(c_arr[-150:].mean()) if n >= 150 else np.nan
                ma200_now = float(c_arr[-200:].mean()) if n >= 200 else np.nan
                stats = {
                    "above_ma20": bool(latest_close > c_arr[-20:].mean()) if n >= 20 else None,
                    "above_ma50": bool(latest_close > ma50_now) if n >= 50 else None,
                    "above_ma50_prev": bool(c_arr[-6] > c_arr[-55:-5].mean()) if n >= 55 else None,
                    "above_ma200": bool(latest_close > ma200_now) if n >= 200 else None,
                    "high52w": bool(n >= 252 and h_arr[-1] >= h_arr[-252:].max()),
                    "low52w": bool(n >= 252 and lo_arr[-1] <= lo_arr[-252:].min()),
                }
                if sym in liquid_set and latest_close >= min_price:
                    record("allMarket", stats)
                    if n >= 222:
                        ma200_prev = float(c_arr[-221:-21].mean())
                        breakout_stats["stage2_n"] += 1
                        if latest_close > max(ma150_now, ma200_now) and ma50_now > ma150_now > ma200_now and ma200_now > ma200_prev:
                            breakout_stats["stage2_pass"] += 1
                    # Causal market-wide breakout traction / choppiness thermometer (5-10 sessions ago cohort)
                    if n >= 70:
                        cohort_found = False
                        for j in range(max(50, n - 11), n - 5):
                            prior_h = float(h_arr[j - 20 : j].max())
                            prior_v = float(v_arr[j - 50 : j].mean())
                            if prior_v <= 0:
                                continue
                            j_ma50 = float(c_arr[j - 49 : j + 1].mean())
                            j_clv = float((c_arr[j] - lo_arr[j]) / max(h_arr[j] - lo_arr[j], 1e-8))
                            if (
                                c_arr[j] > prior_h
                                and c_arr[j - 1] <= prior_h
                                and v_arr[j] >= 1.5 * prior_v
                                and c_arr[j] > j_ma50
                                and j_clv >= 0.55
                            ):
                                breakout_stats["cohort"] += 1
                                if float(c_arr[j + 1 :].min()) >= lo_arr[j]:
                                    breakout_stats["held_low"] += 1
                                if latest_close >= c_arr[j]:
                                    breakout_stats["positive"] += 1
                                if latest_close < lo_arr[j]:
                                    breakout_stats["failed_low"] += 1
                                cohort_found = True
                                break
                        if not cohort_found:
                            for j in range(max(50, n - 3), n):
                                prior_h = float(h_arr[j - 20 : j].max())
                                prior_v = float(v_arr[j - 50 : j].mean())
                                if prior_v <= 0:
                                    continue
                                j_ma50 = float(c_arr[j - 49 : j + 1].mean())
                                j_clv = float((c_arr[j] - lo_arr[j]) / max(h_arr[j] - lo_arr[j], 1e-8))
                                if (
                                    c_arr[j] > prior_h
                                    and c_arr[j - 1] <= prior_h
                                    and v_arr[j] >= 1.5 * prior_v
                                    and c_arr[j] > j_ma50
                                    and j_clv >= 0.55
                                ):
                                    breakout_stats["fresh_3d"] += 1
                                    break
                if sym in sp500_set:
                    record("sp500", stats)
                if sym in ndx100_set:
                    record("ndx100", stats)

    def finalize(b: dict[str, int]) -> dict[str, Any]:
        ma50_pct = round(b["above_ma50"] / b["ma50_n"], 4) if b["ma50_n"] else None
        ma50_prev_pct = round(b["above_ma50_prev"] / b["ma50_prev_n"], 4) if b["ma50_prev_n"] else None
        return {
            "count": b["count"],
            "aboveMA20Pct": round(b["above_ma20"] / b["ma20_n"], 4) if b["ma20_n"] else None,
            "aboveMA50Pct": ma50_pct,
            "aboveMA200Pct": round(b["above_ma200"] / b["ma200_n"], 4) if b["ma200_n"] else None,
            "aboveMA50Delta5d": (
                round(ma50_pct - ma50_prev_pct, 4)
                if ma50_pct is not None and ma50_prev_pct is not None
                else None
            ),
            "high52wCount": b["high52w"],
            "low52wCount": b["low52w"],
            "netNewHighs": b["high52w"] - b["low52w"],
        }

    cohort = breakout_stats["cohort"]
    hold_rate = round(breakout_stats["held_low"] / cohort, 4) if cohort >= 5 else None
    pos_rate = round(breakout_stats["positive"] / cohort, 4) if cohort >= 5 else None
    fail_rate = round(breakout_stats["failed_low"] / cohort, 4) if cohort >= 5 else None
    if hold_rate is None:
        traction_regime = "insufficient_sample"
    elif hold_rate >= 0.60 and (pos_rate or 0.0) >= 0.50:
        traction_regime = "strong"
    elif hold_rate < 0.45 or (fail_rate or 0.0) >= 0.45:
        traction_regime = "failing_choppy"
    else:
        traction_regime = "mixed"

    return {
        "as_of_session": target,
        "allMarket": finalize(buckets["allMarket"]),
        "sp500": finalize(buckets["sp500"]),
        "ndx100": finalize(buckets["ndx100"]),
        "stage2Pct": (
            round(breakout_stats["stage2_pass"] / breakout_stats["stage2_n"], 4)
            if breakout_stats["stage2_n"]
            else None
        ),
        "breakoutTraction": {
            "cohortCount": cohort,
            "holdAboveBreakoutLowPct": hold_rate,
            "positiveReturnPct": pos_rate,
            "failedBelowBreakoutLowPct": fail_rate,
            "freshBreakouts3d": breakout_stats["fresh_3d"],
            "regime": traction_regime,
        },
    }


def get_cached_market_breadth(
    session_date: str | None = None,
    *,
    db_path: Path | None = None,
) -> dict[str, Any] | None:
    path = db_path or get_market_db_path()
    if not path.exists():
        return None
    cache_key = (str(path), _db_mtime_ns(path), session_date)
    if cache_key in _breadth_cache:
        return _breadth_cache[cache_key]
    result = compute_market_breadth(session_date, db_path=path)
    if result is not None:
        if len(_breadth_cache) > 16:
            _breadth_cache.clear()
        _breadth_cache[cache_key] = result
    return result


def _detect_flatliner_symbols(
    conn: sqlite3.Connection,
    symbols: list[str],
    sessions: list[str],
    *,
    window: int = 15,
    max_total_range_pct: float = 0.02,
    max_avg_daily_range_pct: float = 0.006,
) -> set[str]:
    """Identify cash-buyout pinned stocks and T-bill cash ETFs with near-zero price movement."""
    if not symbols or len(sessions) < window:
        return set()
    recent_start = sessions[-window]
    target = sessions[-1]
    grouped: dict[str, list[tuple[float, float, float]]] = {}
    chunk_size = 400
    for i in range(0, len(symbols), chunk_size):
        chunk = symbols[i : i + chunk_size]
        placeholders = ",".join("?" for _ in chunk)
        rows = conn.execute(
            f"""
            SELECT symbol, high, low, close
            FROM daily_bars
            WHERE symbol IN ({placeholders})
              AND session_date >= ? AND session_date <= ?
            ORDER BY symbol ASC, session_date ASC
            """,
            (*chunk, recent_start, target),
        ).fetchall()
        for sym, high, low, close in rows:
            grouped.setdefault(str(sym), []).append((float(high), float(low), float(close)))

    flatliners: set[str] = set()
    min_bars = max(10, window - 3)
    for sym, bars in grouped.items():
        if len(bars) < min_bars:
            continue
        last_close = bars[-1][2]
        if last_close <= 0:
            continue
        max_high = max(b[0] for b in bars)
        min_low = min(b[1] for b in bars)
        total_range_pct = (max_high - min_low) / last_close
        daily_ranges = [(h - lo) / c for h, lo, c in bars if c > 0]
        if not daily_ranges:
            continue
        avg_daily_range_pct = sum(daily_ranges) / len(daily_ranges)
        if total_range_pct < max_total_range_pct and avg_daily_range_pct < max_avg_daily_range_pct:
            flatliners.add(sym)
    return flatliners


def select_market_scan_candidates(
    session_date: str | None = None,
    *,
    setup_type: str = "base",
    min_price: float = 5.0,
    min_dollar_volume: float = 10_000_000.0,
    min_rs_rating: int = 70,
    max_candidates: int = 300,
    exclude_flatliners: bool = True,
    db_path: Path | None = None,
) -> tuple[str, list[str], dict[str, dict[str, float | int]]]:
    """Fast SQLite pre-filter to pick liquid leaders before running full causal setup scoring."""
    path = db_path or get_market_db_path()
    target, ratings, _ = get_cached_market_rs_ratings(
        session_date,
        min_price=min_price,
        min_dollar_volume=min_dollar_volume,
        db_path=path,
    )
    if not ratings:
        return target, [], {}

    sessions = list_trading_sessions(target, db_path=path)
    window_start = sessions[-253]
    ticker_meta = load_ticker_metadata(db_path=path)

    def _allowed_asset(sym: str) -> bool:
        if not ticker_meta:
            return True
        info = ticker_meta.get(sym)
        if not info:
            return True
        if info["asset_type"] and info["asset_type"] not in ALLOWED_MARKET_ASSET_TYPES:
            return False
        return not info["is_leveraged_etf"]

    with _connect(path, read_only=True) as conn:
        counts = dict(
            conn.execute(
                """
                SELECT symbol, COUNT(*)
                FROM daily_bars
                WHERE session_date >= ? AND session_date <= ?
                GROUP BY symbol
                """,
                (window_start, target),
            ).fetchall()
        )

        if setup_type == "ipo":
            ipo_rows = conn.execute(
                """
                SELECT symbol, COUNT(*) AS n, AVG(close * volume) AS avg_dv, MAX(session_date) AS last_day
                FROM daily_bars
                WHERE session_date <= ?
                GROUP BY symbol
                HAVING n >= 20 AND n <= 252 AND last_day = ? AND avg_dv >= ?
                """,
                (target, target, float(min_dollar_volume)),
            ).fetchall()
            ipo_pool = [
                (str(sym), float(dv))
                for sym, _, dv, _ in ipo_rows
                if str(sym) != "SPY" and _allowed_asset(str(sym))
            ]
            ipo_pool.sort(key=lambda item: (-item[1], item[0]))
            pool = [sym for sym, _ in ipo_pool]
        elif setup_type == "pullback":
            pool = [
                sym
                for sym in ratings
                if sym != "SPY" and int(counts.get(sym, 0)) >= 253 and _allowed_asset(sym)
            ]
            pool.sort(
                key=lambda sym: (-float(ratings[sym]["avg_dollar_volume_20"]), -int(ratings[sym]["rs_rating"]), sym)
            )
        else:
            pool = [
                sym
                for sym, info in ratings.items()
                if sym != "SPY"
                and int(counts.get(sym, 0)) >= 253
                and int(info["rs_rating"]) >= min_rs_rating
                and _allowed_asset(sym)
            ]
            pool.sort(key=lambda sym: (-int(ratings[sym]["rs_rating"]), -float(ratings[sym]["weighted_return"]), sym))

        if exclude_flatliners and pool:
            probe = pool[: max_candidates * 2]
            flatliners = _detect_flatliner_symbols(conn, probe, sessions)
            if flatliners:
                pool = [sym for sym in pool if sym not in flatliners]

    return target, pool[:max_candidates], ratings
