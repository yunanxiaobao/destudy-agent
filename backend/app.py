"""DeStudy v2.5 FastAPI Server — async REST + SSE API + Multi-Tenant SQLite Store + SPA hosting.

Development:
    uvicorn backend.app:app --reload --port 8000
Production:
    python -m backend.app
"""
from __future__ import annotations

import os
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from agent.state_store import get_state_store
from backend.routes import chat, meta, programs, toolkit, wizard, workspace
from data_pipeline.programs_db import build_db
from rag.resilience import CLIENT_POOL
from rag.retriever import get_retriever
from rag.vector_store import get_vector_store
from settings import FRONTEND_DIST_DIR, PROGRAMS_DB_PATH


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # Pre-warm SQLite DBs, BM25 index, and lock-free vector store on server boot (0ms first-turn penalty!)
    if not PROGRAMS_DB_PATH.exists():
        build_db(PROGRAMS_DB_PATH)
    get_state_store()
    get_retriever()
    get_vector_store()
    try:
        yield
    finally:
        await CLIENT_POOL.aclose_all()


app = FastAPI(
    title="DeStudy Agent API",
    version="2.5.0",
    description="Open-source German Master's Application Multi-Agent Platform (FastAPI + LangGraph v2.5 + MCP v2)",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(meta.router)
app.include_router(workspace.router)
app.include_router(wizard.router)
app.include_router(chat.router)
app.include_router(programs.router)
app.include_router(toolkit.router)

if FRONTEND_DIST_DIR.exists() and (FRONTEND_DIST_DIR / "index.html").exists():
    assets_dir = FRONTEND_DIST_DIR / "assets"
    if assets_dir.exists():
        app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

    @app.get("/{full_path:path}", include_in_schema=False)
    async def serve_spa(full_path: str):
        candidate = (FRONTEND_DIST_DIR / full_path).resolve()
        if full_path and candidate.is_file() and str(candidate).startswith(str(FRONTEND_DIST_DIR.resolve())):
            return FileResponse(candidate)
        return FileResponse(FRONTEND_DIST_DIR / "index.html")


if __name__ == "__main__":
    import uvicorn

    host = os.getenv("HOST", "0.0.0.0")
    port = int(os.getenv("PORT", "8000"))
    uvicorn.run("backend.app:app", host=host, port=port, reload=False)
