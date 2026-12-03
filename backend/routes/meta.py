"""Health, provider presets (no secrets), and multi-tenant privacy-safe observability endpoints."""
from __future__ import annotations

import json

from fastapi import APIRouter, Header, Query

from agent.state_store import sanitize_id
from agent.tracer import load_traces, summarize_traces
from mcp_server import tools
from rag.providers import resolve_rag_provider
from rag.resilience import get_resilience_stats
from rag.retriever import get_retriever
from rag.vector_store import get_vector_store
from settings import (
    EMBED_MODEL,
    OPENAI_FAST_MODEL,
    OPENAI_MODEL,
    PROVIDER_PRESETS,
    RERANK_MODEL,
    ROOT,
    VECTORS_PATH,
    server_has_default_llm_key,
)

router = APIRouter(prefix="/api", tags=["meta"])


def _latest_eval_result(prefix: str) -> dict | list | None:
    res_dir = ROOT / "evaluation" / "results"
    if not res_dir.exists():
        return None
    files = sorted(res_dir.glob(f"{prefix}_*.json"))
    if not files:
        return None
    try:
        return json.loads(files[-1].read_text(encoding="utf-8"))
    except Exception:
        return None


@router.get("/health")
async def health_check() -> dict:
    retr = get_retriever()
    vstore = get_vector_store()
    rag_mode, _ = resolve_rag_provider()
    stats = tools.get_program_stats()
    return {
        "status": "ok",
        "version": "2.5.0",
        "server_has_default_key": server_has_default_llm_key(),
        "default_llm_model": OPENAI_MODEL,
        "rag_active_mode": rag_mode,
        "chunks_count": len(retr.chunks),
        "vectors_ready": vstore is not None and VECTORS_PATH.exists(),
        "vector_dim": vstore.dim if vstore else 0,
        "total_programs": stats["total_programs"],
        "distinct_universities": stats["distinct_universities"],
    }


@router.get("/presets")
async def list_presets() -> dict:
    return {
        "server_has_default_key": server_has_default_llm_key(),
        "defaults": {
            "llm_model": OPENAI_MODEL,
            "fast_llm_model": OPENAI_FAST_MODEL,
            "embed_model": EMBED_MODEL,
            "rerank_model": RERANK_MODEL,
        },
        "presets": PROVIDER_PRESETS,
    }


@router.get("/observability")
async def observability_dashboard(
    x_workspace_id: str | None = Header(default=None),
    workspace_id: str | None = Query(default=None),
) -> dict:
    """Multi-tenant observability:
    - `summary` & `resilience`: global redacted system metrics (zero private Q&A text exposed).
    - `recent_traces`: strictly scoped to the caller's `X-Workspace-Id` (with full Waterfall `node_spans` & `tool_spans`).
    """
    global_traces = load_traces(300, workspace_id=None)
    summary = summarize_traces(global_traces)

    raw_ws = (x_workspace_id or workspace_id or "").strip()
    if raw_ws:
        ws_id = sanitize_id(raw_ws, "ws")
        personal_traces = list(reversed(load_traces(30, workspace_id=ws_id)))
    else:
        ws_id = ""
        personal_traces = []

    return {
        "workspace_id": ws_id,
        "summary": summary,
        "resilience": get_resilience_stats(),
        "recent_traces": personal_traces,
        "benchmarks": {
            "retrieval": _latest_eval_result("retrieval"),
            "e2e": _latest_eval_result("e2e"),
            "agent": _latest_eval_result("agent"),
        },
    }
