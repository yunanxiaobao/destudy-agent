"""Pydantic request & response contracts for DeStudy v2.5 FastAPI backend."""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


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
    status: Literal["interested", "preparing", "submitted"] | None = None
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
