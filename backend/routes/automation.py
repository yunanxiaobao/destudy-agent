"""Application Automation Preflight, Playwright Runner Lifecycle, Real-Time SSE & Status Timeline API.

Milestone 2 upgrades:
  - Launches `UniAssistAdapter` on a persistent `(workspace_id, portal_key)` Playwright context
    after passing Checklist Readiness (`422`) and Credential check (`need_credential` pause).
  - Strictly enforces Milestone 2 scope (`hisinone` / `generic_llm` return `501 ADAPTER_MILESTONE_3`).
  - Supports human takeover resume (`POST /runs/{run_id}/resume`), safe cancellation (`POST /runs/{run_id}/cancel`),
    path-traversal-safe review screenshot serving (`GET /runs/{run_id}/screenshot` with `nosniff`),
    and human-only final submission confirmation (`POST /runs/{run_id}/confirm-submitted`).
"""
from __future__ import annotations

import asyncio
import json
import re
from collections.abc import AsyncIterator

from fastapi import APIRouter, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, StreamingResponse

from agent.state_store import get_state_store, sanitize_id
from automation.adapters import AdapterNotAvailableInMilestoneError, get_registered_adapter
from automation.browser_manager import (
    PortalSessionBusyError,
    get_browser_manager,
    resolve_snapshot_file_path,
)
from automation.contracts import ForbiddenAutoSubmitError, SubmissionSafetyGate, detect_portal_adapter
from automation.documents import sync_and_evaluate_checklist_sync
from automation.runner import RUN_EVENT_BROKER, get_automation_runner
from automation.vault import SECRET_REDACTOR
from backend.schemas import (
    AutomationCancelRequest,
    AutomationConfirmSubmitRequest,
    AutomationResumeRequest,
    AutomationRunCreateRequest,
    StatusEventCreateRequest,
)
from mcp_server import tools
from settings import AUTOMATION_SNAPSHOTS_DIR, DOCUMENTS_DIR, RuntimeConfig

router = APIRouter(prefix="/api", tags=["automation & status"])

_SAFE_RUN_ID_RE = re.compile(r"^[A-Za-z0-9_-]{3,64}$")


def _resolve_ws_id(x_workspace_id: str | None, workspace_id_q: str | None = None) -> str:
    raw = (x_workspace_id or workspace_id_q or "").strip()
    if not raw:
        raise HTTPException(status_code=400, detail="Missing X-Workspace-Id header")
    return sanitize_id(raw, "ws")


def _validate_run_id(raw_id: str) -> str:
    val = (raw_id or "").strip()
    if not val or ".." in val or "/" in val or "\\" in val or ":" in val or not _SAFE_RUN_ID_RE.match(val):
        raise HTTPException(status_code=400, detail="Invalid run_id")
    return val


def _sse_pack(payload: dict) -> str:
    clean = SECRET_REDACTOR.scrub_obj(payload)
    return f"data: {json.dumps(clean, ensure_ascii=False, default=str)}\n\n"


def _assert_generic_byok_ready(adapter_id: str, rc: RuntimeConfig) -> None:
    """Enforce Decision 3: `generic_llm` requires an active BYOK API key (or local Ollama / offline test planner)."""
    if adapter_id != "generic_llm":
        return
    adapter = get_registered_adapter(adapter_id)
    if not rc.has_llm_key and not getattr(adapter, "has_custom_planner", False):
        raise HTTPException(
            status_code=422,
            detail={
                "code": "BYOK_REQUIRED_FOR_GENERIC_FALLBACK",
                "message": (
                    "该院校非 uni-assist / HISinOne 标准门户，需启用「通用 LLM 浏览器 Agent 兜底模式」。"
                    "请先在右上角「设置 → 大模型与检索 API (BYOK)」中配置有效的 API Key（或本地 Ollama 地址）后再启动。"
                ),
            },
        )


@router.get("/automation/preflight/{program_id}")
async def preflight_application_run(
    program_id: str,
    x_workspace_id: str | None = Header(default=None),
    workspace_id: str | None = Query(default=None),
) -> dict:
    ws_id = _resolve_ws_id(x_workspace_id, workspace_id)
    store = get_state_store()
    bm = get_browser_manager()

    def _check_sync() -> dict:
        chk = sync_and_evaluate_checklist_sync(
            ws_id,
            program_id,
            store=store,
            docs_root=DOCUMENTS_DIR,
        )
        portal = chk["detected_portal"]
        creds = store.list_credentials_meta_sync(ws_id, portal_key=portal["portal_key"])
        active_cred = creds[0] if creds else None
        adapter_enabled = True
        milestone_note = ""
        try:
            get_registered_adapter(portal["adapter_id"])
        except AdapterNotAvailableInMilestoneError as exc:
            adapter_enabled = False
            milestone_note = str(exc)

        busy_run_id = bm.is_portal_busy(ws_id, portal["portal_key"])
        prof = store.load_workspace_sync(ws_id)
        given_name = str(prof.data.get("given_name") or "").strip()
        family_name = str(prof.data.get("family_name") or "").strip()
        legal_name_ok = bool(given_name and family_name and "@" not in given_name and "@" not in family_name)
        return {
            "workspace_id": ws_id,
            "program_id": program_id,
            "program_title": chk["program_title"],
            "detected_portal": portal,
            "checklist_readiness": chk["readiness"],
            "credential_ready": active_cred is not None,
            "credential_id": active_cred["credential_id"] if active_cred else None,
            "credential_account": active_cred["login_account"] if active_cred else None,
            "adapter_enabled": adapter_enabled,
            "milestone_note": milestone_note,
            "portal_busy_run_id": busy_run_id,
            "requires_byok_for_fallback": portal["adapter_id"] == "generic_llm",
            "profile_legal_name_ready": legal_name_ok,
            "ready_to_start": bool(
                chk["readiness"]["ready"]
                and active_cred is not None
                and adapter_enabled
                and not busy_run_id
            ),
            "safety_gate": SubmissionSafetyGate.GATE_ID,
        }

    return await asyncio.to_thread(_check_sync)


@router.post("/automation/runs", status_code=201)
async def create_automation_run(
    req: AutomationRunCreateRequest,
    x_workspace_id: str | None = Header(default=None),
    workspace_id: str | None = Query(default=None),
) -> dict:
    ws_id = _resolve_ws_id(x_workspace_id, workspace_id)
    store = get_state_store()
    runner = get_automation_runner()
    ov = req.config.model_dump(exclude_none=True) if req.config else {}
    rc = RuntimeConfig.from_overrides(ov)

    def _prepare_sync() -> tuple[dict, dict | None, str]:
        chk = sync_and_evaluate_checklist_sync(
            ws_id,
            req.program_id,
            store=store,
            docs_root=DOCUMENTS_DIR,
        )
        readiness = chk["readiness"]
        if not readiness["ready"]:
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "DOCUMENTS_INCOMPLETE",
                    "message": readiness["blocking_reason"] or "项目必备材料尚未齐备或存在超限文件，已阻止启动网申",
                    "readiness": readiness,
                },
            )

        portal = chk["detected_portal"]
        adapter_id = req.adapter_id or portal["adapter_id"]

        try:
            get_registered_adapter(adapter_id)
        except AdapterNotAvailableInMilestoneError as exc:
            raise HTTPException(
                status_code=501,
                detail={"code": "ADAPTER_UNAVAILABLE", "message": str(exc)},
            ) from exc

        _assert_generic_byok_ready(adapter_id, rc)

        busy_holder = runner.browser_manager.is_portal_busy(ws_id, portal["portal_key"])
        if busy_holder:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "PORTAL_SESSION_BUSY",
                    "message": f"门户「{portal['display_name']}」已有活跃会话 ({busy_holder}) 正在运行或等待确认，请先处理或取消当前窗口。",
                    "active_run_id": busy_holder,
                },
            )

        creds = store.list_credentials_meta_sync(ws_id, portal_key=portal["portal_key"])
        active_cred = creds[0] if creds else None

        if active_cred is None:
            run = store.create_automation_run_sync(
                ws_id,
                program_id=req.program_id,
                adapter_id=adapter_id,
                run_kind="apply",
                status="paused",
                suspend_reason="need_credential",
                current_step=f"缺少「{portal['display_name']}」登录凭证，等待通过安全弹窗录入",
                credential_id="",
            )
            return run, portal, portal["portal_key"]

        run = store.create_automation_run_sync(
            ws_id,
            program_id=req.program_id,
            adapter_id=adapter_id,
            run_kind="apply",
            status="queued",
            suspend_reason="",
            current_step=f"预检通过，正在调度 {adapter_id} 本地持久化浏览器执行器…",
            credential_id=active_cred["credential_id"],
        )
        return run, None, portal["portal_key"]

    run, cred_prompt, portal_key = await asyncio.to_thread(_prepare_sync)

    if cred_prompt is None:
        try:
            runner.launch_run(
                ws_id,
                run["run_id"],
                portal_key=portal_key,
                headless=req.headless,
                runtime_config=rc,
            )
        except PortalSessionBusyError as exc:
            raise HTTPException(
                status_code=409,
                detail={"code": "PORTAL_SESSION_BUSY", "message": str(exc)},
            ) from exc
    else:
        # Store requested headless/config preference so credential-upsert auto-resume uses them!
        with runner._lock:
            runner._run_configs[run["run_id"]] = (rc, req.headless)

    return {
        "run": run,
        "required_credential_prompt": cred_prompt,
        "safety_gate": SubmissionSafetyGate.GATE_ID,
    }


@router.post("/automation/runs/{run_id}/resume")
async def resume_automation_run(
    run_id: str,
    req: AutomationResumeRequest,
    x_workspace_id: str | None = Header(default=None),
    workspace_id: str | None = Query(default=None),
) -> dict:
    ws_id = _resolve_ws_id(x_workspace_id, workspace_id)
    rid = _validate_run_id(run_id)
    store = get_state_store()
    runner = get_automation_runner()

    run = await asyncio.to_thread(store.get_automation_run_sync, ws_id, rid)
    if not run:
        raise HTTPException(status_code=404, detail="Automation run not found in this workspace")
    if run["status"] != "paused":
        raise HTTPException(
            status_code=409,
            detail=f"只有处于 paused 挂起态的任务可恢复继续，当前状态为 {run['status']!r}",
        )

    prog = await asyncio.to_thread(runner._resolve_program_record, ws_id, run["program_id"])
    portal_info = detect_portal_adapter(prog)

    if run["suspend_reason"] == "need_credential":
        creds = await asyncio.to_thread(
            store.list_credentials_meta_sync,
            ws_id,
            portal_key=portal_info.portal_key,
        )
        if not creds:
            raise HTTPException(
                status_code=422,
                detail={"code": "CREDENTIAL_STILL_MISSING", "message": "尚未检测到门户加密凭证，请先完成安全录入"},
            )
        await asyncio.to_thread(
            store.update_automation_run_sync,
            ws_id,
            rid,
            credential_id=creds[0]["credential_id"],
        )

    if run["suspend_reason"] == "need_profile_name":
        prof = await asyncio.to_thread(store.load_workspace_sync, ws_id)
        gn = str(prof.data.get("given_name") or "").strip()
        fn = str(prof.data.get("family_name") or "").strip()
        if not gn or not fn or "@" in gn or "@" in fn:
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "PROFILE_LEGAL_NAME_MISSING",
                    "message": "尚未检测到有效的护照拼音名（Given Name）与姓（Family Name），请先在「我的个人申请档案」中补齐并保存后再恢复注册。",
                },
            )

    ov = req.config.model_dump(exclude_none=True) if req.config else {}
    rc = RuntimeConfig.from_overrides(ov) if req.config else None
    if run["adapter_id"] == "generic_llm":
        effective_rc = rc
        if effective_rc is None:
            with runner._lock:
                effective_rc = runner._run_configs.get(rid, (None, None))[0]
        _assert_generic_byok_ready("generic_llm", effective_rc or RuntimeConfig.from_overrides({}))

    try:
        runner.launch_run(
            ws_id,
            rid,
            portal_key=portal_info.portal_key,
            headless=req.headless,
            runtime_config=rc,
        )
    except AdapterNotAvailableInMilestoneError as exc:
        raise HTTPException(status_code=501, detail={"code": "ADAPTER_MILESTONE_3", "message": str(exc)}) from exc
    except PortalSessionBusyError as exc:
        raise HTTPException(status_code=409, detail={"code": "PORTAL_SESSION_BUSY", "message": str(exc)}) from exc

    latest = await asyncio.to_thread(store.get_automation_run_sync, ws_id, rid)
    return {"ok": True, "run": latest}


@router.post("/automation/runs/{run_id}/cancel")
async def cancel_automation_run(
    run_id: str,
    req: AutomationCancelRequest,
    x_workspace_id: str | None = Header(default=None),
    workspace_id: str | None = Query(default=None),
) -> dict:
    ws_id = _resolve_ws_id(x_workspace_id, workspace_id)
    rid = _validate_run_id(run_id)
    runner = get_automation_runner()
    updated = await runner.cancel_run(ws_id, rid, reason=req.reason)
    if updated is None:
        raise HTTPException(status_code=404, detail="Automation run not found in this workspace")
    return {"ok": True, "run": updated}


@router.get("/automation/runs/{run_id}/screenshot")
async def get_automation_run_screenshot(
    run_id: str,
    x_workspace_id: str | None = Header(default=None),
    workspace_id: str | None = Query(default=None),
) -> FileResponse:
    ws_id = _resolve_ws_id(x_workspace_id, workspace_id)
    rid = _validate_run_id(run_id)
    store = get_state_store()
    run = await asyncio.to_thread(store.get_automation_run_sync, ws_id, rid)
    if not run or not run.get("screenshot_path"):
        raise HTTPException(status_code=404, detail="Review screenshot not available for this run")

    try:
        fpath = resolve_snapshot_file_path(
            ws_id,
            run["screenshot_path"],
            snapshots_root=AUTOMATION_SNAPSHOTS_DIR,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail="Snapshot path traversal blocked") from exc

    if not fpath.is_file():
        raise HTTPException(status_code=404, detail="Snapshot image missing on disk")

    return FileResponse(
        path=fpath,
        media_type="image/png",
        headers={
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "no-store",
            "Content-Disposition": f'inline; filename="{rid}-review.png"',
        },
    )


@router.get("/automation/runs")
async def list_automation_runs(
    program_id: str | None = Query(default=None),
    limit: int = Query(default=30, ge=1, le=100),
    x_workspace_id: str | None = Header(default=None),
    workspace_id: str | None = Query(default=None),
) -> dict:
    ws_id = _resolve_ws_id(x_workspace_id, workspace_id)
    store = get_state_store()
    runs = await asyncio.to_thread(store.list_automation_runs_sync, ws_id, program_id=program_id, limit=limit)
    return {"workspace_id": ws_id, "items": runs}


@router.get("/automation/runs/{run_id}")
async def get_automation_run(
    run_id: str,
    x_workspace_id: str | None = Header(default=None),
    workspace_id: str | None = Query(default=None),
) -> dict:
    ws_id = _resolve_ws_id(x_workspace_id, workspace_id)
    rid = _validate_run_id(run_id)
    store = get_state_store()
    run = await asyncio.to_thread(store.get_automation_run_sync, ws_id, rid)
    if not run:
        raise HTTPException(status_code=404, detail="Automation run not found in this workspace")
    return run


@router.get("/automation/runs/{run_id}/events")
async def stream_automation_run_events(
    run_id: str,
    request: Request,
    follow: bool = Query(default=False),
    x_workspace_id: str | None = Header(default=None),
    workspace_id: str | None = Query(default=None),
) -> StreamingResponse:
    ws_id = _resolve_ws_id(x_workspace_id, workspace_id)
    rid = _validate_run_id(run_id)
    store = get_state_store()
    initial = await asyncio.to_thread(store.get_automation_run_sync, ws_id, rid)
    if not initial:
        raise HTTPException(status_code=404, detail="Automation run not found in this workspace")

    async def event_gen() -> AsyncIterator[str]:
        sub_entry = RUN_EVENT_BROKER.subscribe(rid) if follow else None
        try:
            cur = await asyncio.to_thread(store.get_automation_run_sync, ws_id, rid)
            if not cur:
                yield _sse_pack({"kind": "error", "run_id": rid, "content": "Run deleted"})
                return

            yield _sse_pack({"kind": "run_status", "run_id": cur["run_id"], "content": cur})
            if cur["suspend_reason"] in (
                "need_credential",
                "need_captcha",
                "need_payment",
                "ready_for_user_submit",
            ):
                yield _sse_pack(
                    {
                        "kind": cur["suspend_reason"],
                        "run_id": cur["run_id"],
                        "content": {
                            "program_id": cur["program_id"],
                            "adapter_id": cur["adapter_id"],
                            "current_step": cur["current_step"],
                            "review_report": cur["review_report"],
                        },
                    }
                )

            if not follow or cur["status"] in ("user_submitted", "completed", "failed", "cancelled"):
                return

            assert sub_entry is not None
            _, q = sub_entry
            idle_ticks = 0
            while True:
                if await request.is_disconnected():
                    break
                try:
                    ev = await asyncio.wait_for(q.get(), timeout=1.0)
                    idle_ticks = 0
                    yield _sse_pack(ev)
                    if ev.get("kind") == "run_status":
                        st = str((ev.get("content") or {}).get("status") or "")
                        if st in ("user_submitted", "completed", "failed", "cancelled"):
                            break
                except asyncio.TimeoutError:
                    idle_ticks += 1
                    # Keepalive comment frame every 10s so proxies/browsers don't drop open handoff overlays
                    if idle_ticks % 10 == 0:
                        yield ": keepalive\n\n"
                    latest = await asyncio.to_thread(store.get_automation_run_sync, ws_id, rid)
                    if not latest or latest["status"] in ("user_submitted", "completed", "failed", "cancelled"):
                        if latest:
                            yield _sse_pack({"kind": "run_status", "run_id": rid, "content": latest})
                        break
        finally:
            if sub_entry is not None:
                RUN_EVENT_BROKER.unsubscribe(rid, sub_entry)

    return StreamingResponse(
        event_gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/automation/runs/{run_id}/confirm-submitted")
async def confirm_human_submitted(
    run_id: str,
    req: AutomationConfirmSubmitRequest,
    x_workspace_id: str | None = Header(default=None),
    workspace_id: str | None = Query(default=None),
) -> dict:
    if not req.confirmed_by_human:
        raise HTTPException(status_code=400, detail="confirmed_by_human must be true")
    ws_id = _resolve_ws_id(x_workspace_id, workspace_id)
    rid = _validate_run_id(run_id)
    store = get_state_store()
    runner = get_automation_runner()

    def _confirm_sync() -> dict:
        run = store.get_automation_run_sync(ws_id, rid)
        if not run:
            raise HTTPException(status_code=404, detail="Automation run not found")
        try:
            updated_run = store.update_automation_run_sync(
                ws_id,
                rid,
                status="user_submitted",
                suspend_reason="",
                current_step="用户已人工核对表单并在浏览器亲自完成最终提交",
                actor="human_user_confirmation",
            )
        except ForbiddenAutoSubmitError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

        prof = store.load_workspace_sync(ws_id)
        prof.board.upsert(run["program_id"], status="submitted")
        store.save_workspace_sync(ws_id, prof)

        evt = store.append_status_event_sync(
            ws_id,
            program_id=run["program_id"],
            stage="submitted",
            source_channel="manual",
            summary=req.note.strip() or "本人核实《提交前核对报告》并手动完成网申提交，已纳入状态巡检队列。",
        )
        return {"ok": True, "run": updated_run, "board": prof.board.to_list(), "status_event": evt}

    res = await asyncio.to_thread(_confirm_sync)
    # Release active browser session lock now that human submission is finished (cookies remain on disk!)
    await runner.browser_manager.release_session(rid)
    with runner._lock:
        runner._run_configs.pop(rid, None)
    if res.get("run"):
        RUN_EVENT_BROKER.publish(rid, {"kind": "run_status", "run_id": rid, "content": res["run"]})
    return res


# ---------------------------------------------------------------- Status Events Timeline
@router.get("/status-events")
async def list_workspace_status_events(
    program_id: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    x_workspace_id: str | None = Header(default=None),
    workspace_id: str | None = Query(default=None),
) -> dict:
    ws_id = _resolve_ws_id(x_workspace_id, workspace_id)
    store = get_state_store()
    events = await asyncio.to_thread(store.list_status_events_sync, ws_id, program_id, limit=limit)
    return {"workspace_id": ws_id, "items": events}


@router.get("/status-events/{program_id}")
async def list_program_status_events(
    program_id: str,
    limit: int = Query(default=50, ge=1, le=200),
    x_workspace_id: str | None = Header(default=None),
    workspace_id: str | None = Query(default=None),
) -> dict:
    ws_id = _resolve_ws_id(x_workspace_id, workspace_id)
    store = get_state_store()
    events = await asyncio.to_thread(store.list_status_events_sync, ws_id, program_id, limit=limit)
    return {"workspace_id": ws_id, "program_id": program_id, "items": events}


@router.post("/status-events/{program_id}", status_code=201)
async def create_program_status_event(
    program_id: str,
    req: StatusEventCreateRequest,
    x_workspace_id: str | None = Header(default=None),
    workspace_id: str | None = Query(default=None),
) -> dict:
    ws_id = _resolve_ws_id(x_workspace_id, workspace_id)
    store = get_state_store()

    def _append_sync() -> dict:
        evt = store.append_status_event_sync(
            ws_id,
            program_id=program_id,
            stage=req.stage,
            source_channel=req.source_channel,
            summary=req.summary,
            raw_excerpt=req.raw_excerpt,
            dedup_hash=req.dedup_hash,
        )
        prof = store.load_workspace_sync(ws_id)
        for item in prof.board.items:
            if item.program_id == program_id:
                item.status = req.stage
                store.save_workspace_sync(ws_id, prof)
                break
        return {"event": evt, "board": prof.board.to_list()}

    return await asyncio.to_thread(_append_sync)
