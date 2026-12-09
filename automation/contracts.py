"""Pre-reserved adapter protocols, run state machine contracts, and hardcoded submission safety gate.

Architectural red line (v3 Spec & Milestone 1–4 invariant):
  - No adapter, runner, or LLM browser fallback may EVER click a final application submit button.
  - `PortalAdapter` intentionally defines NO `submit()` method; its terminal application step is
    `capture_pre_submit_review()`, which transitions the run into `ready_for_user_submit`.
  - Transitioning out of `ready_for_user_submit` to `user_submitted` requires explicit
    `actor="human_user_confirmation"`.
"""
from __future__ import annotations

import re
from typing import Any, Literal, Mapping, Protocol, runtime_checkable
from urllib.parse import urlparse

from pydantic import BaseModel, Field

AdapterId = Literal["uni-assist", "hisinone", "generic_llm"]
PortalType = Literal["uni-assist", "hisinone", "university_portal", "imap_email"]
RunKind = Literal["apply", "status_check"]

# Note: "auto_submitted" intentionally DOES NOT EXIST in RunStatus.
RunStatus = Literal[
    "queued",
    "running",
    "paused",
    "ready_for_user_submit",
    "user_submitted",
    "completed",
    "failed",
    "cancelled",
]

SuspendReason = Literal[
    "",
    "need_credential",
    "need_profile_name",
    "need_captcha",
    "need_payment",
    "ready_for_user_submit",
]

ApplicationStage = Literal[
    "interested",
    "preparing",
    "docs_ready",
    "ready_for_submit",
    "submitted",
    "under_review",
    "action_required",
    "admitted",
    "rejected",
]

VALID_APPLICATION_STAGES: set[str] = {
    "interested",
    "preparing",
    "docs_ready",
    "ready_for_submit",
    "submitted",
    "under_review",
    "action_required",
    "admitted",
    "rejected",
}

VALID_RUN_STATUSES: set[str] = {
    "queued",
    "running",
    "paused",
    "ready_for_user_submit",
    "user_submitted",
    "completed",
    "failed",
    "cancelled",
}


class ForbiddenAutoSubmitError(RuntimeError):
    """Raised whenever an automated executor or state transition attempts final submission."""


class ForbiddenStatusMutationError(RuntimeError):
    """Raised if a read-only status polling executor attempts to withdraw, edit, delete, or submit."""


# Destructive or mutating controls strictly forbidden during Milestone 4 read-only status checks
_FORBIDDEN_STATUS_MUTATION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\b(withdraw(?:\s+application)?|cancel\s+application|delete\s+application|"
        r"revoke\s+application|edit\s+application)\b",
        re.I,
    ),
    re.compile(
        r"\b(antrag\s+zurückziehen|bewerbung\s+zurückziehen|zurückziehen|"
        r"stornieren|antrag\s+löschen|bewerbung\s+löschen|bearbeiten)\b",
        re.I,
    ),
    re.compile(r"(撤回申请|取消网申|删除申请|修改已提交申请)"),
)


class ReadOnlyStatusGuard:
    """Enforces 100% read-only portal behavior during Milestone 4 status polling."""

    @classmethod
    def assert_readonly_click_allowed(cls, target_descriptor: str = "") -> None:
        desc = (target_descriptor or "").strip()
        SubmissionSafetyGate.assert_action_allowed("click", desc)
        if any(p.search(desc) for p in _FORBIDDEN_STATUS_MUTATION_PATTERNS):
            raise ForbiddenStatusMutationError(
                f"Blocked forbidden mutating action during read-only status poll ({desc!r})."
            )


def should_advance_board_stage(current_stage: str, detected_stage: str) -> bool:
    """Enforce Decision 2: prevent out-of-order emails/polls from regressing terminal or later stages."""
    cur = (current_stage or "interested").strip()
    nxt = (detected_stage or "").strip()
    if nxt not in VALID_APPLICATION_STAGES or cur == nxt:
        return False
    # Terminal decision states (`admitted` / `rejected`) never regress to earlier pipeline stages
    if cur in ("admitted", "rejected"):
        return False
    # Post-review states never regress backward to initial `submitted` receipt
    if cur in ("under_review", "action_required") and nxt == "submitted":
        return False
    # Pre-submission states should not be moved backward
    rank = {
        "interested": 0,
        "preparing": 1,
        "docs_ready": 2,
        "ready_for_submit": 3,
        "submitted": 4,
        "under_review": 5,
        "action_required": 6,
        "admitted": 7,
        "rejected": 7,
    }
    if cur in ("under_review", "action_required") and nxt in ("under_review", "action_required"):
        return True
    return rank.get(nxt, 0) >= rank.get(cur, 0)


class DetectedPortalInfo(BaseModel):
    adapter_id: AdapterId
    portal_type: PortalType
    portal_key: str
    display_name: str
    portal_url: str = ""
    portal_label: str = ""
    fallback_notice: str = ""


class UploadedFileReceipt(BaseModel):
    req_key: str
    doc_id: str
    filename: str
    sha256: str = ""
    size_bytes: int = 0


class PreSubmitReviewReport(BaseModel):
    """Structured pre-submission verification report presented at `ready_for_user_submit`."""

    run_id: str
    program_id: str
    adapter_id: AdapterId
    portal_url: str = ""
    filled_fields: dict[str, Any] = Field(default_factory=dict)
    uploaded_files: list[UploadedFileReceipt] = Field(default_factory=list)
    screenshot_path: str = ""
    warnings: list[str] = Field(default_factory=list)
    agent_metrics: dict[str, Any] = Field(default_factory=dict)
    safety_notice: str = (
        "自动化已完成填表与材料上传并在提交前强制暂停（ready_for_user_submit）。"
        "请逐项核实以下填写字段、附件与浏览器页面无误后，由本人手动点击最终提交按钮。"
    )


@runtime_checkable
class PortalAdapter(Protocol):
    """Unified portal automation adapter contract reserved for Milestone 2–4.

    Notice: There is NO `submit()` / `submit_application()` method on this protocol by design.
    """

    adapter_id: AdapterId

    async def ensure_authenticated(self, browser_ctx: Any, *, credential_id: str) -> dict[str, Any]:
        """Log in or register on the target portal using `credential_id` via the local vault."""
        ...

    async def fill_application_form(
        self,
        browser_ctx: Any,
        *,
        profile: Mapping[str, Any],
        program: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Populate applicant details and program selection fields; return filled field summary."""
        ...

    async def upload_documents(
        self,
        browser_ctx: Any,
        *,
        bound_documents: list[Mapping[str, Any]],
    ) -> list[UploadedFileReceipt]:
        """Upload verified local PDFs for each bound checklist item."""
        ...

    async def capture_pre_submit_review(
        self,
        browser_ctx: Any,
        *,
        run_id: str,
        program_id: str,
        filled_fields: Mapping[str, Any],
        uploaded_files: list[UploadedFileReceipt],
    ) -> PreSubmitReviewReport:
        """Stop strictly BEFORE the final submit trigger and emit the user review report."""
        ...

    async def poll_application_status(
        self,
        browser_ctx: Any,
        *,
        credential_id: str,
        program: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Read current portal application status without mutating or submitting forms (Milestone 4)."""
        ...


# Patterns representing irreversible final application / order submission triggers (EN + DE + CN)
_FORBIDDEN_FINAL_SUBMIT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\b(final\s*submit|submit\s*application|submit\s*enrollment|send\s*application|"
        r"submit\s*now|confirm\s*and\s*submit|complete\s*and\s*submit|binding\s*submission)\b",
        re.I,
    ),
    re.compile(
        r"\b(antrag\s+(?:jetzt\s+)?(?:verbindlich\s+)?(?:absenden|einreichen|abschicken)|"
        r"bewerbung\s+(?:jetzt\s+)?(?:verbindlich\s+)?(?:absenden|einreichen|abschicken)|"
        r"verbindlich\s+(?:absenden|einreichen|bestellen|bewerben)|"
        r"jetzt\s+kostenpflichtig\s+(?:bestellen|einreichen|absenden))\b",
        re.I,
    ),
    re.compile(r"(确认最终提交|正式提交网申|确认并提交申请|立即提交申请)"),
    re.compile(
        r"(data-testid|id|name)\s*=\s*['\"]?(final[-_]?submit|submit[-_]?application|"
        r"antrag[-_]?absenden|bewerbung[-_]?absenden|final[-_]?confirm[-_]?submit)['\"]?",
        re.I,
    ),
)

# Benign intermediate navigation / draft actions explicitly allowed
_SAFE_INTERMEDIATE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(save\s*draft|save\s*and\s*continue|next\s*step|login|sign\s*in|search|upload)\b", re.I),
    re.compile(r"\b(entwurf\s*speichern|zwischenspeichern|weiter|anmelden|einloggen|hochladen)\b", re.I),
)

_ALLOWED_TRANSITIONS: dict[str, set[str]] = {
    "queued": {"running", "paused", "cancelled", "failed"},
    "running": {"paused", "ready_for_user_submit", "completed", "failed", "cancelled"},
    "paused": {"queued", "running", "ready_for_user_submit", "cancelled", "failed"},
    "ready_for_user_submit": {"user_submitted", "cancelled"},
    "user_submitted": {"completed"},
    "completed": set(),
    "failed": {"queued", "cancelled"},
    "cancelled": {"queued"},
}


class SubmissionSafetyGate:
    """Hardcoded architectural safety gate enforcing the 'never auto-submit' red line."""

    GATE_ID = "ready_for_user_submit_enforced"

    @classmethod
    def is_final_submit_target(cls, target_descriptor: str) -> bool:
        txt = (target_descriptor or "").strip()
        if not txt:
            return False
        if any(p.search(txt) for p in _FORBIDDEN_FINAL_SUBMIT_PATTERNS):
            return True
        return False

    @classmethod
    def assert_action_allowed(cls, action_kind: str, target_descriptor: str = "") -> None:
        """Guard called before every automated browser click / key press / form action in Milestones 2–3."""
        act = (action_kind or "").strip().lower()
        desc = (target_descriptor or "").strip()

        if act in ("final_submit", "auto_submit", "submit_application"):
            raise ForbiddenAutoSubmitError(
                f"Blocked forbidden automated action '{action_kind}': system must stop at ready_for_user_submit."
            )

        if act in ("click", "dblclick", "tap", "press", "enter", "submit", "dispatch_event"):
            if cls.is_final_submit_target(desc):
                raise ForbiddenAutoSubmitError(
                    f"Blocked automated click/submit on final submission trigger ({desc!r}). "
                    "Runner must interrupt with status='ready_for_user_submit'."
                )

    @classmethod
    def validate_run_transition(
        cls,
        current_status: str,
        next_status: str,
        *,
        actor: str = "system",
        run_kind: str = "apply",
    ) -> None:
        """Enforce legal run state transitions and forbid non-human submission confirmation."""
        if next_status not in VALID_RUN_STATUSES:
            raise ForbiddenAutoSubmitError(f"Illegal or forbidden automation run status: {next_status!r}")

        if run_kind == "apply" and next_status == "completed" and current_status != "user_submitted":
            raise ForbiddenAutoSubmitError(
                "Application runs cannot jump directly to 'completed' without pausing at "
                "'ready_for_user_submit' and receiving human confirmation ('user_submitted')."
            )

        if next_status == "user_submitted":
            if current_status != "ready_for_user_submit":
                raise ForbiddenAutoSubmitError(
                    f"Cannot mark run as 'user_submitted' from {current_status!r}; "
                    "must reach 'ready_for_user_submit' first."
                )
            if actor != "human_user_confirmation":
                raise ForbiddenAutoSubmitError(
                    f"Actor {actor!r} is forbidden from transitioning a run to 'user_submitted'. "
                    "Only explicit 'human_user_confirmation' is permitted."
                )

        if current_status == next_status:
            return

        allowed = _ALLOWED_TRANSITIONS.get(current_status, set())
        if next_status not in allowed:
            raise ValueError(f"Invalid automation run state transition: {current_status!r} -> {next_status!r}")


_HISINONE_UNIVERSITY_HINTS: tuple[str, ...] = (
    "freiburg",
    "bonn",
    "konstanz",
    "mannheim",
    "hohenheim",
    "humboldt",
    "göttingen",
    "goettingen",
    "marburg",
    "giessen",
    "gießen",
    "saarland",
    "kiel",
    "rostock",
    "greifswald",
    "weimar",
)


def _slugify(raw: str, fallback: str = "portal") -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "-", (raw or "").strip().lower()).strip("-")
    return cleaned[:48] or fallback


def detect_portal_adapter(program: Mapping[str, Any] | None) -> DetectedPortalInfo:
    """Deterministically classify a German Master's program into `uni-assist`, `hisinone`, or `generic_llm`."""
    prog = dict(program or {})
    portal_txt = str(prog.get("portal") or "").strip()
    url_txt = str(prog.get("url") or "").strip()
    uni_txt = str(prog.get("university") or "").strip()
    prog_id = str(prog.get("id") or prog.get("program_id") or "").strip()
    combined = f"{portal_txt} {url_txt} {prog.get('notes', '')}".lower()
    uni_low = uni_txt.lower()

    if any(k in combined for k in ("uni-assist", "uni_assist", "my.uni-assist.de", "vpd")):
        return DetectedPortalInfo(
            adapter_id="uni-assist",
            portal_type="uni-assist",
            portal_key="uni-assist",
            display_name="uni-assist (My assist 申请门户)",
            portal_url="https://my.uni-assist.de",
            portal_label=portal_txt or "uni-assist",
        )

    is_hisinone_kw = any(
        k in combined
        for k in ("hisinone", "qisserver", "his.uni-", "campus.uni-freiburg", "alma.uni-tuebingen")
    )
    is_hisinone_uni = any(h in uni_low for h in _HISINONE_UNIVERSITY_HINTS) and "uni-assist" not in combined
    if is_hisinone_kw or is_hisinone_uni:
        uni_slug = _slugify(uni_txt or prog_id, "university")
        host = urlparse(url_txt).netloc if url_txt.startswith("http") else ""
        return DetectedPortalInfo(
            adapter_id="hisinone",
            portal_type="hisinone",
            portal_key=f"hisinone:{uni_slug}",
            display_name=f"{uni_txt or prog_id} · HISinOne 网申门户",
            portal_url=url_txt or (f"https://{host}" if host else ""),
            portal_label=portal_txt or "HISinOne Hochschulportal",
        )

    uni_slug = _slugify(uni_txt or prog_id, "custom")
    return DetectedPortalInfo(
        adapter_id="generic_llm",
        portal_type="university_portal",
        portal_key=f"portal:{uni_slug}",
        display_name=f"{uni_txt or prog_id or '目标高校'} · 官方自建网申门户",
        portal_url=url_txt,
        portal_label=portal_txt or "高校自建网申系统",
        fallback_notice="该校非标准 uni-assist / HISinOne 门户，执行网申时将切换至通用 LLM 浏览器 Agent 兜底模式，并在最终提交前强制暂停由你核实。",
    )
