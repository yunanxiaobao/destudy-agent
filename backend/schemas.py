"""Pydantic request & response contracts for DeStudy v2.5 FastAPI backend."""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field, SecretStr

from automation.contracts import AdapterId, ApplicationStage, PortalType


class ChatHistoryItem(BaseModel):
    role: Literal["user", "assistant"]
    content: str


class ConfigOverride(BaseModel):
    llm_api_key: str | None = None
    llm_base_url: str | None = None
    llm_model: str | None = None
    fast_llm_model: str | None = None
    rag_provider: Literal["auto", "api", "local", "bm25"] | None = None
    rag_api_key: str | None = None
    rag_base_url: str | None = None
    embed_model: str | None = None
    rerank_model: str | None = None


class ChatStreamRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=6000)
    workspace_id: str | None = None
    thread_id: str | None = None
    history: list[ChatHistoryItem] = Field(default_factory=list)
    profile: dict[str, Any] = Field(default_factory=dict)
    board: list[dict[str, Any]] = Field(default_factory=list)
    engine: Literal["langgraph", "react"] = "langgraph"
    config: ConfigOverride | None = None


class WorkspaceSyncPayload(BaseModel):
    profile: dict[str, Any] = Field(default_factory=dict)
    board: list[dict[str, Any]] = Field(default_factory=list)


class ShortlistMutateRequest(BaseModel):
    action: Literal["add", "update", "remove"] = "add"
    program_id: str = Field(..., min_length=1, max_length=120)
    university: str = ""
    name: str = ""
    tier: Literal["reach", "match", "safe", "undecided"] | None = None
    status: ApplicationStage | None = None
    notes: str | None = None
    url: str = ""


class ThreadCreateRequest(BaseModel):
    title: str = Field(default="新咨询会话", max_length=80)
    seed_context: str | None = None


class GradeConvertRequest(BaseModel):
    score: float
    max_score: float = 100.0
    min_pass: float = 60.0


class BlockedAccountRequest(BaseModel):
    months: int = Field(default=12, ge=1, le=36)


class TimelineRequest(BaseModel):
    intake: str = Field(default="WS2027", pattern=r"^(WS|SS|ws|ss)\s*\d{4}$")
    program_ids: list[str] = Field(default_factory=list)
    has_aps: bool = False
    has_language_score: bool = False


class InspectUrlRequest(BaseModel):
    url: str
    focus: str | None = None


class WizardStatePayload(BaseModel):
    citizenship: str = "non_eu"
    bachelor_region: str = "cn_mainland"
    joint_mode: str = ""
    aps_status: str = ""
    subject_ids: list[str] = Field(default_factory=list)
    custom_subject: str = ""
    degree_fit: Literal["same", "related", "cross"] = "same"
    completed_pillars: list[str] = Field(default_factory=list)
    grade_scale_mode: str = "percentage"
    grade_score: float | None = None
    grade_max: float = 100.0
    grade_min_pass: float = 60.0
    teaching_lang: str = "English"
    lang_test_type: str = "ielts"
    ielts_score: float | None = None
    toefl_score: int | None = None
    strict_lang_filter: bool = False
    lang_status: str = ""
    gre_willing: str = "skipped"
    intake: str = "WS2027"
    max_tuition_eur: int | None = None
    target_extra: str = ""


class WizardEvaluateRequest(BaseModel):
    answers: WizardStatePayload
    workspace_id: str | None = None
    config: ConfigOverride | None = None


# ---------------------------------------------------------------- DeStudy v3 Milestone 1 Contracts
class DocumentUpdateRequest(BaseModel):
    label: str | None = Field(default=None, max_length=120)
    doc_type: str | None = Field(default=None, max_length=48)
    version_tag: str | None = Field(default=None, max_length=40)
    target_program_id: str | None = Field(default=None, max_length=120)


class ChecklistGenerateRequest(BaseModel):
    force_reset: bool = False


class ChecklistBindRequest(BaseModel):
    doc_id: str | None = Field(default=None, max_length=64)
    waived: bool = False


class ChecklistCustomItemRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=200)
    doc_type: str = Field(default="other", max_length=48)
    scope: Literal["common", "program_specific"] = "program_specific"
    category: str = Field(default="自定义补充材料", max_length=80)
    requirement_note: str = Field(default="", max_length=600)
    required: bool = True
    max_size_mb: float = Field(default=10.0, gt=0.1, le=50.0)


class CredentialUpsertRequest(BaseModel):
    portal_type: PortalType
    portal_key: str = Field(..., min_length=1, max_length=120)
    display_name: str = Field(default="", max_length=160)
    portal_url: str = Field(default="", max_length=300)
    login_account: str = Field(..., min_length=1, max_length=160)
    secret: SecretStr = Field(..., min_length=1)
    resume_run_id: str | None = Field(default=None, max_length=64)
    auto_launch_resumed: bool = False


class AutomationRunCreateRequest(BaseModel):
    program_id: str = Field(..., min_length=1, max_length=120)
    adapter_id: AdapterId | None = None
    headless: bool | None = None
    config: ConfigOverride | None = None


class AutomationResumeRequest(BaseModel):
    note: str = Field(default="", max_length=200)
    headless: bool | None = None
    config: ConfigOverride | None = None


class AutomationCancelRequest(BaseModel):
    reason: str = Field(default="用户主动终止了本次自动化运行", max_length=200)


class AutomationConfirmSubmitRequest(BaseModel):
    confirmed_by_human: bool = True
    note: str = Field(default="", max_length=300)


class StatusEventCreateRequest(BaseModel):
    stage: ApplicationStage
    source_channel: Literal["manual", "automation_gate", "portal_poll", "imap_email"] = "manual"
    summary: str = Field(default="", max_length=500)
    raw_excerpt: str = Field(default="", max_length=1500)
    dedup_hash: str = Field(default="", max_length=128)


class StatusTrackerConfigUpdateRequest(BaseModel):
    enabled: bool | None = None
    interval_hours: float | None = Field(default=None, ge=0.5, le=168.0)
    portal_polling_enabled: bool | None = None
    imap_polling_enabled: bool | None = None


class StatusPollTriggerRequest(BaseModel):
    program_id: str | None = Field(default=None, max_length=120)
    include_portal: bool | None = None
    include_imap: bool | None = None
    config: ConfigOverride | None = None
