# AGENTS.md

DeStudy (v3) is an open-source German Master's application AI advisor and local portal automation workbench.
Stack: Python 3.11+ (FastAPI + LangGraph multi-specialist CRAG + MCP v2 + SQLite WAL + Playwright) and React 19 + TypeScript + Vite + Tailwind v4 (`frontend/`).
Current phase: maintaining the multi-tenant advisor, offline-testable portal automation (`uni-assist`, `hisinone`, generic LLM fallback), and read-only status tracker with zero auto-submission and zero secret leakage.

## Commands & Verification

Use `.venv/Scripts/python` on Windows or `.venv/bin/python` on macOS/Linux (`Makefile` defaults to `.venv/bin/python`).

```bash
# Install Python deps (lightweight default; no local PyTorch required)
uv venv .venv --python 3.13
uv pip install --python .venv -r requirements.txt

# Dev servers (two terminals; Vite :5173 proxies /api -> :8000)
.venv/Scripts/python -m uvicorn backend.app:app --reload --port 8000
cd frontend && npm install && npm run dev

# Frontend typecheck + production bundle (served by backend.app at :8000)
cd frontend && npm run build

# Full test suite (60 tests; offline, no API keys required)
.venv/Scripts/python -m pytest -v

# Single test file or test case (preferred during iteration)
.venv/Scripts/python -m pytest tests/test_v3_milestone1.py -v
.venv/Scripts/python -m pytest tests/test_tools.py -k test_convert_grade -v

# Rebuild SQLite program catalog after editing data/programs.yaml or data_pipeline/sources.yaml
.venv/Scripts/python -m data_pipeline.programs_db

# MCP server (stdio / Streamable HTTP on :8765) & offline evals
.venv/Scripts/python -m mcp_server.server --http
.venv/Scripts/python -m evaluation.eval_retrieval --k 5
```

**Verification gate**: Before finishing any task, run the relevant single-file `pytest` tests and full `pytest -v` for backend/agent/automation changes, and `cd frontend && npm run build` (`tsc -b && vite build`) for any frontend change.

## Architecture Entry Points

- `backend/app.py` & `backend/routes/`: FastAPI app, lifespan pre-warming, local-only CORS, REST + SSE routes, and SPA hosting from `frontend/dist`.
- `settings.py`: Environment defaults, provider presets, and per-request immutable `RuntimeConfig.from_overrides()`.
- `agent/langgraph_agent.py`, `agent/router.py`, `agent/specialists.py`, `agent/tool_runner.py`, `agent/wizard_engine.py`: Hybrid pre-router, parallel LangGraph `Send` specialists, in-process tool execution, and guided diagnosis wizard.
- `agent/state_store.py`: Workspace-scoped SQLite WAL state (`threads`, `messages`, `workspaces`, `traces`, LangGraph checkpoints, documents, automation runs).
- `rag/retriever.py`, `rag/providers.py`, `rag/vector_store.py`, `rag/live_page.py`: Pluggable RAG (`auto` | `api` | `local` | `bm25`), lock-free `NumpyVectorStore`, and SSRF-safe live URL/PDF reader.
- `mcp_server/server.py` & `mcp_server/tools.py`: Pure-function domain tools shared in-process by `agent/tool_runner.py` and exposed over MCP v2.
- `prompts/`: System, routing, rewrite, extraction, and citation prompt templates loaded via `settings.load_prompt()`.

## Subdirectory Guides

- Working in `frontend/`? Read `frontend/AGENTS.md` first.
- Working in `automation/` (Playwright, credentials vault, PDF library, IMAP/status polling)? Read `automation/AGENTS.md` first.

## Cross-Cutting Rules & Gotchas

- **Zero secret persistence**: Do not store BYOK `llm_api_key`/`rag_api_key` in SQLite, traces, or disk files; pass them per request via `RuntimeConfig` (`settings.py`). Do not store portal/IMAP passwords outside `CompositeCredentialVault` (`automation/vault.py`).
- **Never auto-submit portals**: Do not add a `submit()` method to `PortalAdapter` or click final submit buttons in automation; pause at `ready_for_user_submit` via `SafePageDriver` (`automation/contracts.py`, `automation/browser_manager.py`).
- **SSRF & path-traversal boundaries**: Do not fetch user-provided URLs directly with `httpx`; call `fetch_official_page()` / `validate_public_url()` in `rag/live_page.py`. Always resolve workspace files through `resolve_workspace_doc_path()` (`automation/documents.py`) or `resolve_snapshot_file_path()` (`automation/browser_manager.py`).
- **Local-only CORS**: Do not widen `LOCAL_ALLOWED_ORIGINS` in `backend/app.py` to `*`—v3 exposes local vault, document, and Playwright routes.
- **Do not hand-edit generated data**: Never edit `data/programs.db`, `data/vectors.npz`, or runtime SQLite/vault/profile files directly. Edit `data/programs.yaml` or `data_pipeline/sources.yaml` and run `data_pipeline/programs_db.py` (merge precedence: `data/programs.yaml` > `data/extracted_programs.json` > `data/daad_programs.json`).
- **Test prerequisites & scheduler guard**: `tests/test_v3_milestone2.py` through `tests/test_v3_milestone4.py` run headless Playwright against local static fixtures (`tests/fixtures/`) using Playwright Chromium, Chrome, or Edge. `settings.py` automatically disables `ENABLE_STATUS_SCHEDULER` under `pytest`.
- **Single-port SPA cache**: When testing via `http://localhost:8000` after editing `frontend/`, rebuild with `cd frontend && npm run build`; `backend/app.py` serves static assets from `frontend/dist`.

## Git Workflow (All-PR)

- Never edit or commit directly on `main` or `master`. If currently on `main`, create a feature branch (`feat/<short-name>` or `fix/<short-name>`) before making changes.
- If already on a feature branch for the current task, stay on it and make small, atomic commits.
- After completing changes and passing verification, push the branch and open a **Draft PR** (`gh pr create --draft` or GitHub MCP), then share the PR link for human review. Do not ask whether to merge locally or open a PR.
- Never run `git merge`, `git rebase`, or `git push --force` without explicit human approval. Final review is performed by the user; once the user approves the PR, the agent merges it (e.g., via `gh pr merge` or GitHub MCP).
