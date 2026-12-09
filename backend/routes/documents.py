"""Local PDF Document Library & Dynamic Program Checklists REST API (DeStudy v3 Milestone 1)."""
from __future__ import annotations

import asyncio
import re
import uuid
from urllib.parse import quote

from fastapi import APIRouter, File, Form, Header, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse

from agent.state_store import get_state_store, sanitize_id
from automation.documents import (
    DOCUMENT_TYPES,
    DocumentTooLargeError,
    InvalidDocumentFormatError,
    PathTraversalBlockedError,
    auto_bind_across_workspace_sync,
    delete_stored_pdf_sync,
    resolve_workspace_doc_path,
    store_uploaded_pdf_sync,
    sync_and_evaluate_checklist_sync,
    verify_document_for_checklist_item,
)
from backend.schemas import (
    ChecklistBindRequest,
    ChecklistCustomItemRequest,
    ChecklistGenerateRequest,
    DocumentUpdateRequest,
)
from settings import DOCUMENTS_DIR

router = APIRouter(prefix="/api", tags=["documents & checklists"])

_SAFE_DOC_ID_RE = re.compile(r"^[A-Za-z0-9_-]{3,64}$")


def _resolve_ws_id(x_workspace_id: str | None, workspace_id_q: str | None = None) -> str:
    raw = (x_workspace_id or workspace_id_q or "").strip()
    if not raw:
        raise HTTPException(status_code=400, detail="Missing X-Workspace-Id header")
    return sanitize_id(raw, "ws")


def _validate_strict_id(raw_id: str, label: str = "doc_id") -> str:
    val = (raw_id or "").strip()
    if not val or ".." in val or "/" in val or "\\" in val or ":" in val or not _SAFE_DOC_ID_RE.match(val):
        raise HTTPException(status_code=400, detail=f"Invalid {label}")
    return val


@router.get("/documents/types")
async def list_document_types() -> dict:
    return {
        "types": [
            {"id": k, "label": v["label"], "default_scope": v["default_scope"]}
            for k, v in DOCUMENT_TYPES.items()
        ]
    }


@router.get("/documents")
async def list_documents(
    doc_type: str | None = Query(default=None),
    target_program_id: str | None = Query(default=None),
    x_workspace_id: str | None = Header(default=None),
    workspace_id: str | None = Query(default=None),
) -> dict:
    ws_id = _resolve_ws_id(x_workspace_id, workspace_id)
    store = get_state_store()
    items = await asyncio.to_thread(
        store.list_documents_sync,
        ws_id,
        doc_type=doc_type,
        target_program_id=target_program_id,
    )
    return {"workspace_id": ws_id, "items": items}


@router.post("/documents", status_code=201)
async def upload_document(
    file: UploadFile = File(...),
    doc_type: str = Form(default="other"),
    label: str = Form(default=""),
    version_tag: str = Form(default="v1"),
    target_program_id: str = Form(default=""),
    auto_bind: bool = Form(default=True),
    x_workspace_id: str | None = Header(default=None),
    workspace_id: str | None = Query(default=None),
) -> dict:
    ws_id = _resolve_ws_id(x_workspace_id, workspace_id)
    raw_bytes = await file.read()
    store = get_state_store()
    try:
        return await asyncio.to_thread(
            store_uploaded_pdf_sync,
            ws_id,
            filename=file.filename or "document.pdf",
            raw_bytes=raw_bytes,
            doc_type=doc_type,
            label=label,
            version_tag=version_tag,
            target_program_id=target_program_id,
            store=store,
            docs_root=DOCUMENTS_DIR,
            auto_bind=auto_bind,
        )
    except InvalidDocumentFormatError as exc:
        raise HTTPException(
            status_code=400,
            detail={"code": "INVALID_PDF_FORMAT", "message": str(exc)},
        ) from exc
    except DocumentTooLargeError as exc:
        raise HTTPException(
            status_code=413,
            detail={"code": "FILE_TOO_LARGE", "message": str(exc)},
        ) from exc


@router.patch("/documents/{doc_id}")
async def update_document_metadata(
    doc_id: str,
    req: DocumentUpdateRequest,
    x_workspace_id: str | None = Header(default=None),
    workspace_id: str | None = Query(default=None),
) -> dict:
    ws_id = _resolve_ws_id(x_workspace_id, workspace_id)
    did = _validate_strict_id(doc_id, "doc_id")
    store = get_state_store()
    updated = await asyncio.to_thread(
        store.update_document_sync,
        ws_id,
        did,
        label=req.label,
        doc_type=req.doc_type,
        version_tag=req.version_tag,
        target_program_id=req.target_program_id,
    )
    if not updated:
        raise HTTPException(status_code=404, detail="Document not found in this workspace")
    await asyncio.to_thread(auto_bind_across_workspace_sync, ws_id, store=store, docs_root=DOCUMENTS_DIR)
    return {"ok": True, "document": updated}


@router.get("/documents/{doc_id}/file")
async def download_or_preview_document(
    doc_id: str,
    x_workspace_id: str | None = Header(default=None),
    workspace_id: str | None = Query(default=None),
) -> FileResponse:
    ws_id = _resolve_ws_id(x_workspace_id, workspace_id)
    did = _validate_strict_id(doc_id, "doc_id")
    store = get_state_store()
    doc = await asyncio.to_thread(store.get_document_sync, ws_id, did)
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found in this workspace")

    try:
        fpath = resolve_workspace_doc_path(ws_id, doc["stored_relpath"], docs_root=DOCUMENTS_DIR)
    except PathTraversalBlockedError as exc:
        raise HTTPException(status_code=403, detail="Document path traversal blocked") from exc

    if not fpath.is_file():
        raise HTTPException(status_code=404, detail="Stored PDF file missing on disk")

    orig_name = str(doc.get("original_filename") or f"{did}.pdf").replace('"', "").replace("\r", "").replace("\n", "")
    encoded_name = quote(orig_name)
    return FileResponse(
        path=fpath,
        media_type="application/pdf",
        headers={
            "X-Content-Type-Options": "nosniff",
            "Content-Disposition": f"inline; filename=\"{did}.pdf\"; filename*=UTF-8''{encoded_name}",
        },
    )


@router.delete("/documents/{doc_id}")
async def delete_document(
    doc_id: str,
    x_workspace_id: str | None = Header(default=None),
    workspace_id: str | None = Query(default=None),
) -> dict:
    ws_id = _resolve_ws_id(x_workspace_id, workspace_id)
    did = _validate_strict_id(doc_id, "doc_id")
    store = get_state_store()
    removed = await asyncio.to_thread(delete_stored_pdf_sync, ws_id, did, store=store, docs_root=DOCUMENTS_DIR)
    if not removed:
        raise HTTPException(status_code=404, detail="Document not found in this workspace")
    return {"ok": True, "deleted_doc_id": did}


# ---------------------------------------------------------------- Dynamic Checklists
@router.get("/checklists/{program_id}")
async def get_program_checklist(
    program_id: str,
    x_workspace_id: str | None = Header(default=None),
    workspace_id: str | None = Query(default=None),
) -> dict:
    ws_id = _resolve_ws_id(x_workspace_id, workspace_id)
    store = get_state_store()
    return await asyncio.to_thread(
        sync_and_evaluate_checklist_sync,
        ws_id,
        program_id,
        store=store,
        docs_root=DOCUMENTS_DIR,
    )


@router.post("/checklists/{program_id}/generate")
async def generate_program_checklist(
    program_id: str,
    req: ChecklistGenerateRequest,
    x_workspace_id: str | None = Header(default=None),
    workspace_id: str | None = Query(default=None),
) -> dict:
    ws_id = _resolve_ws_id(x_workspace_id, workspace_id)
    store = get_state_store()
    return await asyncio.to_thread(
        sync_and_evaluate_checklist_sync,
        ws_id,
        program_id,
        store=store,
        docs_root=DOCUMENTS_DIR,
        force_reset=req.force_reset,
    )


@router.put("/checklists/{program_id}/items/{item_id}/bind")
async def bind_checklist_item_document(
    program_id: str,
    item_id: str,
    req: ChecklistBindRequest,
    x_workspace_id: str | None = Header(default=None),
    workspace_id: str | None = Query(default=None),
) -> dict:
    ws_id = _resolve_ws_id(x_workspace_id, workspace_id)
    iid = _validate_strict_id(item_id, "item_id")
    store = get_state_store()
    item = await asyncio.to_thread(store.get_checklist_item_sync, ws_id, program_id, iid)
    if not item:
        raise HTTPException(status_code=404, detail="Checklist item not found")

    if req.waived:
        await asyncio.to_thread(
            store.update_checklist_binding_sync,
            ws_id,
            program_id,
            iid,
            bound_doc_id=None,
            verify_status="waived",
            verify_note="用户手动标记该项免交/不适用",
        )
    elif req.doc_id:
        did = _validate_strict_id(req.doc_id, "doc_id")
        doc = await asyncio.to_thread(store.get_document_sync, ws_id, did)
        if not doc:
            raise HTTPException(status_code=404, detail="Target document not found in this workspace")
        v_status, v_note = await asyncio.to_thread(
            verify_document_for_checklist_item,
            ws_id,
            doc,
            item,
            docs_root=DOCUMENTS_DIR,
        )
        await asyncio.to_thread(
            store.update_checklist_binding_sync,
            ws_id,
            program_id,
            iid,
            bound_doc_id=did,
            verify_status=v_status,
            verify_note=v_note,
        )
    else:
        await asyncio.to_thread(
            store.update_checklist_binding_sync,
            ws_id,
            program_id,
            iid,
            bound_doc_id=None,
            verify_status="missing",
            verify_note="尚未绑定本地 PDF 材料",
        )

    return await asyncio.to_thread(
        sync_and_evaluate_checklist_sync,
        ws_id,
        program_id,
        store=store,
        docs_root=DOCUMENTS_DIR,
    )


@router.post("/checklists/{program_id}/items", status_code=201)
async def add_custom_checklist_item(
    program_id: str,
    req: ChecklistCustomItemRequest,
    x_workspace_id: str | None = Header(default=None),
    workspace_id: str | None = Query(default=None),
) -> dict:
    ws_id = _resolve_ws_id(x_workspace_id, workspace_id)
    store = get_state_store()
    # Ensure base checklist is hydrated before appending a custom requirement
    await asyncio.to_thread(
        sync_and_evaluate_checklist_sync,
        ws_id,
        program_id,
        store=store,
        docs_root=DOCUMENTS_DIR,
    )
    existing = await asyncio.to_thread(store.list_checklist_items_sync, ws_id, program_id)
    custom_item = {
        "req_key": f"custom_{uuid.uuid4().hex[:8]}",
        "doc_type": req.doc_type if req.doc_type in DOCUMENT_TYPES else "other",
        "scope": req.scope,
        "category": req.category,
        "title": req.title,
        "requirement_note": req.requirement_note,
        "required": req.required,
        "max_size_mb": req.max_size_mb,
        "sort_order": len(existing),
    }
    await asyncio.to_thread(store.upsert_checklist_items_sync, ws_id, program_id, [custom_item])
    return await asyncio.to_thread(
        sync_and_evaluate_checklist_sync,
        ws_id,
        program_id,
        store=store,
        docs_root=DOCUMENTS_DIR,
    )
