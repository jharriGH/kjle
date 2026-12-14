"""
Segment Manager (RETIRED) — /kjle/v1/segment-manager/*

The old segment_manager router queried a "segments" table that does not exist in
kjle-production (only saved_segments does), so every route returned 500. Nothing in
the repo calls it. Replaced 2026-12-13 (UI audit card 5064, H4) with a 410 Gone
pointer to the working Segment Builder endpoints.
"""
from fastapi import APIRouter
from fastapi.responses import JSONResponse

router = APIRouter()


@router.api_route(
    "/segment-manager/{rest:path}",
    methods=["GET", "POST", "PATCH", "PUT", "DELETE"],
    include_in_schema=False,
)
async def segment_manager_gone(rest: str = ""):
    return JSONResponse(
        status_code=410,
        content={
            "error": "gone",
            "detail": "segment-manager is retired; use /kjle/v1/segments/saved (CRUD), /segments/preview and /segments/{id}/execute.",
            "use": "/kjle/v1/segments/saved",
        },
    )
