"""SSE streaming chat endpoint with Workspace/Thread SQLite persistence,
end-to-end client disconnect cancellation, and zero-blocking rolling summarization."""
from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

from fastapi import APIRouter, Header, Request
from fastapi.responses import StreamingResponse

from agent.langgraph_agent import LangGraphDeStudyAgent
from agent.memory import Profile
from agent.react_agent import DeStudyAgent
from agent.specialists import maybe_refresh_rolling_summary
from agent.state_store import get_state_store, sanitize_id
from backend.rate_limit import check_default_key_rate_limit
from backend.schemas import ChatStreamRequest
from settings import RuntimeConfig

router = APIRouter(prefix="/api/chat", tags=["chat"])


def _sse_pack(payload: dict) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False, default=str)}\n\n"


@router.post("/stream")
async def chat_stream_endpoint(
    req: ChatStreamRequest,
    request: Request,
    x_workspace_id: str | None = Header(default=None),
) -> StreamingResponse:
    ov = req.config.model_dump(exclude_none=True) if req.config else {}
    rc = RuntimeConfig.from_overrides(ov)
    raw_ws = (req.workspace_id or x_workspace_id or "").strip()
    ws_id = sanitize_id(raw_ws, "ws") if raw_ws else ""

    async def event_generator() -> AsyncIterator[str]:
        if not rc.has_llm_key:
            yield _sse_pack(
                {
                    "kind": "error",
                    "code": "MISSING_API_KEY",
                    "content": "尚未配置大模型 API Key。请点击右上角「模型与个人档案」选择服务商预设（如 SiliconFlow / DeepSeek / OpenAI）并填入你的 API Key。",
                }
            )
            return

        allowed, limit_msg = check_default_key_rate_limit(request, ov)
        if not allowed:
            yield _sse_pack(
                {
                    "kind": "error",
                    "code": "RATE_LIMITED",
                    "content": limit_msg,
                }
            )
            return

        store = get_state_store()
        rolling_summary = ""
        active_thread_id = ""

        # Hydrate Workspace memory & Thread context when `workspace_id` is supplied
        if ws_id:
            session_profile = await store.load_workspace(ws_id)
            if req.profile:
                session_profile.update(req.profile)
            if req.board and not session_profile.board.items:
                for b_item in req.board:
                    if isinstance(b_item, dict) and (b_item.get("program_id") or b_item.get("id")):
                        session_profile.board.upsert(
                            str(b_item.get("program_id") or b_item.get("id")),
                            university=str(b_item.get("university") or ""),
                            name=str(b_item.get("name") or ""),
                            label=str(b_item.get("label") or ""),
                            tier=b_item.get("tier"),
                            status=b_item.get("status"),
                            notes=b_item.get("notes"),
                            url=str(b_item.get("url") or ""),
                        )
            if req.thread_id:
                th = await asyncio.to_thread(store.ensure_thread_sync, ws_id, req.thread_id)
                active_thread_id = th["thread_id"]
                rolling_summary, stored_msgs = await asyncio.to_thread(
                    store.get_context_window_sync, ws_id, active_thread_id, 16
                )
                clean_history = stored_msgs or [
                    {"role": m.role, "content": m.content[:3000]} for m in req.history[-16:]
                ]
            else:
                clean_history = [{"role": m.role, "content": m.content[:3000]} for m in req.history[-16:]]
        else:
            session_profile = Profile.from_session(req.profile, req.board)
            clean_history = [{"role": m.role, "content": m.content[:3000]} for m in req.history[-16:]]

        agent_cls = LangGraphDeStudyAgent if req.engine == "langgraph" else DeStudyAgent
        kwargs: dict[str, Any] = {
            "model": rc.llm_model,
            "profile": session_profile,
            "history": clean_history,
            "use_inprocess_tools": True,
            "runtime_config": rc,
        }
        if req.engine == "langgraph":
            kwargs.update(
                {
                    "fast_route": True,
                    "fast_model": rc.effective_fast_model,
                    "rolling_summary": rolling_summary,
                    "workspace_id": ws_id,
                    "thread_id": active_thread_id,
                    "checkpointer": store.checkpointer if active_thread_id else None,
                }
            )

        collected_thinking: list[str] = []
        collected_steps: list[dict[str, Any]] = []
        collected_citations: list[dict[str, Any]] = []
        final_answer = ""
        grounding_status = "verified"
        trace_id = ""

        try:
            async with agent_cls(**kwargs) as agent:
                stream_iter = agent.chat_stream(req.message)
                try:
                    async for ev in stream_iter:
                        if await request.is_disconnected():
                            break
                        if ev.kind == "thinking" and ev.content:
                            collected_thinking.append(str(ev.content))
                        elif ev.kind in ("status", "specialist_status", "tool_call", "tool_result"):
                            collected_steps.append(
                                {
                                    "kind": ev.kind,
                                    "name": ev.name,
                                    "content": ev.content,
                                    "duration_ms": ev.duration_ms,
                                }
                            )
                        elif ev.kind == "citations" and isinstance(ev.content, list):
                            collected_citations = ev.content
                        elif ev.kind == "grounding_status" and isinstance(ev.content, dict):
                            grounding_status = str(ev.content.get("status") or "verified")
                        elif ev.kind == "trace" and isinstance(ev.content, dict):
                            trace_id = str(ev.content.get("trace_id") or "")
                        elif ev.kind == "done":
                            final_answer = str(ev.content or "")

                        yield _sse_pack(
                            {
                                "kind": ev.kind,
                                "name": ev.name,
                                "content": ev.content,
                                "duration_ms": ev.duration_ms,
                            }
                        )
                finally:
                    if hasattr(stream_iter, "aclose"):
                        await stream_iter.aclose()

            # Persist Workspace memory + Thread turn messages & trigger non-blocking rolling summary
            if ws_id and final_answer:
                await store.save_workspace(ws_id, session_profile)
                if active_thread_id:
                    saved_th = await asyncio.to_thread(
                        store.append_turn_messages_sync,
                        ws_id,
                        active_thread_id,
                        req.message,
                        final_answer,
                        thinking="".join(collected_thinking)[:4000],
                        steps=collected_steps[-24:],
                        citations=collected_citations[:8],
                        grounding_status=grounding_status,
                        trace_id=trace_id,
                    )
                    yield _sse_pack({"kind": "thread_meta", "content": saved_th})
                    asyncio.create_task(maybe_refresh_rolling_summary(ws_id, active_thread_id, rc))

        except asyncio.CancelledError:
            return
        except Exception as exc:
            body = getattr(exc, "body", None)
            msg = f"{exc} | {body}" if body and str(body) not in str(exc) else str(exc)
            if rc.llm_api_key and len(rc.llm_api_key) > 6:
                msg = msg.replace(rc.llm_api_key, "***")
            if rc.rag_api_key and len(rc.rag_api_key) > 6:
                msg = msg.replace(rc.rag_api_key, "***")
            print(f"[chat_stream] UPSTREAM_ERROR: {msg}", flush=True)
                msg = msg.replace(rc.rag_api_key, "***")
            yield _sse_pack({"kind": "error", "code": "UPSTREAM_ERROR", "content": f"模型或工具调用出错：{msg}"})

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
