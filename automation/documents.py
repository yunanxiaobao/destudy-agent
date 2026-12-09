"""Local PDF Document Library, Path-Traversal-Safe File Storage, Dynamic Program Checklists & Readiness Gate."""
from __future__ import annotations

import hashlib
import os
import re
import uuid
from pathlib import Path
from typing import Any, Mapping

from agent.state_store import SessionStateStore, sanitize_id
from automation.contracts import detect_portal_adapter
from mcp_server import tools
from settings import DEFAULT_PORTAL_MAX_PDF_MB, DOCUMENTS_DIR, MAX_DOCUMENT_UPLOAD_MB

DOCUMENT_TYPES: dict[str, dict[str, str]] = {
    "passport": {"label": "护照个人信息页 (Passport)", "default_scope": "common"},
    "aps_cert": {"label": "APS 审核证书 / 豁免证明", "default_scope": "common"},
    "transcript": {"label": "官方中英文成绩单与评分说明", "default_scope": "common"},
    "degree_certificate": {"label": "在读证明 / 毕业证与学位证公证", "default_scope": "common"},
    "cv": {"label": "表格式英文学术简历 (Tabular CV)", "default_scope": "common"},
    "language_cert": {"label": "语言标化成绩单 (IELTS / TOEFL / TestDaF)", "default_scope": "common"},
    "gre_cert": {"label": "GRE 官方成绩单", "default_scope": "common"},
    "motivation_letter": {"label": "动机信 (Motivation Letter)", "default_scope": "program_specific"},
    "module_handbook": {"label": "英文课程描述 / 模块手册 (Module Handbook)", "default_scope": "program_specific"},
    "vpd": {"label": "uni-assist VPD 预审文件", "default_scope": "program_specific"},
    "recommendation_letter": {"label": "学术推荐信 (Recommendation Letter)", "default_scope": "program_specific"},
    "writing_sample": {"label": "英文学术写作样本 / Exposé", "default_scope": "program_specific"},
    "other": {"label": "其他补充申请材料", "default_scope": "program_specific"},
}


class InvalidDocumentFormatError(ValueError):
    """Raised when an uploaded file is empty or lacks a valid PDF magic header."""


class DocumentTooLargeError(ValueError):
    """Raised when an uploaded file exceeds the local repository upload cap."""


class PathTraversalBlockedError(PermissionError):
    """Raised when a document path attempts to escape the caller's workspace directory."""


def is_valid_pdf_bytes(raw_bytes: bytes) -> bool:
    if not raw_bytes or len(raw_bytes) < 8:
        return False
    stripped = raw_bytes.lstrip(b"\xef\xbb\xbf")
    return stripped[:5] == b"%PDF-"


def resolve_workspace_doc_path(
    workspace_id: str,
    stored_relpath: str,
    *,
    docs_root: Path = DOCUMENTS_DIR,
) -> Path:
    """Strictly resolve `stored_relpath` inside `docs_root/<ws_id>/` and block path traversal."""
    ws_id = sanitize_id(workspace_id, "ws")
    rel_clean = (stored_relpath or "").strip().replace("\\", "/")
    if not rel_clean or rel_clean.startswith("/") or ":" in rel_clean:
        raise PathTraversalBlockedError("Invalid document relative path")

    parts = [p for p in rel_clean.split("/") if p]
    if any(p in (".", "..") for p in parts) or len(parts) != 2 or parts[0] != ws_id:
        raise PathTraversalBlockedError("Document path escapes workspace scope")

    root_resolved = Path(docs_root).resolve()
    ws_dir_resolved = (root_resolved / ws_id).resolve()
    candidate = (root_resolved / Path(*parts)).resolve()

    if not candidate.is_relative_to(ws_dir_resolved):
        raise PathTraversalBlockedError("Document path traversal blocked")
    return candidate


def store_uploaded_pdf_sync(
    workspace_id: str,
    *,
    filename: str,
    raw_bytes: bytes,
    doc_type: str,
    label: str = "",
    version_tag: str = "v1",
    target_program_id: str = "",
    store: SessionStateStore,
    docs_root: Path = DOCUMENTS_DIR,
    max_upload_mb: float = MAX_DOCUMENT_UPLOAD_MB,
    auto_bind: bool = True,
) -> dict[str, Any]:
    ws_id = sanitize_id(workspace_id, "ws")
    clean_name = Path(filename or "document.pdf").name.strip() or "document.pdf"
    if not clean_name.lower().endswith(".pdf") or not is_valid_pdf_bytes(raw_bytes):
        raise InvalidDocumentFormatError("仅支持上传真实有效的 PDF 文件（需具备 .pdf 后缀及 %PDF- 文件头）")

    max_bytes = int(max_upload_mb * 1024 * 1024)
    if len(raw_bytes) > max_bytes:
        raise DocumentTooLargeError(
            f"文件大小 ({len(raw_bytes) / (1024 * 1024):.2f} MB) 超过本地材料库单文件上限 {max_upload_mb:g} MB"
        )

    dtype = doc_type.strip() if doc_type and doc_type.strip() in DOCUMENT_TYPES else "other"
    doc_id = f"doc-{uuid.uuid4().hex[:12]}"
    relpath = f"{ws_id}/{doc_id}.pdf"
    dest_path = resolve_workspace_doc_path(ws_id, relpath, docs_root=docs_root)
    dest_path.parent.mkdir(parents=True, exist_ok=True)

    tmp_path = dest_path.parent / f".{doc_id}.{uuid.uuid4().hex[:6]}.tmp"
    tmp_path.write_bytes(raw_bytes)
    os.replace(tmp_path, dest_path)

    sha256_hex = hashlib.sha256(raw_bytes).hexdigest()
    default_label = DOCUMENT_TYPES[dtype]["label"]
    final_label = (label or "").strip() or f"{default_label} ({clean_name})"

    doc_meta = store.insert_document_sync(
        ws_id,
        doc_id=doc_id,
        doc_type=dtype,
        label=final_label,
        version_tag=(version_tag or "v1").strip() or "v1",
        target_program_id=(target_program_id or "").strip(),
        original_filename=clean_name,
        stored_relpath=relpath,
        mime_type="application/pdf",
        size_bytes=len(raw_bytes),
        sha256=sha256_hex,
    )

    auto_bound_count = 0
    if auto_bind:
        auto_bound_count = auto_bind_across_workspace_sync(
            ws_id,
            store=store,
            docs_root=docs_root,
            only_program_id=doc_meta["target_program_id"] or None,
        )

    return {"document": doc_meta, "auto_bound_items": auto_bound_count}


def delete_stored_pdf_sync(
    workspace_id: str,
    doc_id: str,
    *,
    store: SessionStateStore,
    docs_root: Path = DOCUMENTS_DIR,
) -> dict[str, Any] | None:
    ws_id = sanitize_id(workspace_id, "ws")
    removed = store.delete_document_sync(ws_id, doc_id)
    if not removed:
        return None
    try:
        fpath = resolve_workspace_doc_path(ws_id, removed["stored_relpath"], docs_root=docs_root)
        if fpath.is_file():
            fpath.unlink()
    except Exception:
        pass
    return removed


def _infer_bachelor_region(profile_data: Mapping[str, Any]) -> tuple[str, str, bool]:
    """Return `(bachelor_region, joint_mode, aps_exempt)` from ApplicantProfile dictionary."""
    raw_bg = str(profile_data.get("bachelor_background") or profile_data.get("bachelor_region") or "").lower()
    raw_aps = str(profile_data.get("aps_status") or "").lower()
    joint_mode = str(profile_data.get("joint_mode") or "").lower()

    if any(k in raw_bg for k in ("germany", "德国本土", "德本")):
        return "germany", "", True
    if any(k in raw_bg for k in ("overseas", "hk_mo_tw", "海外", "海本", "港", "澳", "台", "英国", "美本")):
        return "overseas", "", True
    if "免" in raw_aps and "2+2" not in raw_bg:
        return "overseas", "", True
    if any(k in raw_bg for k in ("joint", "合办", "2+2", "3+1", "cdhaw")):
        if "2+2" in raw_bg or "2plus2" in joint_mode:
            return "joint_program", "2plus2_overseas", False
        if "cdhaw" in raw_bg or "团体" in raw_bg:
            return "joint_program", "cdhaw_group", False
        return "joint_program", joint_mode, False
    return "cn_mainland", "", False


def build_dynamic_checklist_template(
    program_id: str,
    *,
    program: Mapping[str, Any] | None = None,
    profile_data: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Build structured checklist rows separating universal (`common`) vs `program_specific` materials."""
    prog = dict(program or {})
    prof = dict(profile_data or {})
    portal_info = detect_portal_adapter(prog or {"id": program_id})
    region, joint_mode, aps_exempt = _infer_bachelor_region(prof)
    prog_title = (
        f"{prog.get('university', '')} {prog.get('name', '')}".strip()
        or program_id
    )

    items: list[dict[str, Any]] = [
        {
            "req_key": "passport",
            "doc_type": "passport",
            "scope": "common",
            "category": "身份证明",
            "title": "有效期内的护照个人信息页扫描件 (Passport)",
            "requirement_note": "确保签名页清晰完整，有效期限覆盖目标入学学期。",
            "required": True,
            "max_size_mb": 5.0,
        },
        {
            "req_key": "transcript",
            "doc_type": "transcript",
            "scope": "common",
            "category": "学历与成绩公证",
            "title": "官方中英文成绩单 + 学校官方评分体系说明 (Transcript & Grading Scale)",
            "requirement_note": "须注明满分与最低及格分以供巴伐利亚公式折算；uni-assist 院校请核实公证件/学信网要求。",
            "required": True,
            "max_size_mb": DEFAULT_PORTAL_MAX_PDF_MB,
        },
        {
            "req_key": "degree_certificate",
            "doc_type": "degree_certificate",
            "scope": "common",
            "category": "学历与成绩公证",
            "title": "中英文在读证明（或毕业证 & 学位证公证件）",
            "requirement_note": "应届生提交教务处盖章中英文在读证明；往届生提交毕业证与学士学位证公证件。",
            "required": True,
            "max_size_mb": DEFAULT_PORTAL_MAX_PDF_MB,
        },
        {
            "req_key": "cv",
            "doc_type": "cv",
            "scope": "common",
            "category": "个人履历",
            "title": "表格式英文学术简历 (Tabular CV)",
            "requirement_note": "德国高校要求无缝时间线（Lückenloser Lebenslauf），按教育、科研/实习、技能清晰排版。",
            "required": True,
            "max_size_mb": 5.0,
        },
        {
            "req_key": "language_cert",
            "doc_type": "language_cert",
            "scope": "common",
            "category": "语言标化证明",
            "title": "语言能力官方成绩单 (IELTS / TOEFL / TestDaF)",
            "requirement_note": str(
                prog.get("language_requirement")
                or "请核对项目英语 C1/B2 或德语具体小分及有效期要求。"
            ),
            "required": True,
            "max_size_mb": 5.0,
        },
    ]

    # APS requirement tailored by program & applicant background
    aps_req_flag = bool(prog.get("aps_required", True)) and not aps_exempt
    if aps_req_flag:
        if region == "joint_program" and joint_mode == "2plus2_overseas":
            aps_title = "APS 免面谈豁免证明核实函 (Befreiungsbescheinigung)"
            aps_note = "2+2 获海外学位合办生需提前向 APS 核实豁免函，并同时附上国内外两阶段完整成绩单。"
        elif region == "joint_program" and joint_mode == "cdhaw_group":
            aps_title = "中德合作办学团体审核证明 (APS P/S 程序)"
            aps_note = "通过中方高校国际处统一递交团体审核。"
        else:
            aps_title = "APS 留德人员审核部数字/纸质审核证书 (C-Verfahren)"
            aps_note = "中国大陆本科申请德国硕士法定前置门槛；部分高校（如 Freiburg）截止日后不接受补交。"
        items.insert(
            1,
            {
                "req_key": "aps_cert",
                "doc_type": "aps_cert",
                "scope": "common",
                "category": "法定前置审核 (APS)",
                "title": aps_title,
                "requirement_note": aps_note,
                "required": True,
                "max_size_mb": 5.0,
            },
        )

    # GRE requirement if program specifies mandatory / recommended / optional
    gre_policy = str(prog.get("gre_policy") or "unknown").lower()
    if gre_policy in ("mandatory", "recommended", "optional"):
        items.append(
            {
                "req_key": "gre_cert",
                "doc_type": "gre_cert",
                "scope": "common",
                "category": f"GRE 标化 ({gre_policy.upper()})",
                "title": "GRE General Test 官方成绩报告单",
                "requirement_note": str(prog.get("gre_requirement") or "请核对官方 ETS 机构代码提前完成送分。"),
                "required": gre_policy == "mandatory",
                "max_size_mb": 5.0,
            }
        )

    # Program-specific materials
    items.append(
        {
            "req_key": "motivation_letter",
            "doc_type": "motivation_letter",
            "scope": "program_specific",
            "category": "项目专属文书",
            "title": f"针对「{prog_title}」的动机信 (Motivation Letter)",
            "requirement_note": "建议 1–2 页，聚焦先修课程契合度、研究兴趣与该项目课程设置的具体匹配点（支持多版本独立绑定）。",
            "required": True,
            "max_size_mb": 5.0,
        }
    )
    items.append(
        {
            "req_key": "module_handbook",
            "doc_type": "module_handbook",
            "scope": "program_specific",
            "category": "先修课学分核验",
            "title": "英文课程描述 / 本科模块手册 (Module Handbook / Modulhandbuch)",
            "requirement_note": "德国硕士先修 ECTS 审核核心依据，须列明每门专业课教学大纲、学时、学分及院系签章或官方核验链接。",
            "required": True,
            "max_size_mb": DEFAULT_PORTAL_MAX_PDF_MB,
        }
    )

    combined_portal = f"{prog.get('portal', '')} {prog.get('notes', '')}".lower()
    if portal_info.adapter_id == "uni-assist" or "vpd" in combined_portal:
        is_dual_vpd = ("vpd" in combined_portal) or ("+" in str(prog.get("portal") or ""))
        items.append(
            {
                "req_key": "vpd",
                "doc_type": "vpd",
                "scope": "program_specific",
                "category": "前置初审 (uni-assist / VPD)",
                "title": "uni-assist VPD 预审文件（或已签发预审确认件）",
                "requirement_note": (
                    "该项目需经 uni-assist 审核并在学校门户上传 VPD（审理周期 4–6 周，建议尽早递交）。"
                    if is_dual_vpd
                    else "该项目通过 uni-assist 投递；若仅通过 uni-assist 直投无需单独上传 VPD PDF，可将该项标记为豁免。"
                ),
                "required": is_dual_vpd,
                "max_size_mb": 5.0,
            }
        )

    field_txt = f"{prog.get('field', '')} {prog.get('name', '')}".lower()
    humanities_re = re.compile(
        r"\b(linguistic\w*|literature|literary|media studies|sociology|social sciences?|politic\w*|law|"
        r"history|philosophy|arts?|art history|cultur\w*|humanities)\b"
    )
    if humanities_re.search(field_txt):
        items.append(
            {
                "req_key": "writing_sample",
                "doc_type": "writing_sample",
                "scope": "program_specific",
                "category": "文社科专项材料",
                "title": "英文学术写作样本 (Writing Sample) 或研究设想 (Exposé)",
                "requirement_note": "德国文社科项目高频考核项，请严格遵守项目规定的字数与引用格式。",
                "required": True,
                "max_size_mb": DEFAULT_PORTAL_MAX_PDF_MB,
            }
        )

    for idx, it in enumerate(items):
        it["sort_order"] = idx
    return items


def verify_document_for_checklist_item(
    workspace_id: str,
    doc_row: Mapping[str, Any] | None,
    item_row: Mapping[str, Any],
    *,
    docs_root: Path = DOCUMENTS_DIR,
) -> tuple[str, str]:
    """Check physical existence, PDF header integrity, and `max_size_mb` cap for a bound document."""
    if not doc_row:
        return "missing", "尚未绑定本地 PDF 材料"

    try:
        fpath = resolve_workspace_doc_path(workspace_id, str(doc_row["stored_relpath"]), docs_root=docs_root)
    except PathTraversalBlockedError:
        return "invalid_format", "文件路径校验未通过"

    if not fpath.is_file():
        return "missing", "本地 PDF 原文件不存在，请重新上传"

    try:
        head = fpath.read_bytes()[:32]
        actual_size = fpath.stat().st_size
    except OSError:
        return "invalid_format", "无法读取本地 PDF 文件"

    if not is_valid_pdf_bytes(head):
        return "invalid_format", "文件格式损坏或非标准 PDF（缺少 %PDF- 头）"

    max_mb = float(item_row.get("max_size_mb") or DEFAULT_PORTAL_MAX_PDF_MB)
    max_bytes = int(max_mb * 1024 * 1024)
    if actual_size > max_bytes:
        return (
            "oversize",
            f"文件大小 ({actual_size / (1024 * 1024):.2f} MB) 超出该项目门户限制 ({max_mb:g} MB)，请压缩后重传",
        )

    return "bound_valid", ""


def _pick_best_matching_doc(
    item: Mapping[str, Any],
    all_docs: list[dict[str, Any]],
    program_id: str,
) -> dict[str, Any] | None:
    dtype = str(item.get("doc_type") or "")
    scope = str(item.get("scope") or "common")
    candidates = [d for d in all_docs if d.get("doc_type") == dtype]
    if not candidates:
        return None

    # 1. Exact program-targeted version always wins
    exact_prog = [d for d in candidates if d.get("target_program_id") == program_id]
    if exact_prog:
        return exact_prog[0]

    # 2. Universal/untargeted document (`target_program_id == ""`)
    shared = [d for d in candidates if not d.get("target_program_id")]
    if scope == "common" and shared:
        return shared[0]

    # For program-specific docs: module_handbook / vpd / motivation_letter can bind an untargeted default
    # if user uploaded a general version without locking it to a different school
    if scope == "program_specific" and shared:
        return shared[0]

    return None


def sync_and_evaluate_checklist_sync(
    workspace_id: str,
    program_id: str,
    *,
    store: SessionStateStore,
    docs_root: Path = DOCUMENTS_DIR,
    force_reset: bool = False,
) -> dict[str, Any]:
    """Ensure checklist exists, auto-bind matching workspace PDFs, re-verify sizes/formats, and score readiness."""
    ws_id = sanitize_id(workspace_id, "ws")
    pid = str(program_id).strip()
    prof = store.load_workspace_sync(ws_id)
    prog = tools.get_program(pid)
    if prog is None:
        # Fallback to board item metadata if program_id is a custom entry
        for b_item in prof.board.items:
            if b_item.program_id == pid:
                prog = {
                    "id": pid,
                    "university": b_item.university,
                    "name": b_item.name,
                    "url": b_item.url,
                    "portal": "",
                    "notes": b_item.notes,
                }
                break

    existing_items = store.list_checklist_items_sync(ws_id, pid)
    if not existing_items or force_reset:
        template = build_dynamic_checklist_template(pid, program=prog, profile_data=prof.data)
        existing_items = store.upsert_checklist_items_sync(ws_id, pid, template, force_reset=force_reset)

    all_docs = store.list_documents_sync(ws_id)
    docs_by_id = {d["doc_id"]: d for d in all_docs}

    enriched_items: list[dict[str, Any]] = []
    missing_required: list[dict[str, Any]] = []
    invalid_or_oversize: list[dict[str, Any]] = []
    required_total = 0
    verified_required = 0

    for item in existing_items:
        cur_status = item.get("verify_status") or "missing"
        bound_id = item.get("bound_doc_id")
        bound_doc = docs_by_id.get(bound_id) if bound_id else None

        if cur_status == "waived":
            new_status, new_note = "waived", item.get("verify_note") or "用户已标记该项免交/不适用"
        else:
            if bound_doc is None:
                candidate = _pick_best_matching_doc(item, all_docs, pid)
                if candidate is not None:
                    bound_doc = candidate
                    bound_id = candidate["doc_id"]
                else:
                    bound_id = None
            new_status, new_note = verify_document_for_checklist_item(
                ws_id,
                bound_doc,
                item,
                docs_root=docs_root,
            )

        if (
            bound_id != item.get("bound_doc_id")
            or new_status != item.get("verify_status")
            or new_note != item.get("verify_note")
        ):
            updated = store.update_checklist_binding_sync(
                ws_id,
                pid,
                item["item_id"],
                bound_doc_id=bound_id,
                verify_status=new_status,
                verify_note=new_note,
            )
            if updated:
                item = updated

        item_out = dict(item)
        item_out["bound_doc"] = (
            {
                "doc_id": bound_doc["doc_id"],
                "label": bound_doc["label"],
                "doc_type": bound_doc["doc_type"],
                "version_tag": bound_doc["version_tag"],
                "original_filename": bound_doc["original_filename"],
                "size_bytes": bound_doc["size_bytes"],
                "sha256": bound_doc["sha256"],
            }
            if bound_doc
            else None
        )
        enriched_items.append(item_out)

        is_req = bool(item_out["required"])
        if is_req:
            required_total += 1
            if new_status in ("bound_valid", "waived"):
                verified_required += 1
            elif new_status == "missing":
                missing_required.append(
                    {"item_id": item_out["item_id"], "req_key": item_out["req_key"], "title": item_out["title"]}
                )
            else:
                invalid_or_oversize.append(
                    {
                        "item_id": item_out["item_id"],
                        "req_key": item_out["req_key"],
                        "title": item_out["title"],
                        "verify_status": new_status,
                        "verify_note": new_note,
                    }
                )
        elif new_status in ("invalid_format", "oversize"):
            # Even optional items, if bound to an invalid or oversize PDF, block until fixed or unbound!
            invalid_or_oversize.append(
                {
                    "item_id": item_out["item_id"],
                    "req_key": item_out["req_key"],
                    "title": item_out["title"],
                    "verify_status": new_status,
                    "verify_note": new_note,
                }
            )

    ready = (len(missing_required) == 0) and (len(invalid_or_oversize) == 0) and (required_total > 0)
    if ready:
        blocking_reason = ""
    elif invalid_or_oversize:
        blocking_reason = f"有 {len(invalid_or_oversize)} 项已绑定材料格式异常或大小超标，请修正后再启动网申"
    else:
        blocking_reason = f"尚有 {len(missing_required)} 项必备材料未绑定 PDF，已阻止启动自动网申"

    # Auto-promote board stage from interested/preparing -> docs_ready (or revert docs_ready -> preparing if broken)
    for b_item in prof.board.items:
        if b_item.program_id == pid:
            if ready and b_item.status in ("interested", "preparing"):
                b_item.status = "docs_ready"
                store.save_workspace_sync(ws_id, prof)
            elif (not ready) and b_item.status == "docs_ready":
                b_item.status = "preparing"
                store.save_workspace_sync(ws_id, prof)
            break

    portal_info = detect_portal_adapter(prog or {"id": pid})
    return {
        "workspace_id": ws_id,
        "program_id": pid,
        "program_title": (f"{prog['university']} — {prog['name']}" if prog and prog.get("name") else pid),
        "detected_portal": portal_info.model_dump(),
        "items": enriched_items,
        "readiness": {
            "ready": ready,
            "required_total": required_total,
            "verified_required": verified_required,
            "missing_required": missing_required,
            "invalid_or_oversize": invalid_or_oversize,
            "blocking_reason": blocking_reason,
        },
    }


def auto_bind_across_workspace_sync(
    workspace_id: str,
    *,
    store: SessionStateStore,
    docs_root: Path = DOCUMENTS_DIR,
    only_program_id: str | None = None,
) -> int:
    """Re-evaluate existing checklists across the workspace board after a new PDF upload."""
    ws_id = sanitize_id(workspace_id, "ws")
    prof = store.load_workspace_sync(ws_id)
    target_pids: list[str] = []
    if only_program_id:
        target_pids.append(only_program_id)
    else:
        target_pids.extend(it.program_id for it in prof.board.items)

    newly_verified = 0
    for pid in dict.fromkeys(target_pids):
        existing = store.list_checklist_items_sync(ws_id, pid)
        if not existing:
            continue
        before_valid = sum(1 for x in existing if x.get("verify_status") == "bound_valid")
        res = sync_and_evaluate_checklist_sync(ws_id, pid, store=store, docs_root=docs_root)
        after_valid = sum(1 for x in res["items"] if x.get("verify_status") == "bound_valid")
        if after_valid > before_valid:
            newly_verified += after_valid - before_valid
    return newly_verified
