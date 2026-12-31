#!/usr/bin/env python3
"""Fetch and save S&P 500 and Nasdaq-100 constituent ticker lists (zero API keys).

Saves normalized ticker lists under local/market/universes/{sp500,ndx100}.json by
default (gitignored runtime override) so local market-breadth calculations can
report SP500 and QQQ (NDX100) internal breadth without dirtying the Git tree.
Pass --bundled to refresh the bundled snapshots in trenddeck/resources/universes/.
"""

from __future__ import annotations

import argparse
import io
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from trenddeck import config, market  # noqa: E402
from trenddeck.universe import normalize_massive_ticker  # noqa: E402

BUNDLED_UNIVERSES_DIR = PROJECT_ROOT / "trenddeck" / "resources" / "universes"
UNIVERSES_DIR = config.LOCAL_UNIVERSES_DIR

SP500_WIKI_URL = "https://en.wikipedia.org/wiki/List_of_S%26P_500_companies"
SP500_CSV_FALLBACK = "https://datahub.io/core/s-and-p-500-companies/_r/-/data/constituents.csv"
NDX100_API_URL = "https://api.nasdaq.com/api/quote/list-type/nasdaq100"
NDX100_WIKI_URL = "https://en.wikipedia.org/wiki/Nasdaq-100"


def _extract_symbols(raw_values: list[object]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for raw in raw_values:
        symbol = normalize_massive_ticker(str(raw))
        if symbol and symbol not in seen:
            seen.add(symbol)
            result.append(symbol)
    return sorted(result)


def _extract_html_tables(html: str) -> list[list[list[str]]]:
    """Minimal HTML table parser (no lxml/html5lib dependency required)."""
    tables: list[list[list[str]]] = []
    for table_match in re.finditer(r"<table\b[^>]*>(.*?)</table>", html, flags=re.IGNORECASE | re.DOTALL):
        rows: list[list[str]] = []
        for row_match in re.finditer(r"<tr\b[^>]*>(.*?)</tr>", table_match.group(1), flags=re.IGNORECASE | re.DOTALL):
            cells = [
                re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", cell)).strip()
                for cell in re.findall(
                    r"<t[hd]\b[^>]*>(.*?)</t[hd]>", row_match.group(1), flags=re.IGNORECASE | re.DOTALL
                )
            ]
            if cells:
                rows.append(cells)
        if rows:
            tables.append(rows)
    return tables


def _symbols_from_wiki_tables(html: str, expected_min: int, expected_max: int) -> list[str]:
    for table in _extract_html_tables(html):
        headers = [h.lower() for h in table[0]]
        col_idx = None
        for candidate in ("symbol", "ticker"):
            for idx, header in enumerate(headers):
                if header == candidate or header.startswith(candidate):
                    col_idx = idx
                    break
            if col_idx is not None:
                break
        if col_idx is None:
            continue
        raw_vals = [row[col_idx] for row in table[1:] if len(row) > col_idx]
        symbols = _extract_symbols(raw_vals)
        if expected_min <= len(symbols) <= expected_max:
            return symbols
    return []


def fetch_sp500() -> tuple[list[str], str]:
    session = market.get_session()
    try:
        resp = session.get(SP500_WIKI_URL, timeout=30)
        if resp.status_code == 200:
            symbols = _symbols_from_wiki_tables(resp.text, 480, 520)
            if symbols:
                return symbols, SP500_WIKI_URL
    except Exception:
        pass
    resp = session.get(SP500_CSV_FALLBACK, timeout=30)
    resp.raise_for_status()
    frame = pd.read_csv(io.StringIO(resp.text))
    col = next((c for c in frame.columns if c.lower() in {"symbol", "ticker"}), None)
    if col is None:
        raise ValueError("SP500 CSV fallback missing Symbol column")
    symbols = _extract_symbols(frame[col].tolist())
    if not 480 <= len(symbols) <= 520:
        raise ValueError(f"Unexpected SP500 symbol count: {len(symbols)}")
    return symbols, SP500_CSV_FALLBACK


def fetch_ndx100() -> tuple[list[str], str]:
    session = market.get_session()
    try:
        resp = session.get(
            NDX100_API_URL,
            headers={
                "Accept": "application/json",
                "Origin": "https://www.nasdaq.com",
                "Referer": "https://www.nasdaq.com/",
            },
            timeout=30,
        )
        if resp.status_code == 200:
            rows = resp.json().get("data", {}).get("data", {}).get("rows", [])
            symbols = _extract_symbols([row.get("symbol", "") for row in rows if isinstance(row, dict)])
            if 90 <= len(symbols) <= 110:
                return symbols, NDX100_API_URL
    except Exception:
        pass
    resp = session.get(NDX100_WIKI_URL, timeout=30)
    resp.raise_for_status()
    symbols = _symbols_from_wiki_tables(resp.text, 90, 110)
    if not symbols:
        raise ValueError("Could not fetch Nasdaq-100 constituent list from Nasdaq API or Wikipedia")
    return symbols, NDX100_WIKI_URL


def _is_fresh(path: Path, max_age_days: int) -> bool:
    if not path.exists() or max_age_days <= 0:
        return False
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        updated = datetime.fromisoformat(str(payload["updated_at"]).replace("Z", "+00:00"))
        age = (datetime.now(timezone.utc) - updated).total_seconds() / 86400.0
        return age < max_age_days
    except Exception:
        return False


def save_universe(name: str, symbols: list[str], source: str, *, target_dir: Path | None = None) -> Path:
    dest_dir = target_dir or UNIVERSES_DIR
    dest_dir.mkdir(parents=True, exist_ok=True)
    target = dest_dir / f"{name}.json"
    payload = {
        "index": name.upper(),
        "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "source": source,
        "count": len(symbols),
        "symbols": symbols,
    }
    tmp = target.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(target)
    return target


def main() -> int:
    parser = argparse.ArgumentParser(description="Update local SP500 and NDX100 constituent lists.")
    parser.add_argument(
        "--if-older-than-days",
        type=int,
        default=0,
        help="Skip fetching if the saved JSON is newer than N days (default: always fetch).",
    )
    parser.add_argument(
        "--bundled",
        action="store_true",
        help="Write to Git-tracked trenddeck/resources/universes/ instead of local/market/universes/.",
    )
    args = parser.parse_args()

    target_dir = BUNDLED_UNIVERSES_DIR if args.bundled else UNIVERSES_DIR
    results: dict[str, dict[str, object]] = {}
    for name, fetcher in (("sp500", fetch_sp500), ("ndx100", fetch_ndx100)):
        path = target_dir / f"{name}.json"
        freshness_path = path if path.exists() or args.bundled else BUNDLED_UNIVERSES_DIR / f"{name}.json"
        if _is_fresh(freshness_path, args.if_older_than_days):
            results[name] = {"status": "skipped_fresh", "path": str(freshness_path)}
            continue
        symbols, source = fetcher()
        save_universe(name, symbols, source, target_dir=target_dir)
        results[name] = {"status": "updated", "count": len(symbols), "source": source, "path": str(path)}

    print(json.dumps(results, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
