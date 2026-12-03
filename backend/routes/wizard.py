"""Guided CLI-style Intake Wizard API routes (`preview` <5ms + `evaluate` SSE with Workspace sync)."""
from __future__ import annotations

import json
from collections.abc import AsyncIterator

from fastapi import APIRouter, Header, Request
from fastapi.responses import StreamingResponse

from agent.state_store import get_state_store, sanitize_id
from agent.wizard_engine import (
    SUBJECT_CATEGORIES,
    WizardState,
    compute_upcoming_intakes,
    preview_wizard_pool,
    stream_wizard_evaluation,
)
from backend.rate_limit import check_default_key_rate_limit
from backend.schemas import WizardEvaluateRequest, WizardStatePayload
from settings import RuntimeConfig

router = APIRouter(prefix="/api/wizard", tags=["wizard"])


def _to_state(p: WizardStatePayload) -> WizardState:
    return WizardState(
        citizenship=p.citizenship,
        bachelor_region=p.bachelor_region,
        joint_mode=p.joint_mode,
        aps_status=p.aps_status,
        subject_ids=list(p.subject_ids),
        custom_subject=p.custom_subject,
        degree_fit=p.degree_fit,
        completed_pillars=list(p.completed_pillars),
        grade_scale_mode=p.grade_scale_mode,
        grade_score=p.grade_score,
        grade_max=p.grade_max,
        grade_min_pass=p.grade_min_pass,
        teaching_lang=p.teaching_lang,
        lang_test_type=p.lang_test_type,
        ielts_score=p.ielts_score,
        toefl_score=p.toefl_score,
        strict_lang_filter=p.strict_lang_filter,
        lang_status=p.lang_status,
        gre_willing=p.gre_willing,
        intake=p.intake,
        max_tuition_eur=p.max_tuition_eur,
        target_extra=p.target_extra,
    )


def _sse_pack(payload: dict) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False, default=str)}\n\n"


@router.get("/categories")
async def get_subject_categories() -> dict:
    return {
        "categories": SUBJECT_CATEGORIES,
        "upcoming_intakes": compute_upcoming_intakes(),
    }


@router.post("/preview")
async def preview_pool(payload: WizardStatePayload) -> dict:
    return preview_wizard_pool(_to_state(payload))


@router.post("/evaluate")
async def evaluate_wizard(
    req: WizardEvaluateRequest,
    request: Request,
    x_workspace_id: str | None = Header(default=None),
) -> StreamingResponse:
    ov = req.config.model_dump(exclude_none=True) if req.config else {}
    rc = RuntimeConfig.from_overrides(ov)
    w_state = _to_state(req.answers)
    raw_ws = (req.workspace_id or x_workspace_id or "").strip()
    ws_id = sanitize_id(raw_ws, "ws") if raw_ws else ""

    async def gen() -> AsyncIterator[str]:
        if rc.has_llm_key:
            allowed, limit_msg = check_default_key_rate_limit(request, ov)
            if not allowed:
                yield _sse_pack({"kind": "error", "code": "RATE_LIMITED", "content": limit_msg})
                return
        try:
            async for ev in stream_wizard_evaluation(w_state, rc, workspace_id=ws_id):
                if await request.is_disconnected():
                    break
                if ev.kind == "profile_update" and ws_id and isinstance(ev.content, dict):
                    store = get_state_store()
                    prof = await store.load_workspace(ws_id)
                    prof.update(ev.content)
                    await store.save_workspace(ws_id, prof)
                yield _sse_pack(
                    {
                        "kind": ev.kind,
                        "name": ev.name,
                        "content": ev.content,
                        "duration_ms": ev.duration_ms,
                    }
                )
        except Exception as exc:
            msg = str(exc)
            if rc.llm_api_key and len(rc.llm_api_key) > 6:
                msg = msg.replace(rc.llm_api_key, "***")
            yield _sse_pack({"kind": "error", "code": "WIZARD_ERROR", "content": f"AI 深度点评生成出错：{msg}"})

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
