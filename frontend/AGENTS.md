# frontend/AGENTS.md

React 19 + TypeScript (`strict: true`) + Vite 6 + Tailwind CSS v4 SPA for the DeStudy workbench.

## Commands & Verification

Run inside `frontend/`:

```bash
npm install        # install dependencies
npm run dev        # Vite dev server on :5173 (proxies /api -> http://127.0.0.1:8000)
npm run build      # typecheck (tsc -b) + production bundle into frontend/dist
npm run preview    # preview production build locally
```

**Verification gate**: Always run `npm run build` after modifying any file under `frontend/src/` (`tsc -b` is the authoritative typecheck; there is no separate ESLint script).

## Key Files & Contracts

- `frontend/src/lib/api.ts`: All REST calls and SSE consumers (`streamChat()`, automation run SSE monitor, document/credential/status APIs).
- `frontend/src/lib/storage.ts`: Browser `localStorage` persistence for `workspace_id`, active thread, profile, shortlist board, wizard answers, and BYOK config.
- `frontend/src/lib/types.ts`: Shared TypeScript interfaces mirroring `backend/schemas.py`.
- `frontend/src/App.tsx`: Top-level workspace layout coordinating advisor chat, program explorer, toolkit, guided wizard, automation workbench, and observability views.

## Rules & Gotchas

- **Workspace header isolation**: Do not call `fetch("/api/...")` directly with bare headers; always attach `X-Workspace-Id` via `wsHeaders()` in `frontend/src/lib/api.ts` so multi-tenant state stays isolated per browser workspace.
- **BYOK & secret isolation**: Do not persist `llm_api_key` or `rag_api_key` to any backend workspace endpoint; keep them in browser `localStorage` via `storage.saveConfig()` (`frontend/src/lib/storage.ts`) and pass them only inside per-request payloads. Portal/IMAP passwords go solely to credential vault write endpoints (`frontend/src/components/CredentialVaultModal.tsx`) and are never read back in plaintext.
- **SSE stream separation**: In `streamChat()` (`frontend/src/lib/api.ts`), keep `thinking` deltas separate from user-visible `token` deltas, and handle all structured events (`specialist_status`, `tool_call`, `tool_result`, `citations`, `profile_update`, `board_update`, `grounding_status`, `thread_meta`, `trace`).
- **Schema parity**: Whenever adding or renaming fields in `frontend/src/lib/types.ts`, verify the matching Pydantic models in `backend/schemas.py`.
- **Single-port serving**: `backend/app.py` serves compiled static files from `frontend/dist` and rejects `/api/*` from the SPA fallback. If verifying changes at `http://localhost:8000` instead of Vite `:5173`, run `npm run build` first.
