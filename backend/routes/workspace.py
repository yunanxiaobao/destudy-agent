"""Anonymous Workspace Memory (`ApplicantProfile` + `ApplicationBoard`) & Multi-Thread CRUD API.

All endpoints strictly scope data by `X-Workspace-Id` (or `?workspace_id=`), never persisting API keys.
"""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, Header, HTTPException, Query

from agent.memory import Profile
from agent.state_store import get_state_store, sanitize_id
from agent.tool_runner import apply_shortlist_mutation
from backend.schemas import ShortlistMutateRequest, ThreadCreateRequest, WorkspaceSyncPayload

router = APIRouter(prefix="/api", tags=["workspace"])


def _resolve_ws_id(x_workspace_id: str | None, workspace_id_q: str | None = None) -> str:
    raw = (x_workspace_id or workspace_id_q or "").strip()
    if not raw:
        raise HTTPException(status_code=400, detail="Missing X-Workspace-Id header")
    return sanitize_id(raw, "ws")


@router.get("/workspace")
async def get_workspace_state(
    x_workspace_id: str | None = Header(default=None),
    workspace_id: str | None = Query(default=None),
) -> dict:
    ws_id = _resolve_ws_id(x_workspace_id, workspace_id)
    store = get_state_store()
    prof = await store.load_workspace(ws_id)
    threads = await asyncio.to_thread(store.list_threads_sync, ws_id)
    return {
        "workspace_id": ws_id,
        "profile": prof.data,
        "board": prof.board.to_list(),
        "threads": threads,
    }


@router.put("/workspace")
async def put_workspace_state(
    payload: WorkspaceSyncPayload,
    x_workspace_id: str | None = Header(default=None),
    workspace_id: str | None = Query(default=None),
) -> dict:
    ws_id = _resolve_ws_id(x_workspace_id, workspace_id)
    store = get_state_store()
    prof = Profile.from_session(payload.profile, payload.board)
    return await store.save_workspace(ws_id, prof)


@router.post("/workspace/shortlist")
async def mutate_workspace_shortlist(
    req: ShortlistMutateRequest,
    x_workspace_id: str | None = Header(default=None),
    workspace_id: str | None = Query(default=None),
) -> dict:
    ws_id = _resolve_ws_id(x_workspace_id, workspace_id)
    store = get_state_store()
    prof = await store.load_workspace(ws_id)
    res = await asyncio.to_thread(apply_shortlist_mutation, prof, req.model_dump())
    await store.save_workspace(ws_id, prof)
    return res


@router.get("/threads")
async def list_threads(
    x_workspace_id: str | None = Header(default=None),
    workspace_id: str | None = Query(default=None),
) -> dict:
    ws_id = _resolve_ws_id(x_workspace_id, workspace_id)
    store = get_state_store()
    threads = await asyncio.to_thread(store.list_threads_sync, ws_id)
    return {"workspace_id": ws_id, "threads": threads}


@router.post("/threads")
async def create_thread(
    req: ThreadCreateRequest,
    x_workspace_id: str | None = Header(default=None),
    workspace_id: str | None = Query(default=None),
) -> dict:
    ws_id = _resolve_ws_id(x_workspace_id, workspace_id)
    store = get_state_store()
    th = await asyncio.to_thread(store.ensure_thread_sync, ws_id, None, req.title)
    if req.seed_context and req.seed_context.strip():
        await asyncio.to_thread(
            store.update_rolling_summary_sync,
            ws_id,
            th["thread_id"],
            req.seed_context.strip()[:2000],
            0,
        )
        th["rolling_summary"] = req.seed_context.strip()[:2000]
    return th


@router.get("/threads/{thread_id}")
async def get_thread(
    thread_id: str,
    x_workspace_id: str | None = Header(default=None),
    workspace_id: str | None = Query(default=None),
) -> dict:
    ws_id = _resolve_ws_id(x_workspace_id, workspace_id)
    store = get_state_store()
    detail = await asyncio.to_thread(store.get_thread_detail_sync, ws_id, thread_id)
    if detail is None:
        raise HTTPException(status_code=404, detail="Thread not found in this workspace")
    return detail


@router.delete("/threads/{thread_id}")
async def delete_thread(
    thread_id: str,
    x_workspace_id: str | None = Header(default=None),
    workspace_id: str | None = Query(default=None),
) -> dict:
    ws_id = _resolve_ws_id(x_workspace_id, workspace_id)
    store = get_state_store()
    deleted = await asyncio.to_thread(store.delete_thread_sync, ws_id, thread_id)
    return {"ok": True, "deleted": deleted}
