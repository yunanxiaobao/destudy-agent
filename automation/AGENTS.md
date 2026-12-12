# automation/AGENTS.md

Local end-to-end portal automation workbench (Playwright persistent sessions, zero-leak credential vault, local PDF library, and read-only IMAP/portal status tracking).

## Commands & Verification

All automation tests run offline against local `127.0.0.1` static fixture servers (`tests/fixtures/`) with zero external network or LLM API keys:

```bash
# Milestone 1: CORS, credential vault, PDF security, checklist, submission safety gate
.venv/Scripts/python -m pytest tests/test_v3_milestone1.py -v

# Milestone 2: uni-assist Playwright E2E, pause/resume (CAPTCHA/payment), cookie reuse, window close
.venv/Scripts/python -m pytest tests/test_v3_milestone2.py -v

# Milestone 3: HISinOne self-registration, generic LLM fallback, adversarial submit/exfil blocks
.venv/Scripts/python -m pytest tests/test_v3_milestone3.py -v

# Milestone 4: IMAP read-only watcher, portal status poller, scheduler overdue catch-up
.venv/Scripts/python -m pytest tests/test_v3_milestone4.py -v
```

## Key Modules

- `automation/contracts.py`: `PortalAdapter` protocol, `SubmissionSafetyGate`, `ReadOnlyStatusGuard`, `should_advance_board_stage()`, and run/stage state enums.
- `automation/browser_manager.py`: Dedicated background event loop (`WindowsProactorEventLoopPolicy` on Windows), per-`(workspace_id, portal_key)` mutex, browser fallback (`chromium` -> `chrome` -> `msedge`), and `SafePageDriver`.
- `automation/vault.py`: `CompositeCredentialVault` (OS `keyring` priority -> `AES-256-GCM` fallback with `credential_id` AAD) and `SECRET_REDACTOR` log filter.
- `automation/documents.py`: Local PDF store, magic-header check, workspace path-traversal guard, and dynamic program checklist evaluator.
- `automation/runner.py`: Checkpointed pause/resume state machine and cross-loop `RUN_EVENT_BROKER` for SSE monitoring.
- `automation/adapters/`: Portal adapters (`uni_assist.py`, `hisinone.py`, `generic_llm.py`, `_shared.py`).
- `automation/imap_watcher.py`, `automation/portal_status_poller.py`, `automation/status_classifier.py`, `automation/status_scheduler.py`: Read-only application status tracking.

## Non-Negotiable Red Lines

- **Zero auto-submission**: Never add a `submit()` method to `PortalAdapter` (`automation/contracts.py`) or click final submission controls. Terminal automation step is `capture_pre_submit_review()` -> `ready_for_user_submit`; transitioning to `user_submitted` requires `actor="human_user_confirmation"`.
- **Always use `SafePageDriver`**: Do not call raw Playwright `page.click()` or Enter key presses inside adapters or pollers; always route interactions through `SafePageDriver` (`automation/browser_manager.py`) so both static and live-DOM `SubmissionSafetyGate` / `ReadOnlyStatusGuard` checks run on the owning browser event loop.
- **Zero secret leakage**: Never write plaintext passwords to SQLite (`agent/state_store.py`), REST responses, SSE payloads, trace logs, or LLM prompts. Retrieve secrets only via `retrieve_secret_for_executor()` (`automation/vault.py`) from an allowlisted executor caller, and preserve `SECRET_REDACTOR` scrubbing on logs and `RUN_EVENT_BROKER`.
- **Strict workspace file isolation**: Do not construct document or screenshot paths with raw string joins; validate PDFs with `is_valid_pdf_bytes()` and resolve paths via `resolve_workspace_doc_path()` (`automation/documents.py`) or `resolve_snapshot_file_path()` (`automation/browser_manager.py`).
- **Read-only status tracking & monotonic stages**: Never mutate, withdraw, or edit applications during status polling (`ReadOnlyStatusGuard` in `automation/contracts.py`); always gate board stage updates with `should_advance_board_stage()` so out-of-order emails or polls never regress terminal states (`admitted`/`rejected`).
- **Session lock cleanup**: Preserve the browser window `close` listener in `automation/browser_manager.py` so manual window closure during `paused`/`ready_for_user_submit` immediately cancels the run and releases the `(workspace_id, portal_key)` lock.
