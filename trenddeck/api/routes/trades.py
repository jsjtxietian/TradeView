from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException

from trenddeck.storage import (
    list_all_trades,
    load_ibkr_review_ledger,
)

router = APIRouter()


@router.get("/api/trades")
def get_trades() -> dict[str, Any]:
    try:
        trades = list_all_trades()
        return {
            "symbols": sorted({str(trade["symbol"]) for trade in trades}),
            "trades": trades,
        }
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@router.get("/api/review/ledger")
def get_review_ledger() -> dict[str, Any]:
    try:
        return load_ibkr_review_ledger()
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
