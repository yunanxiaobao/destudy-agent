"""Zero-Leak Secure Credentials Metadata & Vault API (DeStudy v3 Milestone 1).

Security Invariants:
  - Accepts secrets via Pydantic `SecretStr` and stores directly into `CompositeCredentialVault`
    (native OS `keyring` preferred, automatic `AES-256-GCM` file vault fallback).
  - SQLite `credentials_meta` stores ONLY metadata (`credential_id`, `portal_key`, `login_account`, etc.).
  - Idempotent Upsert on `(workspace_id, portal_key, login_account)`.
  - Zero endpoints ever return or echo plaintext passwords.
"""
from __future__ import annotations

import asyncio
import uuid

from fastapi import APIRouter, Header, HTTPException, Query

from agent.state_store import get_state_store, sanitize_id
from automation.adapters import AdapterNotAvailableInMilestoneError
from automation.browser_manager import PortalSessionBusyError
from automation.runner import get_automation_runner
from automation.vault import get_credential_vault
from backend.schemas import CredentialUpsertRequest

router = APIRouter(prefix="/api/credentials", tags=["credentials"])


def _resolve_ws_id(x_workspace_id: str | None, workspace_id_q: str | None = None) -> str:
    raw = (x_workspace_id or workspace_id_q or "").strip()
    if not raw:
        raise HTTPException(status_code=400, detail="Missing X-Workspace-Id header")
    return sanitize_id(raw, "ws")


@router.get("")
async def list_credentials(
    portal_type: str | None = Query(default=None),
    portal_key: str | None = Query(default=None),
    x_workspace_id: str | None = Header(default=None),
    workspace_id: str | None = Query(default=None),
) -> dict:
    ws_id = _resolve_ws_id(x_workspace_id, workspace_id)
    store = get_state_store()
    vault = get_credential_vault()
    status_info = await asyncio.to_thread(vault.probe_status)
    items = await asyncio.to_thread(
        store.list_credentials_meta_sync,
        ws_id,
        portal_type=portal_type,
        portal_key=portal_key,
    )
    return {
        "workspace_id": ws_id,
        "vault_backend": status_info["active_backend"],
        "vault": status_info,
        "items": items,
    }


@router.post("")
async def upsert_credential(
    req: CredentialUpsertRequest,
    x_workspace_id: str | None = Header(default=None),
    workspace_id: str | None = Query(default=None),
) -> dict:
    ws_id = _resolve_ws_id(x_workspace_id, workspace_id)
    raw_secret = req.secret.get_secret_value()
    if not raw_secret or not raw_secret.strip():
        raise HTTPException(status_code=400, detail="Credential secret cannot be empty")

    store = get_state_store()
    vault = get_credential_vault()

    def _upsert_sync() -> dict:
        existing = store.find_credential_meta_by_account_sync(ws_id, req.portal_key, req.login_account)
        cid = existing["credential_id"] if existing else f"cred-{uuid.uuid4().hex[:12]}"
        backend_used = vault.store_secret(cid, raw_secret)
        meta = store.upsert_credential_meta_sync(
            ws_id,
            credential_id=cid,
            portal_type=req.portal_type,
            portal_key=req.portal_key,
            display_name=req.display_name or req.portal_key,
            portal_url=req.portal_url,
            login_account=req.login_account,
            vault_backend=backend_used,
        )

        resumed_run = None
        should_spawn_runner = False
        resume_portal_key = req.portal_key
        if req.resume_run_id:
            run = store.get_automation_run_sync(ws_id, req.resume_run_id)
            if run and run["status"] == "paused" and run["suspend_reason"] == "need_credential":
                resumed_run = store.update_automation_run_sync(
                    ws_id,
                    run["run_id"],
                    status="queued",
                    suspend_reason="",
                    credential_id=cid,
                    current_step="已安全录入并加密绑定门户凭证，挂起已解除，正在恢复自动执行…",
                    actor="system",
                )
                should_spawn_runner = True

        return {
            "ok": True,
            "operation": "updated" if existing else "created",
            "credential": meta,
            "resumed_run": resumed_run,
            "_spawn": should_spawn_runner,
            "_portal_key": resume_portal_key,
        }

    result = await asyncio.to_thread(_upsert_sync)
    should_spawn = bool(result.pop("_spawn", False))
    p_key = str(result.pop("_portal_key", req.portal_key))

    if should_spawn and req.auto_launch_resumed and result.get("resumed_run"):
        rid = result["resumed_run"]["run_id"]
        try:
            get_automation_runner().launch_run(ws_id, rid, portal_key=p_key)
        except (AdapterNotAvailableInMilestoneError, PortalSessionBusyError):
            pass

    return result


@router.delete("/{credential_id}")
async def delete_credential(
    credential_id: str,
    x_workspace_id: str | None = Header(default=None),
    workspace_id: str | None = Query(default=None),
) -> dict:
    ws_id = _resolve_ws_id(x_workspace_id, workspace_id)
    store = get_state_store()
    vault = get_credential_vault()

    def _delete_sync() -> dict:
        removed_meta = store.delete_credential_meta_sync(ws_id, credential_id)
        if not removed_meta:
            raise HTTPException(status_code=404, detail="Credential not found in this workspace")
        secret_deleted = vault.delete_secret(
            removed_meta["credential_id"],
            backend_hint=removed_meta.get("vault_backend"),
        )
        return {
            "ok": True,
            "deleted_credential_id": removed_meta["credential_id"],
            "vault_purged": secret_deleted,
        }

    return await asyncio.to_thread(_delete_sync)
