"""Scheduled Status Tracker Configuration, Alerts Digest & Manual 1-Click Poll REST API."""
from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Header, HTTPException, Query

from agent.state_store import get_state_store, sanitize_id
from automation.status_scheduler import POST_SUBMISSION_STAGES, StatusTrackerScheduler, get_status_tracker
from backend.schemas import StatusPollTriggerRequest, StatusTrackerConfigUpdateRequest
from settings import RuntimeConfig

router = APIRouter(prefix="/api/status-tracker", tags=["status tracker"])

HIGH_PRIORITY_ALERT_STAGES = frozenset({"action_required", "admitted", "rejected"})


def _resolve_ws_id(x_workspace_id: str | None, workspace_id_q: str | None = None) -> str:
    raw = (x_workspace_id or workspace_id_q or "").strip()
    if not raw:
        raise HTTPException(status_code=400, detail="Missing X-Workspace-Id header")
    return sanitize_id(raw, "ws")


def _build_tracker_overview_sync(ws_id: str) -> dict[str, Any]:
    store = get_state_store()
    tracker = get_status_tracker()
    state = store.get_status_tracker_state_sync(ws_id)
    prof = store.load_workspace_sync(ws_id)

    all_creds = store.list_credentials_meta_sync(ws_id)
    imap_cred = next((c for c in all_creds if c.get("portal_type") == "imap_email"), None)

    recent_events = store.list_status_events_sync(ws_id, limit=200)
    latest_by_prog: dict[str, dict[str, Any]] = {}
    for ev in recent_events:
        pid = str(ev.get("program_id") or "")
        if pid and pid not in latest_by_prog:
            latest_by_prog[pid] = ev

    tracked_count = 0
    alerts: list[dict[str, Any]] = []
    for item in prof.board.items:
        if item.status in POST_SUBMISSION_STAGES:
            tracked_count += 1
        if item.status in HIGH_PRIORITY_ALERT_STAGES:
            latest_ev = latest_by_prog.get(item.program_id)
            alerts.append(
                {
                    "program_id": item.program_id,
                    "program_title": item.display_label(),
                    "stage": item.status,
                    "summary": (
                        str(latest_ev.get("summary") or "")
                        if latest_ev
                        else f"项目当前处于「{item.status}」阶段，请及时查看处理。"
                    ),
                    "source_channel": str((latest_ev or {}).get("source_channel") or "manual"),
                    "detected_at": str((latest_ev or {}).get("detected_at") or ""),
                }
            )

    # Sort alerts so urgent `action_required` (missing documents deadline) always appears first, followed by `admitted`
    priority_rank = {"action_required": 0, "admitted": 1, "rejected": 2}
    alerts.sort(key=lambda a: (priority_rank.get(a["stage"], 9), a["program_id"]))

    return {
        "workspace_id": ws_id,
        "state": {
            **state,
            "next_due_at": StatusTrackerScheduler.compute_next_due_iso(state),
            "is_overdue": StatusTrackerScheduler.is_workspace_overdue(state),
        },
        "imap_configured": imap_cred is not None,
        "imap_account": str(imap_cred["login_account"]) if imap_cred else "",
        "imap_server": str(imap_cred.get("portal_url") or "") if imap_cred else "",
        "tracked_programs_count": tracked_count,
        "alerts": alerts,
        "latest_events_by_program": latest_by_prog,
    }


@router.get("/config")
async def get_status_tracker_config(
    x_workspace_id: str | None = Header(default=None),
    workspace_id: str | None = Query(default=None),
) -> dict[str, Any]:
    ws_id = _resolve_ws_id(x_workspace_id, workspace_id)
    return await asyncio.to_thread(_build_tracker_overview_sync, ws_id)


@router.put("/config")
async def update_status_tracker_config(
    req: StatusTrackerConfigUpdateRequest,
    x_workspace_id: str | None = Header(default=None),
    workspace_id: str | None = Query(default=None),
) -> dict[str, Any]:
    ws_id = _resolve_ws_id(x_workspace_id, workspace_id)
    store = get_state_store()

    def _save_sync() -> dict[str, Any]:
        store.upsert_status_tracker_state_sync(
            ws_id,
            enabled=req.enabled,
            interval_hours=req.interval_hours,
            portal_polling_enabled=req.portal_polling_enabled,
            imap_polling_enabled=req.imap_polling_enabled,
        )
        return _build_tracker_overview_sync(ws_id)

    return await asyncio.to_thread(_save_sync)


@router.post("/poll")
async def trigger_manual_status_poll(
    req: StatusPollTriggerRequest,
    x_workspace_id: str | None = Header(default=None),
    workspace_id: str | None = Query(default=None),
) -> dict[str, Any]:
    ws_id = _resolve_ws_id(x_workspace_id, workspace_id)
    tracker = get_status_tracker()
    ov = req.config.model_dump(exclude_none=True) if req.config else {}
    rc = RuntimeConfig.from_overrides(ov)

    poll_res = await tracker.poll_workspace(
        ws_id,
        trigger="manual",
        program_id=(req.program_id or "").strip() or None,
        include_portal=req.include_portal,
        include_imap=req.include_imap,
        runtime_config=rc,
    )
    overview = await asyncio.to_thread(_build_tracker_overview_sync, ws_id)
    return {
        **poll_res,
        "overview": overview,
    }
