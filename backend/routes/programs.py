"""Program explorer REST endpoints over the 1,611+ German Master's SQLite database."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query

from mcp_server import tools

router = APIRouter(prefix="/api/programs", tags=["programs"])


@router.get("/stats")
async def program_stats() -> dict:
    return tools.get_program_stats()


@router.get("")
async def list_programs(
    keyword: str | None = None,
    university: str | None = None,
    city: str | None = None,
    language: str | None = None,
    intake: str | None = None,
    max_tuition_eur: int | None = Query(default=None, ge=0),
    max_ielts: float | None = Query(default=None, ge=0.0, le=9.0),
    gre_policy: str | None = None,
    source_type: str | None = None,
    limit: int = Query(default=24, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> dict:
    return tools.search_programs_paginated(
        keyword=keyword,
        university=university,
        city=city,
        language=language,
        intake=intake,
        max_tuition_eur=max_tuition_eur,
        max_ielts=max_ielts,
        gre_policy=gre_policy,
        source_type=source_type,
        limit=limit,
        offset=offset,
    )


@router.get("/{program_id}")
async def get_program_detail(program_id: str) -> dict:
    prog = tools.get_program(program_id)
    if not prog:
        raise HTTPException(status_code=404, detail=f"Program '{program_id}' not found")
    return prog
