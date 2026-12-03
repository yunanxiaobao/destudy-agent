"""Zero-token deterministic calculators & live official URL inspector endpoints."""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, HTTPException

from backend.schemas import (
    BlockedAccountRequest,
    GradeConvertRequest,
    InspectUrlRequest,
    TimelineRequest,
)
from mcp_server import tools

router = APIRouter(prefix="/api/toolkit", tags=["toolkit"])


@router.post("/grade")
async def api_convert_grade(req: GradeConvertRequest) -> dict:
    try:
        return tools.convert_grade(req.score, req.max_score, req.min_pass)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/blocked-account")
async def api_blocked_account(req: BlockedAccountRequest) -> dict:
    return tools.calc_blocked_account(req.months)


@router.post("/timeline")
async def api_timeline(req: TimelineRequest) -> dict:
    return tools.build_timeline(
        intake=req.intake,
        program_ids=req.program_ids or None,
        has_aps=req.has_aps,
        has_language_score=req.has_language_score,
    )


@router.post("/inspect-url")
async def api_inspect_url(req: InspectUrlRequest) -> dict:
    try:
        return await asyncio.to_thread(tools.inspect_official_url, req.url, req.focus)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
