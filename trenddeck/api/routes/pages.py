from __future__ import annotations

from fastapi import APIRouter
from fastapi.responses import FileResponse

from trenddeck.config import STATIC_DIR

router = APIRouter()


@router.get("/")
def root() -> FileResponse:
    return FileResponse(STATIC_DIR / "review.html")


@router.get("/review")
def review() -> FileResponse:
    return FileResponse(STATIC_DIR / "review.html")


@router.get("/healthz")
def healthz() -> dict[str, str]:
    return {"status": "ok"}
