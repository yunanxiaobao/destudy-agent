"""Bilingual (DE / EN) Application Status Classifier, Email Program Matcher & Deduplication Fingerprints.

Supports:
  1. Zero-key deterministic German/English rule classification for `uni-assist`, `HISinOne`,
     custom university portals, and official university notification emails.
  2. Optional fast BYOK LLM structured JSON extraction for complex/free-form emails, with
     automatic `SECRET_REDACTOR` scrubbing and seamless zero-key deterministic fallback.
  3. Stable SHA-256 `dedup_hash` generators so repeated 12-hour polls or duplicate email scans
     never create duplicate `status_events` rows.
"""
from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Awaitable, Callable
from typing import Any, Mapping
from urllib.parse import urlparse

from automation.adapters._shared import call_byok_json_llm
from automation.contracts import VALID_APPLICATION_STAGES, ApplicationStage
from automation.vault import SECRET_REDACTOR
from settings import RuntimeConfig

EmailLlmExtractorCallable = Callable[
    [dict[str, Any]],
    Awaitable[dict[str, Any]],
]

# Ordered from highest specificity (action_required / admitted / rejected) to general (under_review / submitted)
_ACTION_REQUIRED_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"(unterlagen\s+fehlen|fehlende\s+unterlagen|unvollständig|nachreichung|nachfrist|"
        r"vorläufig\s+ausgeschlossen|bitte\s+reichen\s+sie|dokumente?\s+nachreichen|"
        r"missing\s+documents?|incomplete\s+application|action\s+required|"
        r"please\s+(?:upload|submit|provide)\s+the\s+missing|clarification\s+required|需补交|缺少材料)",
        re.I,
    ),
)

_ADMITTED_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"(zulassungsbescheid|zulassungsangebot(?:\s+liegt\s+vor)?|hiermit\s+zugelassen|"
        r"studienplatzangebot|herzlichen\s+glückwunsch\s+zur\s+zulassung|"
        r"\bzugelassen\b|letter\s+of\s+admission|offer\s+of\s+admission|"
        r"pleased\s+to\s+offer\s+you\s+admission|you\s+have\s+been\s+admitted|admission\s+granted)",
        re.I,
    ),
)

_REJECTED_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"(ablehnungsbescheid|bewerbung\s+abgelehnt|\babgelehnt\b|"
        r"leider\s+nicht\s+berücksichtigt|leider\s+keinen\s+studienplatz|"
        r"endgültig\s+ausgeschlossen|application\s+was\s+unsuccessful|"
        r"regret\s+to\s+inform\s+you|cannot\s+offer\s+you\s+admission|rejection\s+notice)",
        re.I,
    ),
)

_UNDER_REVIEW_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"(in\s+prüfung|in\s+bearbeitung|formell\s+geprüft|\bgültig\b|"
        r"im\s+auswahlverfahren|weitergeleitet\s+an\s+(?:die\s+)?hochschule|"
        r"vorprüfungsdokumentation|vpd\s+(?:wurde\s+)?ausgestellt|"
        r"under\s+review|under\s+evaluation|evaluation\s+in\s+progress|"
        r"forwarded\s+to\s+the\s+university|aptitude\s+assessment\s+in\s+progress)",
        re.I,
    ),
)

_SUBMITTED_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"(eingangsbestätigung|\beingegangen\b|antrag\s+erhalten|"
        r"application\s+received|successfully\s+submitted)",
        re.I,
    ),
)

_GERMAN_ACADEMIC_EMAIL_KEYWORDS = re.compile(
    r"(bewerbung|zulassung|ablehnung|bescheid|studienplatz|nachreichung|unterlagen|"
    r"hisinone|uni-assist|vpd|vorprüfungsdokumentation|immatrikulation|"
    r"application|admission|enrollment|missing\s+document|aptitude|master)",
    re.I,
)

_GERMAN_ACADEMIC_SENDER_RE = re.compile(
    r"(@(?:[\w.-]+\.)?uni-assist\.de|@(?:[\w.-]+\.)?uni-[\w-]+\.de|@(?:[\w.-]+\.)?tu-[\w-]+\.de|"
    r"@(?:[\w.-]+\.)?(?:kit|tum|lmu|rwth-aachen|hu-berlin|fu-berlin|tu-berlin|uni-heidelberg|ethz)\.de|"
    r"@(?:[\w.-]+\.)?(?:kit|tum|lmu)\.edu|\.uni-[\w-]+\.de|\bhochschule\b)",
    re.I,
)


def normalize_whitespace(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip())


def classify_status_text_deterministically(
    raw_text: str,
    *,
    source_label: str = "状态巡检",
) -> tuple[ApplicationStage | None, str]:
    """Deterministically map German/English portal or email text to a canonical `ApplicationStage`."""
    cleaned = normalize_whitespace(raw_text)
    if not cleaned:
        return None, ""

    snippet = cleaned[:180]
    # Check `action_required` BEFORE `rejected` so `"vorläufig ausgeschlossen (Unterlagen fehlen)"`
    # maps to `action_required` (missing docs deadline) rather than permanent rejection!
    if any(p.search(cleaned) for p in _ACTION_REQUIRED_PATTERNS):
        return "action_required", f"[{source_label}] 需补交材料或待确认：{snippet}"
    if any(p.search(cleaned) for p in _ADMITTED_PATTERNS):
        return "admitted", f"[{source_label}] 收到录取通知 (Admitted)：{snippet}"
    if any(p.search(cleaned) for p in _REJECTED_PATTERNS):
        return "rejected", f"[{source_label}] 收到未录取/拒信通知：{snippet}"
    if any(p.search(cleaned) for p in _UNDER_REVIEW_PATTERNS):
        return "under_review", f"[{source_label}] 材料审核/评估推进中：{snippet}"
    if any(p.search(cleaned) for p in _SUBMITTED_PATTERNS):
        return "submitted", f"[{source_label}] 门户已确认收到网申：{snippet}"
    return None, ""


def compute_portal_dedup_hash(program_id: str, stage: str, raw_status_text: str) -> str:
    norm = re.sub(r"[^a-z0-9\u00c0-\u017f\u4e00-\u9fff]+", " ", (raw_status_text or "").lower()).strip()[:240]
    payload = f"portal::{program_id.strip()}::{stage.strip()}::{norm}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


def compute_imap_dedup_hash(program_id: str, message_identity: str, stage: str) -> str:
    ident = (message_identity or "").strip().lower()
    payload = f"imap::{program_id.strip()}::{ident}::{stage.strip()}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


def _extract_registrable_domain(url_or_email: str) -> str:
    txt = (url_or_email or "").strip().lower()
    if "@" in txt and not txt.startswith("http"):
        host = txt.rsplit("@", 1)[-1].strip(" >)")
    elif txt.startswith(("http://", "https://")):
        host = urlparse(txt).netloc.lower()
    else:
        host = txt
    host = host.split(":", 1)[0].strip(".")
    parts = [p for p in host.split(".") if p]
    if len(parts) >= 2:
        return ".".join(parts[-2:])
    return host


def is_academic_application_email(
    *,
    sender: str,
    subject: str,
    body_text: str,
    candidate_programs: list[Mapping[str, Any]],
) -> bool:
    """Fast first-stage filter rejecting newsletters/spam unrelated to German Master's applications."""
    combined_hdr = f"{sender} {subject}"
    combined_all = f"{sender} {subject} {body_text[:1000]}"

    sender_domain = _extract_registrable_domain(sender)
    board_domains = {
        _extract_registrable_domain(str(p.get("url") or ""))
        for p in candidate_programs
        if p.get("url")
    } - {""}

    is_known_sender = bool(_GERMAN_ACADEMIC_SENDER_RE.search(sender)) or (sender_domain in board_domains)
    has_uni_name = any(
        str(p.get("university") or "").strip().lower() in combined_all.lower()
        for p in candidate_programs
        if len(str(p.get("university") or "").strip()) >= 3
    )
    has_kw = bool(_GERMAN_ACADEMIC_EMAIL_KEYWORDS.search(combined_all))

    if is_known_sender and has_kw:
        return True
    if has_uni_name and has_kw:
        return True
    if "uni-assist" in combined_hdr.lower() or "hisinone" in combined_hdr.lower():
        return True
    return False


def match_email_to_board_program(
    *,
    sender: str,
    subject: str,
    body_text: str,
    candidate_programs: list[Mapping[str, Any]],
) -> Mapping[str, Any] | None:
    """ deterministically attribute a notification email to the best-matching tracked board program."""
    if not candidate_programs:
        return None

    sender_dom = _extract_registrable_domain(sender)
    haystack = f"{sender}\n{subject}\n{body_text[:1500]}".lower()

    best_prog: Mapping[str, Any] | None = None
    best_score = 0

    for prog in candidate_programs:
        score = 0
        pid = str(prog.get("program_id") or prog.get("id") or "").lower()
        uni = str(prog.get("university") or "").strip().lower()
        name = str(prog.get("name") or "").strip().lower()
        prog_dom = _extract_registrable_domain(str(prog.get("url") or ""))
        portal_str = str(prog.get("portal") or "").lower()

        if pid and pid in haystack:
            score += 8
        if prog_dom and sender_dom and prog_dom == sender_dom:
            score += 10
        if uni and uni in haystack:
            score += 9
        else:
            # Match distinctive university tokens (e.g. "freiburg", "dresden", "kit", "darmstadt")
            uni_tokens = [
                t
                for t in re.split(r"[^a-z0-9äöüß]+", uni)
                if len(t) >= 3 and t not in ("university", "universität", "of", "the", "and", "tu", "institute", "technology")
            ]
            for tok in uni_tokens:
                if re.search(rf"\b{re.escape(tok)}\b", haystack):
                    score += 5
        if name:
            clean_name = re.sub(r"\bm\.?sc\.?\b", "", name).strip()
            if clean_name and clean_name in haystack:
                score += 4
        if "uni-assist.de" in sender.lower() and ("uni-assist" in portal_str or "vpd" in portal_str):
            score += 3

        if score > best_score:
            best_score = score
            best_prog = prog

    if best_score >= 3:
        return best_prog
    # If there is only 1 submitted uni-assist program and sender is uni-assist.de, match safely
    if "uni-assist.de" in sender.lower():
        ua_progs = [
            p
            for p in candidate_programs
            if "uni-assist" in str(p.get("portal") or "").lower() or "vpd" in str(p.get("portal") or "").lower()
        ]
        if len(ua_progs) == 1:
            return ua_progs[0]
    return None


async def extract_email_status_structured(
    *,
    sender: str,
    subject: str,
    body_text: str,
    candidate_programs: list[Mapping[str, Any]],
    runtime_config: RuntimeConfig | None = None,
    custom_llm_extractor: EmailLlmExtractorCallable | None = None,
) -> dict[str, Any] | None:
    """Extract `{program_id, stage, summary, raw_excerpt}` via BYOK LLM or zero-key deterministic fallback."""
    clean_sender = SECRET_REDACTOR.scrub_text(sender[:200])
    clean_subject = SECRET_REDACTOR.scrub_text(subject[:300])
    clean_body = SECRET_REDACTOR.scrub_text(normalize_whitespace(body_text)[:1500])

    if not is_academic_application_email(
        sender=clean_sender,
        subject=clean_subject,
        body_text=clean_body,
        candidate_programs=candidate_programs,
    ):
        return None

    prog_summaries = [
        {
            "program_id": str(p.get("program_id") or p.get("id") or ""),
            "university": str(p.get("university") or ""),
            "name": str(p.get("name") or ""),
            "current_status": str(p.get("status") or ""),
        }
        for p in candidate_programs
    ]
    valid_pids = {p["program_id"] for p in prog_summaries if p["program_id"]}

    llm_payload = {
        "sender": clean_sender,
        "subject": clean_subject,
        "body_excerpt": clean_body,
        "tracked_programs": prog_summaries,
    }

    # Path A: Custom injected test LLM extractor or active BYOK fast LLM
    parsed: dict[str, Any] = {}
    if custom_llm_extractor is not None:
        parsed = await custom_llm_extractor(SECRET_REDACTOR.scrub_obj(llm_payload))
    elif runtime_config is not None and runtime_config.has_llm_key:
        sys_prompt = (
            "你是德国硕士网申邮件状态提炼器。根据发件人、主题、正文摘录以及候选已提交项目列表，"
            "判断该邮件是否为某候选项目的申请状态更新。若是，提取匹配的 program_id、"
            "规范化阶段 stage（只能取 submitted / under_review / action_required / admitted / rejected）"
            "和一句简明中文摘要 summary（不超过 120 字，若需补材料请注明补交内容）。"
            "严格输出 JSON: {\"is_status_update\": true|false, \"program_id\": \"...\", \"stage\": \"...\", \"summary\": \"...\"}"
        )
        try:
            parsed, _ = await call_byok_json_llm(
                runtime_config,
                messages=[
                    {"role": "system", "content": sys_prompt},
                    {"role": "user", "content": json.dumps(llm_payload, ensure_ascii=False)},
                ],
                use_fast_model=True,
                timeout=15.0,
            )
        except Exception:
            parsed = {}

    if isinstance(parsed, dict) and parsed.get("is_status_update") is True:
        pid = str(parsed.get("program_id") or "").strip()
        stg = str(parsed.get("stage") or "").strip()
        summ = SECRET_REDACTOR.scrub_text(str(parsed.get("summary") or "").strip())
        if pid in valid_pids and stg in VALID_APPLICATION_STAGES and stg not in ("interested", "preparing", "docs_ready", "ready_for_submit"):
            return {
                "program_id": pid,
                "stage": stg,
                "summary": summ or f"[IMAP 邮件] {clean_subject[:120]}",
                "raw_excerpt": f"From: {clean_sender} | Subject: {clean_subject} | {clean_body[:600]}",
            }

    # Path B: Zero-key deterministic bilingual rule extraction fallback
    matched_prog = match_email_to_board_program(
        sender=clean_sender,
        subject=clean_subject,
        body_text=clean_body,
        candidate_programs=candidate_programs,
    )
    if matched_prog is None:
        return None

    stage, summary = classify_status_text_deterministically(
        f"{clean_subject} — {clean_body}",
        source_label="IMAP 邮件",
    )
    if stage is None:
        return None

    return {
        "program_id": str(matched_prog.get("program_id") or matched_prog.get("id") or ""),
        "stage": stage,
        "summary": summary,
        "raw_excerpt": f"From: {clean_sender} | Subject: {clean_subject} | {clean_body[:600]}",
    }
